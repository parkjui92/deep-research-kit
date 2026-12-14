import copy
import io
import json
import zipfile

import pytest
from reportlab.pdfgen import canvas

from deep_research import workflow as w
from deep_research.documents import locate_quote, normalize
from deep_research.exports import compare, export_zip, report
from deep_research.project import Project, read_json


def pdf_bytes(text="A randomized study found 19 percent longer completion time."):
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(50, 750, text)
    pdf.showPage()
    pdf.drawString(50, 750, "Repeated evidence phrase. Repeated evidence phrase.")
    pdf.showPage()
    pdf.showPage()  # no text layer
    pdf.save()
    return buf.getvalue()


@pytest.fixture
def project(tmp_path):
    p = Project(tmp_path / "research").initialize()
    sid = p.add_pdf(pdf_bytes(), "paper.pdf", "Test study", "10.1234/test")
    p.screen(sid, "include", "Observed task outcome")
    return p


def response(p, run):
    sid = p.catalog()[0]["id"]
    request = read_json(p.run_dir(run) / "requests" / (sid + ".json"))
    passage = request["passages"][0]
    return {"request_id": request["request_id"], "rows": [
        {"source_id": sid, "field_id": f["id"], "value": "Test finding",
         "quotes": [{"passage_id": passage["id"], "quote": passage["text"]}]}
        for f in request["config"]["fields"]]}


def extracted(p):
    run = w.prepare(p)
    w.import_extraction(p, run, response(p, run))
    return run


def test_real_pdf_quote_and_geometry(project):
    sid = project.catalog()[0]["id"]
    index = project.index(sid)
    first = index["passages"][0]
    result = locate_quote(index, first["id"], "19 percent longer completion time.")
    assert result["status"] == "exact_normalized"
    assert result["boxes"][0]["page"] == 1
    assert result["boxes"][0]["y"] < 110
    assert index["pages"][2]["status"] == "no_text_layer"
    second = index["passages"][1]
    assert locate_quote(index, second["id"], "Repeated evidence phrase.")["status"] == "ambiguous"
    assert locate_quote(index, first["id"], "invented positive conclusion")["status"] == "unmatched"
    assert locate_quote(index, "missing", first["text"])["status"] == "invalid_passage"
    assert normalize("한국어 근거\n확인") == "한국어근거확인"


def test_pdf_and_study_deduplication(project):
    old = project.catalog()[0]
    data = (project.source_dir(old["id"]) / "original.pdf").read_bytes()
    assert project.add_pdf(data, "renamed.pdf") == old["id"]
    assert len(project.catalog()) == 1
    sid = project.add_pdf(pdf_bytes("Different report of the same underlying study."), "version.pdf")
    project.screen(sid, "include", "Second report", study_id=old["study_id"])
    run = w.prepare(project)
    text = report(project, run)
    assert "문헌 2건 · 연구 1건" in text


def test_fabricated_quote_cannot_be_accepted(project):
    run = w.prepare(project)
    payload = response(project, run)
    payload["rows"][0]["quotes"][0]["quote"] = "This quotation was never in the paper."
    payload["rows"][0]["review"] = {"status": "accept"}  # model cannot set review state
    rows = w.import_extraction(project, run, payload)
    assert rows[0]["match_status"] == "needs_check"
    assert rows[0]["review"]["status"] == "pending"
    with pytest.raises(ValueError, match="원문 위치"):
        w.review(project, run, rows[0]["id"], "accept", "test", "Tester")
    assert "유효한 종합이 아직 없습니다" in report(project, run)
    assert "채택 근거 0/4" in report(project, run)


def test_missing_rows_and_foreign_requests_are_rejected(project):
    run = w.prepare(project)
    payload = response(project, run)
    incomplete = copy.deepcopy(payload)
    incomplete["rows"].pop()
    with pytest.raises(ValueError):
        w.import_extraction(project, run, incomplete)
    foreign = copy.deepcopy(payload)
    foreign["request_id"] = "other-run"
    with pytest.raises(ValueError):
        w.import_extraction(project, run, foreign)
    payload["rows"][0]["value"] = None
    payload["rows"][0]["quotes"] = []
    assert w.import_extraction(project, run, payload)[0]["match_status"] == "not_found"


def test_review_revision_invalidates_synthesis(project):
    run = extracted(project)
    row = w.evidence(project, run)[0]
    w.review(project, run, row["id"], "accept", "Read source context", "Tester")
    request = w.prepare_synthesis(project, run)
    payload = {"request_id": request["request_id"], "claims": [{"text": "Bounded conclusion",
               "kind": "finding", "evidence_ids": [row["id"]]}], "gaps": ["Only one study"]}
    w.import_synthesis(project, run, payload)
    assert w.current_synthesis(project, run)
    w.review(project, run, row["id"], "hold", "Reconsider interpretation", "Tester")
    assert w.current_synthesis(project, run) is None
    with pytest.raises(ValueError, match="변경"):
        w.import_synthesis(project, run, payload)
    assert len(read_json(project.run_dir(run) / "reviews.json")) == 2


def test_synthesis_rejects_unreviewed_evidence(project):
    run = extracted(project)
    rows = w.evidence(project, run)
    w.review(project, run, rows[0]["id"], "edit", "Narrowed population", "Tester", "Narrow result")
    request = w.prepare_synthesis(project, run)
    with pytest.raises(ValueError, match="채택한 근거"):
        w.import_synthesis(project, run, {"request_id": request["request_id"], "claims": [
            {"text": "Unsafe conclusion", "kind": "finding", "evidence_ids": [rows[1]["id"]]}]})


def test_rerun_preserves_baseline_and_reextracts_changed_fields(project):
    first = extracted(project)
    baseline = (project.run_dir(first) / "evidence.json").read_bytes()
    config = project.config()
    config["fields"].append({"id": "measurement", "name": "측정", "instruction": "Extract measurement unit"})
    project.save_config(config["plan"], config["fields"], config["synthesis_rules"])
    second = w.prepare(project)
    assert w.evidence(project, second) == []
    with pytest.raises(ValueError):
        w.import_extraction(project, second, response(project, first))
    w.import_extraction(project, second, response(project, second))
    assert (project.run_dir(first) / "evidence.json").read_bytes() == baseline
    changes = compare(project, first, second)
    assert any(d["field_id"] == "measurement" for d in changes["differences"])
    config["plan"]["inclusion"] = "Changed eligibility"
    project.save_config(config["plan"], config["fields"], config["synthesis_rules"])
    with pytest.raises(ValueError, match="다시 선별"):
        w.prepare(project)


def test_source_tampering_blocks_review_and_export(project):
    run = extracted(project)
    source = project.catalog()[0]
    (project.source_dir(source["id"]) / "original.pdf").write_bytes(pdf_bytes("Tampered"))
    with pytest.raises(ValueError, match="변경"):
        export_zip(project, run)
    before = project.runs()
    with pytest.raises(ValueError, match="변경"):
        w.prepare(project)
    assert project.runs() == before


def test_portable_export_preserves_evidence_and_locators(project):
    run = extracted(project)
    row = w.evidence(project, run)[0]
    w.review(project, run, row["id"], "accept", "Context checked", "Tester")
    data = export_zip(project, run, include_pdfs=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        exported = json.loads(archive.read("research.json"))
        bridge = json.loads(archive.read("review-evidence.json"))
        assert bridge["schema"] == "drk-review/1"
        assert len(bridge["rows"]) == 1
        entry = bridge["rows"][0]
        assert entry["id"] == row["id"]
        assert entry["sha256"] == project.catalog()[0]["sha256"]
        assert entry["locators"][0]["quote"] == row["locators"][0]["quote"]
        assert "reviewer" not in entry
        assert exported["evidence"][0]["id"] == row["id"]
        assert exported["evidence"][0]["locators"][0]["boxes"]
        assert exported["evidence"][0]["review"]["reviewer"] == "Tester"
        assert "sources/" + row["source_id"] + ".pdf" in archive.namelist()
        assert not any("key" in name for name in archive.namelist())


def test_restart_and_repeated_import(project):
    run = extracted(project)
    restarted = Project(project.root)
    assert len(w.evidence(restarted, run)) == 4
    with pytest.raises(ValueError, match="이미 가져온"):
        w.import_extraction(restarted, run, response(restarted, run))


def test_explicit_page_scope_rejects_out_of_scope_quote(project):
    config = project.config()
    config["plan"]["max_pages_per_document"] = 1
    project.save_config(config["plan"], config["fields"], config["synthesis_rules"])
    run = w.prepare(project)
    payload = response(project, run)
    sid = project.catalog()[0]["id"]
    payload["rows"][0]["quotes"] = [{"passage_id": project.index(sid)["passages"][1]["id"],
                                    "quote": "Repeated evidence phrase."}]
    with pytest.raises(ValueError, match="조사 범위"):
        w.import_extraction(project, run, payload)


def test_rotated_and_cropped_pages_are_not_false_verified(tmp_path):
    import pdfplumber

    from deep_research.documents import index_pdf
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.setPageRotation(90)
    pdf.drawString(50, 100, "Rotated source evidence remains unverified.")
    pdf.save()
    path = tmp_path / "rotation.pdf"
    path.write_bytes(buf.getvalue())
    index = index_pdf(path, "rotation")
    assert index["pages"][0]["rotation"] == 90
    passage = index["passages"][0]
    assert locate_quote(index, passage["id"], passage["text"])["status"] == "unsupported_page_geometry"
    with pdfplumber.open(path) as document:
        assert document.pages[0].rotation == 90


def test_line_end_hyphen_is_joined_only_as_fallback(tmp_path):
    from deep_research.documents import index_pdf
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(50, 750, "Developers using AI tools showed lower produc-")
    pdf.drawString(50, 735, "tivity in the field trial with well- known tasks.")
    pdf.save()
    path = tmp_path / "hyphen.pdf"
    path.write_bytes(buf.getvalue())
    index = index_pdf(path, "hyphen")
    pid = index["passages"][0]["id"]
    joined = locate_quote(index, pid, "showed lower productivity in the field")
    assert joined["status"] == "exact_normalized" and joined["dehyphenated"]
    assert len(joined["boxes"]) == 2  # one box per printed line
    printed = locate_quote(index, pid, "showed lower produc- tivity in the field")
    assert printed["status"] == "exact_normalized" and not printed["dehyphenated"]
    # A hyphen inside a line is not a line break and is never joined.
    assert locate_quote(index, pid, "trial with wellknown tasks")["status"] == "unmatched"


def test_evidence_ids_are_scoped_to_their_run(project):
    first, second = extracted(project), extracted(project)
    ids = lambda run: {(e["source_id"], e["field_id"]): e["id"] for e in w.evidence(project, run)}  # noqa: E731
    assert ids(first).keys() == ids(second).keys()
    assert not set(ids(first).values()) & set(ids(second).values())
    assert compare(project, first, second)["differences"] == []


def test_task_file_matches_skill_draft_location(project):
    run = w.prepare(project)
    task = (project.run_dir(run) / "TASK.md").read_text(encoding="utf-8")
    assert "drafts/" in task and "responses/는 코어가 관리" in task


def test_text_files_are_read_and_written_as_utf8():
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for path in [root / "app.py", *(root / "deep_research").glob("*.py"), *(root / "ui").glob("*.py")]:
        source = path.read_text(encoding="utf-8")
        assert not re.search(r"\.(read|write)_text\((?![^)]*encoding)", source), path.name


def test_curly_quotes_and_dashes_fold_to_ascii(tmp_path):
    from deep_research.documents import index_pdf
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(50, 750, "AI’s impact in the February–June 2025 “field” trial — measured.")
    pdf.save()
    path = tmp_path / "typography.pdf"
    path.write_bytes(buf.getvalue())
    index = index_pdf(path, "typography")
    pid = index["passages"][0]["id"]
    assert normalize("’“”–—") == "'\"\"--"
    printed = locate_quote(index, pid, "AI’s impact in the February–June 2025 “field” trial")
    ascii_quote = locate_quote(index, pid, "AI's impact in the February-June 2025 \"field\" trial - measured")
    assert printed["status"] == ascii_quote["status"] == "exact_normalized"
    assert normalize("한국어 ‘따옴표’") == "한국어'따옴표'"


def test_blank_field_id_gets_korean_message():
    with pytest.raises(ValueError, match="id"):
        Project.validate_config({"question": "q", "max_documents": 3},
                                [{"id": None, "name": "x", "instruction": "y"}])


def test_locate_anywhere_unique_ambiguous_unmatched(project):
    from deep_research.documents import locate_anywhere
    sid = project.catalog()[0]["id"]
    index = project.index(sid)
    hit = locate_anywhere(index, "19 percent longer completion time.")
    assert hit["status"] == "exact_normalized" and hit["page"] == 1 and hit["boxes"]
    twice = locate_anywhere(index, "Repeated evidence phrase.")
    assert twice["status"] == "multiple" and len(twice["occurrences"]) == 2 and twice["page"] == 2
    assert locate_anywhere(index, "invented positive conclusion")["status"] == "unmatched"
    assert locate_anywhere(index, "short")["status"] == "too_short"


def test_screen_quotes_are_located_and_kept_in_history(project):
    sid = project.catalog()[0]["id"]
    project.screen(sid, "include", "Measured outcome", quotes=[
        {"text": "19 percent longer completion time.", "criterion": "inclusion"},
        "not printed anywhere in this pdf"])
    source = project.source(sid)
    statuses = [q["status"] for q in source["screen_quotes"]]
    assert statuses == ["exact_normalized", "unmatched"]
    assert source["screen_quotes"][0]["page"] == 1 and source["screen_quotes"][0]["criterion"] == "inclusion"
    assert source["history"][-1]["quotes"][1]["status"] == "unmatched"
    with pytest.raises(ValueError):
        project.screen(sid, "include", "x", quotes=[{"text": "19 percent", "criterion": "maybe"}])
    with pytest.raises(ValueError):
        project.screen(sid, "include", "x", quotes=["   "])


def test_parse_and_format_screen_quotes():
    from deep_research.project import format_screen_quotes, parse_screen_quotes
    parsed = parse_screen_quotes("포함: first sentence.\n\n제외: second one\nplain third\ninclusion: fourth")
    assert [q["criterion"] for q in parsed] == ["inclusion", "exclusion", "", "inclusion"]
    assert parsed[0]["text"] == "first sentence." and parsed[2]["text"] == "plain third"
    stored = [{"quote": "a b", "criterion": "inclusion"}, {"quote": "c", "criterion": ""}]
    assert format_screen_quotes(stored) == "포함: a b\nc"
    assert parse_screen_quotes(format_screen_quotes(stored)) == [{"text": "a b", "criterion": "inclusion"}, {"text": "c", "criterion": ""}]


def test_report_lists_screening_quotes(project):
    sid = project.catalog()[0]["id"]
    project.screen(sid, "include", "Measured outcome", quotes=["19 percent longer completion time."])
    run = extracted(project)
    text = report(project, run)
    assert "## 선별 판단과 근거 구절" in text
    assert "[기준 미표시 · PDF 1쪽 · 글자 그대로 일치] 19 percent longer completion time." in text


def test_example_screening_keeps_human_decisions(tmp_path):
    from deep_research.examples import SCREENING, apply_example_screening
    from deep_research.project import write_json
    p = Project(tmp_path / "ex").initialize()
    sid = p.add_pdf(pdf_bytes(), "metr.pdf", "Fake METR")
    sha = p.source(sid)["sha256"]
    write_json(p.root / "example-manifest.json", [{"key": "metr-2025-v2", "sha256": sha}])
    # Untouched paper gets the example screening (quotes will not match this fake PDF, and that is recorded).
    apply_example_screening(p)
    assert p.source(sid)["decision"] == "include" and p.source(sid)["reason"] == SCREENING["metr-2025-v2"]["reason"]
    # A person's own decision and quotes survive a second load.
    p.screen(sid, "exclude", "My own reason", quotes=["19 percent longer completion time."])
    apply_example_screening(p)
    assert p.source(sid)["decision"] == "exclude" and p.source(sid)["reason"] == "My own reason"
    assert p.source(sid)["screen_quotes"][0]["quote"] == "19 percent longer completion time."
    # Explicit reset is still possible.
    apply_example_screening(p, keep_human_decisions=False)
    assert p.source(sid)["decision"] == "include"


def test_reference_parsers_and_citation(project):
    from deep_research.exports import bibliography, citation
    from deep_research.providers import parse_bibtex, parse_ris
    ris = "TY  - JOUR\nTI  - A test paper\nAU  - Kim, A\nAU  - Lee, B\nPY  - 2024\nJO  - Journal X\nDO  - 10.1000/xyz\nER  - \n"
    assert parse_ris(ris)[0]["doi"] == "10.1000/xyz" and parse_ris(ris)[0]["authors"] == ["Kim, A", "Lee, B"]
    bib = "@article{k, title={Another {Test}}, author={Kim, A and Lee, B}, year={2023}, journal={J}, doi={10.1/ABC}}"
    item = parse_bibtex(bib)[0]
    assert item["title"] == "Another Test" and item["doi"] == "10.1/abc" and item["year"] == 2023
    sid = project.catalog()[0]["id"]
    project.set_bibliography(sid, ["Kim, A", "Lee, B", "Park, C"], 2024, "Journal X")
    source = project.source(sid)
    line = citation(source)
    assert line.startswith("Kim, A 외, 2024. Test study.") and "https://doi.org/10.1234/test" in line and "Journal X" in line
    run = extracted(project)
    row = w.evidence(project, run)[0]
    assert "PDF 1쪽" in citation(source, row) and "원문:" in citation(source, row)
    assert bibliography(project, run).startswith("1. Kim, A 외, 2024. Test study.")
    assert "## 참고문헌" in report(project, run)


def test_collection_keeps_metadata_only_candidates(project):
    from deep_research.providers import collect
    record = collect(project, {"title": "No PDF here", "authors": ["Z"], "year": 2020, "venue": "", "doi": "10.9/none",
                               "url": "", "pdf_url": "", "oa": False, "provider": "test"})
    assert record["status"] == "pdf_missing" and record["source_id"] is None
    assert project.collection()[0]["doi"] == "10.9/none"
    # Same DOI again replaces the earlier row instead of duplicating it.
    collect(project, {"title": "No PDF here v2", "authors": [], "year": 2021, "venue": "", "doi": "10.9/none", "url": "", "pdf_url": "", "oa": False, "provider": "test"})
    assert len(project.collection()) == 1 and project.collection()[0]["title"] == "No PDF here v2"


def test_quote_split_at_page_break_is_located(tmp_path):
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(50, 60, "The randomized trial found that completion time")
    pdf.showPage()
    pdf.drawString(50, 750, "increased by nineteen percent in mature projects.")
    pdf.showPage()
    pdf.save()
    p = Project(tmp_path / "split").initialize()
    sid = p.add_pdf(buf.getvalue(), "split.pdf", "Split study")
    p.screen(sid, "include", "Observed task outcome")
    run = w.prepare(p)
    request = read_json(p.run_dir(run) / "requests" / (sid + ".json"))
    assert "구간마다 있는 부분으로 나누어" in request["instructions"]
    first, second = request["passages"][0]["id"], request["passages"][1]["id"]
    whole = "The randomized trial found that completion time increased by nineteen percent"
    split = [{"passage_id": first, "quote": "The randomized trial found that completion time"},
             {"passage_id": second, "quote": "increased by nineteen percent"}]
    fields = [f["id"] for f in request["config"]["fields"]]
    rows = [{"source_id": sid, "field_id": fid, "value": "19% longer",
             "quotes": split if fid == fields[0] else [{"passage_id": first, "quote": whole}]} for fid in fields]
    out = {r["field_id"]: r for r in w.import_extraction(p, run, {"request_id": request["request_id"], "rows": rows})}
    assert out[fields[0]]["match_status"] == "matched"
    assert {loc["page"] for loc in out[fields[0]]["locators"]} == {1, 2}
    # A single quote running onto the next page is now located too (#15).
    assert out[fields[1]]["match_status"] == "matched"


def test_quote_running_onto_next_page_is_located_on_both_pages(tmp_path):
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(50, 60, "The randomized trial found that completion time")
    pdf.showPage()
    pdf.drawString(50, 750, "increased by nineteen percent in mature projects.")
    pdf.showPage()
    pdf.save()
    p = Project(tmp_path / "cross").initialize()
    sid = p.add_pdf(buf.getvalue(), "cross.pdf", "Cross-page study")
    index = p.index(sid)
    first = index["passages"][0]["id"]
    found = locate_quote(index, first, "completion time increased by nineteen percent")
    assert found["status"] == "exact_normalized" and found["continued"]
    assert {b["page"] for b in found["boxes"]} == {1, 2} and found["pages"] == [1, 2]
    # Cited from the second page's passage, the quote does not start there: not located.
    second = index["passages"][1]["id"]
    assert locate_quote(index, second, "completion time increased by nineteen percent")["status"] == "unmatched"


def test_quote_past_a_passage_window_is_located(tmp_path):
    words = [f"token{i:03d}" for i in range(300)]
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.setFont("Helvetica", 5)
    for row in range(0, 300, 12):
        pdf.drawString(20, 800 - row * 2, " ".join(words[row:row + 12]))
    pdf.showPage()
    pdf.save()
    p = Project(tmp_path / "window").initialize()
    sid = p.add_pdf(buf.getvalue(), "window.pdf", "Long page")
    index = p.index(sid)
    assert len([x for x in index["passages"] if x["page"] == 1]) == 2  # windows 0-219 and 180-299
    quote = " ".join(words[170:230])  # 60 words: in neither window on its own
    found = locate_quote(index, index["passages"][0]["id"], quote)
    assert found["status"] == "exact_normalized" and found["continued"] and found["pages"] == [1]


def _blank_pdf(pages=3, text_on=None):
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    for number in range(1, pages + 1):
        pdf.rect(72, 500, 400, 200, fill=1)  # an image-like page: marks but no text layer
        if number == text_on:
            pdf.drawString(50, 750, "Text that exists only on a late page of the document.")
        pdf.showPage()
    pdf.save()
    return buf.getvalue()


def test_scanned_pdf_is_flagged_and_cannot_start_a_run(project):
    from deep_research.project import has_no_text, no_text_note
    sid = project.add_pdf(_blank_pdf(), "scan.pdf", "Scanned report")
    scanned = project.source(sid)
    assert has_no_text(scanned) and not has_no_text(project.catalog()[0])
    assert "Scanned report" in no_text_note(project.catalog()) and "ocrmypdf" in no_text_note(project.catalog())
    project.screen(sid, "include", "Bulk include")
    with pytest.raises(ValueError, match="읽을 수 있는 글자가 없는 문헌.*Scanned report"):
        w.prepare(project)
    assert project.runs() == []


def test_text_outside_page_scope_counts_as_unreadable(tmp_path):
    p = Project(tmp_path / "late").initialize()
    plan = p.config()["plan"] | {"max_pages_per_document": 2}
    p.save_config(plan, p.config()["fields"], p.config()["synthesis_rules"])
    sid = p.add_pdf(_blank_pdf(text_on=3), "late.pdf", "Late text")
    p.screen(sid, "include", "Include")
    with pytest.raises(ValueError, match="Late text"):
        w.prepare(p)


def _pdf_lines(lines, rotated=None):
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    for i, line in enumerate(lines):
        pdf.drawString(80, 750 - 20 * i, line)
    if rotated:
        # arXiv prints its version stamp up the left margin.
        pdf.saveState()
        pdf.translate(30, 220)
        pdf.rotate(90)
        pdf.setFont("Times-Roman", 20)
        pdf.drawString(0, 0, rotated)
        pdf.restoreState()
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


def test_part_of_a_printed_word_is_not_an_exact_match(tmp_path):
    p = Project(tmp_path / "research").initialize()
    sid = p.add_pdf(_pdf_lines(["The tool was ineffective in reducing review time.",
                                "Completion time rose 119% in the AI condition.",
                                "The effect is unlikely to primarily be a result of bias."]), "words.pdf")
    index = p.index(sid)
    passage = index["passages"][0]["id"]
    for cut in ("effective in reducing review time", "19% in the AI condition", "likely to primarily be a"):
        assert locate_quote(index, passage, cut)["status"] == "partial_word", cut
    for whole in ("ineffective in reducing review time", "119% in the AI condition",
                  "unlikely to primarily be a", "in reducing review time"):  # last: '.' after 'time' is fine
        assert locate_quote(index, passage, whole)["status"] == "exact_normalized", whole
    from deep_research.documents import locate_anywhere
    assert locate_anywhere(index, "effective in reducing review time")["status"] == "partial_word"


def _found(words, quote):
    from deep_research.documents import _find, _haystack
    haystack, mapping, glued = _haystack([{"text": t} for t in words])
    return bool(_find(normalize(quote), haystack, mapping, glued))


def test_word_boundary_rule_for_korean_chinese_japanese():
    ko = ["업무", "처리가", "비효율적인", "것으로", "나타났다.", "노동생산성이", "높았다", "불만족", "비율"]
    assert not _found(ko, "효율적인 것으로 나타났다")   # 비- 가 잘린 반대 뜻
    assert not _found(ko, "만족 비율")
    assert _found(ko, "비효율적인 것으로 나타났다")
    assert _found(ko, "업무 처리가 비효율적")          # 끝에서 어미가 빠진 것은 허용
    assert _found(ko, "생산성이 높았다")               # 붙어 쓴 합성어·붙어 추출된 낱말의 뒷부분
    assert _found(["생성형", "AI가", "보고서를"], "생성형 AI")  # 라틴 낱말 뒤의 조사
    # Chinese and Japanese lines come out as one "word": a quote may start mid-line.
    assert _found(["本研究では生産性が向上したことを示す。"], "生産性が向上したことを示す")
    assert _found(["结果表明该方法不显著提高效率"], "该方法不显著提高效率")
    assert not _found(["结果表明该方法不显著提高效率"], "显著提高效率")


def test_word_boundary_rule_for_numbers_and_footnotes():
    words = ["showed", "gains", "in", "productivity12", "and", "0.19%", "in", "1,234", "people,", "-19%", "change"]
    assert _found(words, "showed gains in productivity")        # footnote number stuck to the word
    assert not _found(words, "19% in 1,234")                    # 0.19% → 19%
    assert not _found(words, "234 people")                      # 1,234 → 234
    assert not _found(words, "19% change")                      # -19% → 19%
    assert not _found(words, "and 0.1")                         # 0.19 → 0.1
    assert _found(["the", "2020-2021", "survey"], "2021 survey")  # a range, not a sign
    assert _found(["COVID-19", "cases"], "19 cases")


def test_rotated_margin_stamp_is_one_readable_line(tmp_path):
    p = Project(tmp_path / "research").initialize()
    sid = p.add_pdf(_pdf_lines(["Body text of the first page."], rotated="arXiv:2507.09089v2 [cs.AI] 25 Jul 2025"), "stamp.pdf")
    index = p.index(sid)
    text = " ".join(x["text"] for x in index["passages"])
    assert "arXiv:2507.09089v2 [cs.AI] 25 Jul 2025" in text
    stamp = locate_quote(index, index["passages"][0]["id"], "arXiv:2507.09089v2 [cs.AI] 25 Jul 2025")
    assert stamp["status"] == "exact_normalized"


def test_changed_value_saved_as_accept_is_refused_not_dropped(project):
    run = extracted(project)
    row = w.evidence(project, run)[0]
    with pytest.raises(ValueError, match="수정 후 채택"):
        w.review(project, run, row["id"], "accept", "Checked", "Person", "Different finding")
    w.review(project, run, row["id"], "accept", "Checked", "Person", "Test finding\n")  # unchanged, only whitespace
    w.review(project, run, row["id"], "accept", "Checked", "Person", "")
    assert w.evidence(project, run)[0]["review"]["status"] == "accept"


def test_synthesis_request_carries_the_corrected_value(project):
    run = extracted(project)
    first, second = w.evidence(project, run)[:2]
    w.review(project, run, first["id"], "edit", "Unit was wrong", "Person", "19% longer, not shorter")
    w.review(project, run, second["id"], "accept", "Matches", "Person")
    request = w.prepare_synthesis(project, run)
    by_id = {e["id"]: e for e in request["evidence"]}
    assert by_id[first["id"]]["value"] == "19% longer, not shorter"
    assert by_id[first["id"]]["ai_value"] == "Test finding"
    assert by_id[second["id"]]["value"] == by_id[second["id"]]["ai_value"] == "Test finding"
    assert "value는 사람이 검토한 뒤의 값" in request["instructions"]
    saved = read_json(project.run_dir(run) / "synthesis-request.json")
    assert {e["id"]: e["value"] for e in saved["evidence"]} == {e["id"]: e["value"] for e in request["evidence"]}


def test_length_tag_goes_into_the_instruction_and_the_request(project):
    from deep_research.project import DEFAULT_FIELDS, DEFAULT_LENGTH, length_of, with_length
    base = DEFAULT_FIELDS[2]["instruction"]
    tagged = with_length(base, "요약 2~3문장")
    assert tagged.startswith(base) and length_of(tagged) == "요약 2~3문장"
    assert with_length(with_length(tagged, "수치만"), DEFAULT_LENGTH) == base  # replaced, then removed
    assert length_of(base) == DEFAULT_LENGTH and length_of(with_length(base, "핵심 1문장")) == "핵심 1문장"
    assert with_length("지침", "[3문장] 이내.").endswith("[분량: 3문장 이내. 값의 문장마다 그 문장을 뒷받침하는 발췌를 1개 이상 붙인다]")
    # A person typed after the tag: the model reads that tag, and changing the length leaves one tag.
    edited = tagged + " 수치는 그대로"
    assert length_of(edited) == "요약 2~3문장"
    changed = with_length(edited, "상세 4~6문장")
    assert changed.count("[분량:") == 1 and changed.startswith(base + " 수치는 그대로") and length_of(changed) == "상세 4~6문장"
    config = project.config()
    fields = [{**f, "instruction": with_length(f["instruction"], "요약 2~3문장")} if f["id"] == "finding" else f for f in config["fields"]]
    project.save_config(config["plan"], fields, config["synthesis_rules"])
    run = w.prepare(project)
    sid = project.catalog()[0]["id"]
    request = read_json(project.run_dir(run) / "requests" / (sid + ".json"))
    finding = next(f for f in request["config"]["fields"] if f["id"] == "finding")
    assert length_of(finding["instruction"]) == "요약 2~3문장"
    assert "[분량: 요약 2~3문장." in w.prompt_pack(project, run, sid)
    # A field without a tag gets no length rule from the instructions either: as before #29.
    assert "1문장으로" not in request["instructions"]


def test_reference_translation_is_kept_but_never_matched(project):
    run = w.prepare(project)
    payload = response(project, run)
    payload["rows"][0]["quotes"][0]["ko"] = "무작위 연구에서 완료 시간이 19% 더 길었다."
    payload["rows"][1]["quotes"][0]["ko"] = "  "
    rows = w.import_extraction(project, run, payload)
    assert rows[0]["locators"][0]["translation"] == "무작위 연구에서 완료 시간이 19% 더 길었다."
    assert rows[0]["match_status"] == "matched" and "translation" not in rows[1]["locators"][0]
    assert "참고 번역(AI · 원문 대조 안 함): 무작위 연구에서" in report(project, run)


def test_translation_must_be_text(project):
    run = w.prepare(project)
    payload = response(project, run)
    payload["rows"][0]["quotes"][0]["ko"] = ["not", "text"]
    with pytest.raises(ValueError, match="참고 번역"):
        w.import_extraction(project, run, payload)


def test_null_translation_is_like_none(project):
    run = w.prepare(project)
    payload = response(project, run)
    payload["rows"][0]["quotes"][0]["ko"] = None
    rows = w.import_extraction(project, run, payload)
    assert "translation" not in rows[0]["locators"][0]


def test_synthesis_request_leaves_out_reference_translations(project):
    run = w.prepare(project)
    payload = response(project, run)
    payload["rows"][0]["quotes"][0]["ko"] = "참고 번역"
    first = w.import_extraction(project, run, payload)[0]["id"]
    w.review(project, run, first, "accept", "Matches", "Person")
    request = w.prepare_synthesis(project, run)
    assert "참고 번역" not in json.dumps(request, ensure_ascii=False)
    assert w.evidence(project, run)[0]["locators"][0]["translation"] == "참고 번역"  # kept on the evidence


def test_citation_line_carries_every_quote(project):
    from deep_research.exports import citation
    row = {"locators": [{"quote": "first part", "page": 1}, {"quote": "second part", "page": 2}],
           "value": "v", "review": {"status": "pending"}}
    line = citation(project.with_bib(project.catalog()[0]), row)
    assert '원문: "first part" / "second part"' in line and "(PDF 1, 2쪽)" in line
