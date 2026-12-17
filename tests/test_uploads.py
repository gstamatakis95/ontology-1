"""Files dropped on the workbench: every format is read into the same kind of source, the work runs in the
background, and what it writes follows the rules of the rest of the store (revisions, both time axes, cascade)."""
import io
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from ontosvc import files as F
from ontosvc import store as S
from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.config import Settings
from ontosvc.evals import gold as G
from ontosvc.evals import harness as H
from ontosvc.service import Service
from ontosvc.store import Store

NOTE = [("h1", "Northwind Robotics account review"),
        ("p", "This note was prepared after the quarterly review with Northwind Robotics and it covers how the account uses "
              "the product today and what was raised."),
        ("p", "Northwind Robotics relies on Smart Routing. Northwind Robotics operates out of the EMEA territory. "
              "Priya Nakamura works at Northwind Robotics."),
        ("h2", "Open tickets"),
        ("p", "Northwind Robotics opened TCK-9101. The ticket TCK-9102 came in from Northwind Robotics.")]
TABLE = [["Customer", "Plan", "Region", "Seats"], ["Northwind Robotics", "Summit", "EMEA", "320"], ["Halcyon Freight", "Launch", "APAC", "85"]]


# ---- small files made by hand, so the tests need no office suite -------------------------------------------------
def make_pdf(pages: list[list[tuple[float, float, float, str]]], encrypt: bool = False) -> bytes:
    """A PDF with one text object per (x, y, size, text). Helvetica, no compression."""
    objs: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in pages:
        esc = lambda t: t.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")  # noqa: E731
        stream = "\n".join(f"BT /F1 {size} Tf 1 0 0 1 {x} {y} Tm ({esc(text)}) Tj ET" for x, y, size, text in lines).encode("latin-1")
        objs.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R /Resources << /Font << /F1 3 0 R >> >> >>" % len(objs))
        kids.append(len(objs))
    objs[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % k for k in kids), len(kids))
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for i, o in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n%s\nendobj\n" % (i, o))
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref))
    return out.getvalue()


def wrap(text: str, width: int = 62) -> list[str]:
    out, cur = [], ""
    for w in text.split():
        if cur and len(cur) + 1 + len(w) > width:
            out.append(cur)
            cur = w
        else:
            cur = (cur + " " + w).strip()
    return out + [cur]


def note_pdf(with_table: bool = True) -> bytes:
    lines, y = [], 720.0
    for kind, text in NOTE:
        size = {"h1": 18, "h2": 14, "p": 11}[kind]
        y -= 12 if kind != "p" else 8
        for ln in wrap(text):
            lines.append((72, y, size, ln))
            y -= 14
    if with_table:
        y -= 10
        for row in TABLE:
            for k, cell in enumerate(row):
                lines.append((72 + 140 * k, y, 11, cell))
            y -= 16
    return make_pdf([lines])


W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def make_docx() -> bytes:
    def p(text: str, style: str = "") -> str:
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        half = len(text) // 2
        return f"<w:p>{ppr}<w:r><w:t xml:space=\"preserve\">{text[:half]}</w:t></w:r><w:r><w:t xml:space=\"preserve\">{text[half:]}</w:t></w:r></w:p>"

    body = "".join(p(t, {"h1": "Heading1", "h2": "Heading2", "p": ""}[k]) for k, t in NOTE)
    body += "<w:tbl>" + "".join("<w:tr>" + "".join(f"<w:tc>{p(c)}</w:tc>" for c in r) + "</w:tr>" for r in TABLE) + "</w:tbl>"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("word/document.xml", f'<?xml version="1.0"?><w:document {W}><w:body>{body}</w:body></w:document>')
        z.writestr("docProps/core.xml", '<?xml version="1.0"?><cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                                        'xmlns:dcterms="http://purl.org/dc/terms/"><dcterms:modified>2026-09-14T10:00:00Z</dcterms:modified></cp:coreProperties>')
    return out.getvalue()


def make_pptx() -> bytes:
    ns = 'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
    slide = (f'<?xml version="1.0"?><p:sld {ns}><p:cSld><p:spTree>'
             '<p:sp><p:nvSpPr><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr><p:txBody><a:p><a:r><a:t>Renewal plan</a:t></a:r></a:p></p:txBody></p:sp>'
             '<p:sp><p:nvSpPr><p:nvPr/></p:nvSpPr><p:txBody><a:p><a:r><a:t>Northwind Robotics relies on </a:t></a:r><a:r><a:t>Smart Routing.</a:t></a:r></a:p></p:txBody></p:sp>'
             '</p:spTree></p:cSld></p:sld>')
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("ppt/slides/slide1.xml", slide)
    return out.getvalue()


CALL = """[00:00:03] Dana Agent: Thanks for calling, how can I help?
[00:00:09] Sam Rivera: Hi, this is Sam Rivera from Halcyon Freight. Halcyon Freight relies on Smart Routing.
It has been slow since Monday, mostly in the
mornings.
[00:00:21] Dana Agent: I am sorry about that. Halcyon Freight opened TCK-9200. I can see it here.
[00:00:30] Sam Rivera: Thanks. Halcyon Freight operates out of the APAC territory.
"""


# ---- reading ---------------------------------------------------------------------------------------------------------
def test_pdf_keeps_headings_paragraphs_and_tables():
    raw = F.parse_bytes("northwind-review.pdf", note_pdf())
    lines = raw.body.split("\n")
    assert raw.source_type == "page" and raw.title == "Northwind Robotics account review" and raw.meta["pages"] == 1 and raw.meta["format"] == "pdf"
    assert lines[0] == "# Northwind Robotics account review" and "## Open tickets" in lines
    # a paragraph printed over several lines is one line again, and two paragraphs stay two
    assert "Northwind Robotics relies on Smart Routing. Northwind Robotics operates out of the EMEA territory. Priya Nakamura works at Northwind Robotics." in lines
    assert sum(1 for ln in lines if ln and not ln.startswith(("#", "|"))) == 3
    assert "| Northwind Robotics | Summit | EMEA | 320 |" in lines and "| Customer | Plan | Region | Seats |" in lines
    table = next(s for s in raw.segments if s.kind == "table")
    assert table.meta == {"header": ["Customer", "Plan", "Region", "Seats"], "n_rows": 2} and table.heading.endswith("Open tickets")
    assert raw.body[table.start:table.end].startswith("| Customer") and [s.heading for s in raw.segments if s.kind == "section"][-1].endswith("> Open tickets")


def test_pdf_without_headings_is_cut_by_page_and_loses_running_heads():
    def page(n: int) -> list[tuple[float, float, float, str]]:
        body = wrap(f"Halcyon Freight relies on Smart Routing in region {n}. " * 3)
        return [(72, 760, 11, "ACME INTERNAL"), *[(72, 700 - 14 * i, 11, ln) for i, ln in enumerate(body)], (300, 30, 11, f"Page {n} of 4")]

    raw = F.parse_bytes("scan.pdf", make_pdf([page(n) for n in range(1, 5)]))
    assert "ACME INTERNAL" not in raw.body and "of 4" not in raw.body
    assert [s.heading for s in raw.segments] == ["Page 1", "Page 2", "Page 3", "Page 4"] and raw.segments[2].meta == {"page": 3}
    assert raw.body[raw.segments[1].start:raw.segments[1].end].count("\n") == 1  # one paragraph per page


def test_pdf_that_cannot_be_read_says_why():
    with pytest.raises(F.Unreadable, match="no text"):
        F.parse_bytes("scan.pdf", make_pdf([[]]))
    with pytest.raises(F.Unreadable, match="could not be read as a PDF"):
        F.parse_bytes("broken.pdf", b"%PDF-1.4 this is not a pdf at all")
    with pytest.raises(F.Unreadable, match="not a kind of file"):
        F.parse_bytes("photo.png", b"\x89PNG")
    with pytest.raises(F.Unreadable, match="Old binary formats"):
        F.parse_bytes("old.docx", b"\xd0\xcf\x11\xe0 legacy word")


def test_word_slides_markdown_html_and_text():
    d = F.parse_bytes("Northwind review.docx", make_docx())
    assert d.body.startswith("# Northwind Robotics account review\n") and "## Open tickets\n" in d.body and d.meta["date"] == "2026-09-14"
    assert "| Halcyon Freight | Launch | APAC | 85 |" in d.body and any(s.kind == "table" and s.meta["n_rows"] == 2 for s in d.segments)
    assert "Northwind Robotics relies on Smart Routing." in d.body  # runs of one paragraph are joined without a gap

    s = F.parse_bytes("deck.pptx", make_pptx())
    assert s.body == "## Renewal plan\nNorthwind Robotics relies on Smart Routing.\n" and s.meta["slides"] == 1 and s.title == "Renewal plan"

    md = F.parse_bytes("notes.md", b"# Plans\n\nSummit is a plan.\n\n```\n# not a heading\n```\n\n## Regions\n\n| Region | Lead |\n|---|---|\n| EMEA | Priya |\n")
    assert [x.heading for x in md.segments if x.kind == "section"] == ["Plans", "Plans > Regions"] and "# not a heading" in md.body
    assert md.title == "Plans" and next(x for x in md.segments if x.kind == "table").meta["header"] == ["Region", "Lead"]

    h = F.parse_bytes("page.html", b"<!doctype html><html><head><title>Plans page</title><style>p{}</style></head><body><nav>Home</nav>"
                                   b"<h1>Plans</h1><p>Summit is a plan.</p><section>Loose words in a section.</section></body></html>")
    assert h.title == "Plans page" and "Summit is a plan." in h.body and "Loose words in a section." in h.body
    assert "Home" not in h.body and "doctype" not in h.body.lower()

    prose = F.parse_bytes("readme.txt", "Note: this is prose.\nSummit is a plan.\n\nWarning: prices change.\n".encode("utf-16"))
    assert prose.source_type == "page" and "Summit is a plan." in prose.body
    call = F.parse_bytes("call-halcyon.txt", CALL.encode())
    assert call.source_type == "transcript" and [x.speaker for x in call.segments] == ["Dana Agent", "Sam Rivera", "Dana Agent", "Sam Rivera"]
    assert call.segments[1].t_start == "00:00:09" and "It has been slow since Monday, mostly in the mornings." in call.body and call.title == "call halcyon"
    assert F.parse_bytes("c.json", b'{"id": "call-9", "title": "Call nine", "turns": [{"speaker": "A", "text": "Hello there."}]}').source_ref == "call-9"


# ---- the service -----------------------------------------------------------------------------------------------------
@pytest.fixture()
def c(tmp_path):
    svc = Service(Store(), HeuristicBackend(), Settings(database_url="sqlite://", upload_dir=str(tmp_path / "spool")))
    H.seed_gold_ontology(svc.store, H.Gold(G.generate("saas_support")))
    client = TestClient(create_app(svc))
    client.svc, client.up = svc, client.app.state.uploads
    client.up.gather_s = 0.05
    return client


def drop(c, name, data, wait=True, **kw):
    r = c.post("/ui/uploads", params={"name": name, **kw.pop("params", {})}, content=data, **kw)
    if r.status_code == 202 and wait:
        assert c.up.wait(60)
        return c.get(f"/ui/uploads/{r.json()['id']}").json()
    return r


def test_a_dropped_pdf_becomes_a_source_with_facts(c):
    r = c.post("/ui/uploads", params={"name": "C:\\docs\\northwind-review.pdf", "modified": "2026-11-30"}, content=note_pdf(), headers={"x-ontosvc-actor": "George"})
    first = r.json()
    assert r.status_code == 202 and first["status"] in ("queued", "running", "done") and first["name"] == "northwind-review.pdf" and first["kind"] == "PDF"
    assert c.up.wait(60)
    u = c.get(f"/ui/uploads/{first['id']}").json()
    assert u["status"] == "done" and u["stage"] == "done" and u["by"] == "George" and u["pages"] == 1 and not u["duplicate"] and u["error"] is None
    assert u["facts"] >= 5 and u["entities"] >= 4 and u["title"] == "Northwind Robotics account review"

    doc = c.get(f"/ui/documents/{u['doc_id']}").json()
    assert doc["source_ref"] == "upload:northwind-review.pdf" and doc["meta"]["date"] == "2026-11-30" and doc["meta"]["date_source"] == "file"
    assert doc["meta"]["upload"]["by"] == "George" and doc["meta"]["upload"]["kind"] == "PDF" and len(doc["meta"]["upload"]["sha256"]) == 64
    assert len(doc["facts"]) == u["facts"] and all(doc["body"][e["start"]:e["end"]] for e in doc["evidence"])
    names = {f["subject"]["name"] for f in doc["facts"].values()}
    assert "Northwind Robotics" in names and "Halcyon Freight" in names  # prose and the table row
    assert all(f["review"] == "UNREVIEWED" for f in doc["facts"].values())  # live at once, for people to look at later

    # the upload and what it produced are on both time axes, under the name of who dropped the file
    st = c.svc.store
    with st.raw_engine.connect() as cx:
        vs = [dict(r._mapping) for r in cx.execute(S.versions.select().where(S.versions.c.id == first["id"]))]
        dv = [dict(r._mapping) for r in cx.execute(S.versions.select().where(S.versions.c.id == u["doc_id"]))]
    assert len(vs) >= 3 and vs[0]["author"] == "George" and dv[0]["author"] == "George" and dv[0]["author_kind"] == "human"
    assert not list((c.up.spool).glob("*"))  # the bytes waited on disk only until they were read
    listed = c.get("/ui/uploads").json()
    assert listed["items"][0]["id"] == first["id"] and "pdf" in listed["accepts"] and listed["max_mb"] == 50
    assert c.get("/ui/documents", params={"q": "Northwind"}).json()["items"][0]["id"] == u["doc_id"]


def test_same_file_again_is_recognised_and_a_changed_one_is_a_new_revision(c):
    a = drop(c, "call-halcyon.txt", CALL.encode())
    assert a["status"] == "done" and a["source_type"] == "transcript" and a["facts"] >= 1 and a["revision"] == 1
    b = drop(c, "call-halcyon.txt", CALL.encode())
    assert b["status"] == "done" and b["duplicate"] and b["doc_id"] == a["doc_id"] and b["facts"] == a["facts"]
    assert len([r for r in c.svc.store.rows(S.runs) if r["kind"] == "population"]) == 1  # nothing was extracted twice
    changed = drop(c, "call-halcyon.txt", (CALL + "[00:00:40] Dana Agent: Halcyon Freight relies on Bulk Export as well.\n").encode())
    assert changed["revision"] == 2 and changed["doc_id"] != a["doc_id"] and not changed["duplicate"] and changed["facts"] > a["facts"]
    assert c.svc.store.get(S.documents, a["doc_id"])["status"] == "superseded"


def test_several_files_are_one_batch_and_a_bad_one_does_not_stop_the_rest(c):
    c.up.gather_s = 0.5
    ids = [c.post("/ui/uploads", params={"name": n}, content=d).json()["id"]
           for n, d in (("review.docx", make_docx()), ("scan.pdf", make_pdf([[]])), ("deck.pptx", make_pptx()), ("call.txt", CALL.encode()))]
    assert c.up.wait(60)
    got = {u["name"]: u for u in c.get("/ui/uploads", params={"ids": ",".join(ids)}).json()["items"]}
    assert got["scan.pdf"]["status"] == "failed" and "no text" in got["scan.pdf"]["error"] and got["scan.pdf"]["doc_id"] is None
    assert all(got[n]["status"] == "done" and got[n]["facts"] >= 1 for n in ("review.docx", "deck.pptx", "call.txt"))
    runs = c.svc.store.rows(S.runs)
    assert sum(r["kind"] == "discovery" for r in runs) == 1 and sum(r["kind"] == "population" for r in runs) == 1
    assert sorted(next(r for r in runs if r["kind"] == "population")["params"]["doc_ids"]) == sorted(got[n]["doc_id"] for n in ("review.docx", "deck.pptx", "call.txt"))
    assert got["review.docx"]["at"] and c.get(f"/ui/documents/{got['review.docx']['doc_id']}").json()["meta"]["date"] == "2026-09-14"


def test_what_is_refused_at_the_door(c):
    assert drop(c, "photo.png", b"\x89PNG").status_code == 415
    assert drop(c, "empty.pdf", b"").status_code == 400
    c.up.max_bytes = 100
    r = drop(c, "big.txt", b"x" * 200)
    assert r.status_code == 413 and "larger than" in r.json()["detail"]
    assert c.get("/ui/uploads/nope").status_code == 404 and c.get("/ui/uploads").json()["items"] == []


def test_viewers_cannot_add_sources_and_curators_can(c):
    for name, role in (("George", "admin"), ("Vik", "viewer"), ("Cara", "curator")):
        assert c.post("/ui/team/members", json={"name": name, "role": role}, headers={"x-ontosvc-actor": "George"}).status_code == 201
    r = c.post("/ui/uploads", params={"name": "call.txt"}, content=CALL.encode(), headers={"x-ontosvc-actor": "Vik"})
    assert r.status_code == 403 and "curator" in r.json()["detail"]
    u = drop(c, "call.txt", CALL.encode(), headers={"x-ontosvc-actor": "Cara"})
    assert u["status"] == "done" and u["by"] == "Cara"


def test_with_no_ontology_files_wait_until_there_is_enough_to_propose_one(tmp_path):
    svc = Service(Store(), HeuristicBackend(), Settings(database_url="sqlite://", upload_dir=str(tmp_path)))
    c = TestClient(create_app(svc))
    c.up = c.app.state.uploads
    one = drop(c, "review.docx", make_docx())
    assert one["status"] == "done" and one["pending"] and one["facts"] == 0 and "no ontology" in one["note"] and one["doc_id"]  # kept, not lost
    assert not svc.store.ontology().active_classes()
    # more of the same kind of thing arrives: now the table repeats, a class is proposed, and the waiting file is read too
    more = [c.post("/ui/uploads", params={"name": n}, content=d).json()["id"] for n, d in
            (("a.md", b"# Accounts\n\n| Customer | Plan | Seats |\n|---|---|---|\n| Acme Corp | Summit | 250 |\n| Globex | Launch | 40 |\n"),
             ("b.md", b"# More accounts\n\n| Customer | Plan | Seats |\n|---|---|---|\n| Initech | Summit | 12 |\n| Hooli | Apex | 900 |\n"),
             ("c.pdf", note_pdf()))]
    assert c.up.wait(60)
    assert svc.store.ontology().active_classes()
    again = c.get(f"/ui/uploads/{one['id']}").json()
    assert not again["pending"] and again["note"] is None and again["facts"] >= 1 and svc.store.get(S.documents, one["doc_id"])["status"] == "extracted"
    assert all(u["status"] == "done" and not u["pending"] for u in c.get("/ui/uploads", params={"ids": ",".join(more)}).json()["items"])


def test_unfinished_uploads_are_picked_up_after_a_restart(c, tmp_path):
    from ontosvc.uploads import Uploads

    st = c.svc.store
    waiting = st.insert(S.runs, kind="upload", status="queued", started_at=S.now(), stats={"stage": "queued"},
                        params={"name": "call.txt", "size": len(CALL), "sha256": "0" * 64, "by": "George", "ref": "upload:call.txt", "modified": None})
    lost = st.insert(S.runs, kind="upload", status="running", started_at=S.now(), stats={"stage": "reading"},
                     params={"name": "gone.pdf", "size": 1, "sha256": "0" * 64, "by": "George", "ref": "upload:gone.pdf", "modified": None})
    spool = tmp_path / "again"
    spool.mkdir()
    (spool / waiting).write_bytes(CALL.encode())
    up = Uploads(c.svc, spool)
    up.gather_s = 0.01
    assert up.recover() == 1 and up.wait(60)
    assert up.get(waiting)["status"] == "done" and up.get(waiting)["facts"] >= 1
    assert up.get(lost)["status"] == "failed" and "Drop it again" in up.get(lost)["error"]


def test_removing_an_uploaded_source_takes_its_facts_with_it(c):
    u = drop(c, "northwind-review.pdf", note_pdf())
    before = c.get(f"/ui/documents/{u['doc_id']}").json()
    assert before["facts"]
    assert c.delete(f"/documents/{u['doc_id']}", params={"reviewer": "George"}).status_code == 200
    live = {a["id"]: a for a in c.svc.store.rows(S.assertions) if a["id"] in before["facts"]}
    assert all(a["status"] == "retracted" for a in live.values())
    assert c.get("/ui/documents", params={"q": "Northwind"}).json()["total"] == 0


def test_the_command_line_reads_the_same_formats(tmp_path):
    from ontosvc import ingest as I

    (tmp_path / "a.pdf").write_bytes(note_pdf())
    (tmp_path / "b.docx").write_bytes(make_docx())
    (tmp_path / "c.txt").write_text(CALL)
    (tmp_path / "skip.png").write_bytes(b"\x89PNG")
    st = Store()
    ids = I.sync(st, I.DirectoryConnector(tmp_path))
    assert len(ids) == 3 and sorted(st.get(S.documents, i)["source_type"] for i in ids) == ["page", "page", "transcript"]
    time.sleep(0)
