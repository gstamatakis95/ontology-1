"""Files people hand over: PDF, Word, PowerPoint, Markdown, plain text, HTML, subtitles and JSON.

Every file becomes the same thing a connector produces: a RawDoc with one canonical text body and segments
that carry character offsets into it. From there the file is an ordinary source: redacted, chunked, stored
as a revision, read by both agents, cited by offset.

Office files are read with the standard library (they are zip archives of XML). PDF needs `pypdf`.
A scanned PDF has no text to read and is refused with a reason; there is no OCR here.
"""
from __future__ import annotations

import io
import json
import re
import zipfile
from collections import Counter
from pathlib import PurePath
from typing import Any
from xml.etree import ElementTree as ET

from . import ingest as I
from .ingest import RawDoc, Segment

# suffix -> (what a person would call it, how the reader treats it)
KINDS: dict[str, str] = {
    ".pdf": "PDF", ".docx": "Word document", ".pptx": "Slides", ".md": "Markdown", ".markdown": "Markdown",
    ".txt": "Text file", ".text": "Text file", ".html": "Web page", ".htm": "Web page", ".xhtml": "Web page",
    ".vtt": "Call transcript", ".srt": "Call transcript", ".json": "JSON export",
}
SUPPORTED = tuple(KINDS)


class Unreadable(ValueError):
    """The file cannot be turned into text. The message is written for the person who dropped it."""


def kind_of(name: str) -> str | None:
    return KINDS.get(PurePath(name).suffix.lower())


def decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _squash(s: str) -> str:
    return " ".join(s.replace("\u00a0", " ").split())


# ---- text that is already laid out as lines: Markdown, plain text, and what the Office readers emit -----------

_HEAD = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_RULE = re.compile(r"^\|[\s|:-]+\|?$")


def page_from_lines(lines: list[str], ref: str, title: str = "", meta: dict[str, Any] | None = None) -> RawDoc:
    """A page out of Markdown-shaped lines: `#` headings open sections, runs of `|` lines are tables.
    Blank lines are dropped, so every offset points at words."""
    body, segs = "", []
    path: list[tuple[int, str]] = []
    sec_start, table_start, header, n_rows = 0, None, [], 0

    def heading_path() -> str:
        return " > ".join(h for _, h in path)

    def close_table() -> None:
        nonlocal table_start
        if table_start is not None:
            segs.append(Segment(table_start, len(body), "table", heading=heading_path() or title, meta={"header": header, "n_rows": max(0, n_rows - 1)}))
            table_start = None

    def close_section() -> None:
        nonlocal sec_start
        close_table()
        if body[sec_start:].strip():
            segs.append(Segment(sec_start, len(body), "section", heading=heading_path() or title))
        sec_start = len(body)

    fenced = False
    for raw in lines:
        line = raw.rstrip()
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not line.strip():
            close_table()
            continue
        m = None if fenced else _HEAD.match(line)
        if m:
            close_section()
            level = len(m.group(1))
            while path and path[-1][0] >= level:
                path.pop()
            path.append((level, _squash(m.group(2).strip("# "))))
            body += "#" * level + " " + path[-1][1] + "\n"
            continue
        if not fenced and line.lstrip().startswith("|"):
            line = line.strip()
            if table_start is None:
                table_start, n_rows = len(body), 0
                header = [_squash(c) for c in line.strip("|").split("|")]
            if not _RULE.match(line):
                n_rows += 1
            body += line + "\n"
            continue
        close_table()
        body += (line if fenced else _squash(line)) + "\n"
    close_section()
    if not title:
        title = next((h for s in segs if s.kind == "section" and (h := (s.heading or "").split(" > ")[0])), "") or ref
    return RawDoc("page", ref, title, body, segs, meta or {})


_STAMP = re.compile(r"^\s*[\[(]?\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d+)?[\])]?\s*[-–]?\s*")
_NAME = re.compile(r"^[A-Z][\w.'\-]*(?: (?:[A-Z(][\w.'\-()]*|de|van|von|der|la|bin|al)){0,3}$")


def looks_like_transcript(lines: list[str]) -> bool:
    """Speaker-labelled lines ("Dana: hello"), with at least two people who each speak more than once."""
    full = [ln for ln in lines if ln.strip()]
    who: Counter[str] = Counter()
    for ln in full:
        m = I._SPEAKER.match(_STAMP.sub("", ln.strip()))
        if m and _NAME.match(m.group(1).strip()):
            who[m.group(1).strip()] += 1
    again = {k: n for k, n in who.items() if n >= 2}
    turns = sum(again.values())
    return len(again) >= 2 and turns >= 4 and turns >= 0.3 * len(full)


def transcript_from_lines(lines: list[str], ref: str, title: str = "", meta: dict[str, Any] | None = None) -> RawDoc:
    turns: list[dict[str, Any]] = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        stamp = _STAMP.match(s)
        rest = s[stamp.end():] if stamp else s
        m = I._SPEAKER.match(rest)
        if m and _NAME.match(m.group(1).strip()):
            turns.append({"speaker": m.group(1).strip(), "text": m.group(2), "t": stamp.group().strip(" []()-–") if stamp else None})
        elif turns:
            turns[-1]["text"] += " " + rest
        else:
            turns.append({"speaker": "Unknown", "text": rest})
    return I._build_transcript(ref, title or ref, turns, meta or {})


def _text_doc(text: str, ref: str, title: str, meta: dict[str, Any]) -> RawDoc:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if looks_like_transcript(lines):
        return transcript_from_lines(lines, ref, title, meta)
    return page_from_lines(lines, ref, title, meta)


# ---- PDF ---------------------------------------------------------------------------------------------------

_BULLET = re.compile(r"^(?:[•●▪◦‣·*\-–]|\(?\d{1,3}[.)]|\(?[a-zA-Z][.)])\s+")
_ENDS = (".", "!", "?", ":", ";", "”", '"', ")")


def _furniture(pages: list[list[str]]) -> set[str]:
    """Running heads, footers and page numbers: the same line (digits aside) at the edge of most pages."""
    if len(pages) < 3:
        return set()
    seen: Counter[str] = Counter()
    for lines in pages:
        for key in {re.sub(r"\d+", "#", ln) for ln in lines[:2] + lines[-2:]}:
            seen[key] += 1
    return {k for k, n in seen.items() if n >= max(3, 0.6 * len(pages))}


def unwrap(lines: list[str]) -> list[str]:
    """PDF text comes one printed line at a time. Join the lines of a paragraph back together, so that a
    sentence is not cut where the page happened to wrap it."""
    full = [len(ln) for ln in lines if len(ln) > 20]
    width = sorted(full)[int(len(full) * 0.9)] if full else 0  # about the width of a full line
    out: list[str] = []
    last = 0  # length of the printed line that currently ends the paragraph
    for ln in lines:
        if not ln:
            continue
        prev = out[-1] if out else ""
        start_new = (not prev or bool(_BULLET.match(ln)) or ln.startswith(("|", "#")) or prev.startswith(("|", "#"))
                     or (prev.endswith(_ENDS) and last < 0.75 * width) or (last < 0.55 * width and not prev.endswith((",", "-"))))
        if start_new:
            out.append(ln)
        elif prev.endswith("-") and len(prev) > 1 and prev[-2].isalpha() and ln[:1].islower():
            out[-1] = prev[:-1] + ln  # a word hyphenated across the line break
        else:
            out[-1] = prev + " " + ln
        last = len(ln)
    return out


_CELL = re.compile(r"\S+(?: \S+)*")


def pdf_tables(layout: str) -> list[list[list[str]]]:
    """Tables in the text of one page as the layout reader prints it: columns are runs of words set apart by two or
    more spaces, and they line up from row to row. A cell that wraps continues on the next line in its own column."""
    lines = layout.replace("\r", "\n").split("\n")
    tables, i = [], 0
    while i < len(lines):
        head = [(m.start(), m.group()) for m in _CELL.finditer(lines[i])]
        if len(head) < 3:
            i += 1
            continue
        starts, rows, j, blank = [c[0] for c in head], [[c[1] for c in head]], i + 1, 0
        while j < len(lines):
            cells = [(m.start(), m.group()) for m in _CELL.finditer(lines[j])]
            if not cells:
                blank += 1
                if blank > 1:
                    break
                j += 1
                continue
            cols = [min(range(len(starts)), key=lambda k: abs(starts[k] - c[0])) for c in cells]
            if len(set(cols)) != len(cols) or any(abs(starts[k] - c[0]) > 3 for k, c in zip(cols, cells)):
                break
            if len(cells) < max(2, (len(starts) + 1) // 2) and len(rows) > 1:  # the rest of a wrapped cell
                for k, c in zip(cols, cells):
                    rows[-1][k] = (rows[-1][k] + " " + c[1]).strip()
            else:
                row = [""] * len(starts)
                for k, c in zip(cols, cells):
                    row[k] = c[1]
                rows.append(row)
            blank = 0
            j += 1
        if len(rows) >= 3 or (len(rows) == 2 and all(rows[1])):
            tables.append(rows)
            i = j
        else:
            i += 1
    return tables


def find_tables(lines: list[str], tables: list[list[list[str]]]) -> list[tuple[int, int, list[str]]]:
    """Where each table sits in the plain lines of the page, and the Markdown rows to put there instead.
    The plain reader keeps the reading order of multi-column pages, the layout reader keeps the columns of a
    table, so each is used for what it gets right. A table that cannot be found word for word is left alone."""
    out: list[tuple[int, int, list[str]]] = []
    for rows in tables:
        want = Counter(w for r in rows for c in r for w in c.split())
        head = " ".join(c for c in rows[0] if c)
        for a, ln in enumerate(lines):
            if ln != head or any(x <= a < y for x, y, _ in out):
                continue
            left, b = want.copy(), a
            while b < len(lines):
                words = Counter(lines[b].split())
                if any(left[w] < n for w, n in words.items()):
                    break
                left -= words
                b += 1
            if not +left:
                out.append((a, b, ["| " + " | ".join(c.replace("|", "/") for c in rows[0]) + " |", "|" + "---|" * len(rows[0]),
                                   *["| " + " | ".join(c.replace("|", "/") for c in r) + " |" for r in rows[1:]]]))
                break
    return sorted(out)


def _page_lines(page: Any) -> list[tuple[str, float, float]]:
    """The printed lines of one page with where each sits (height on the page) and how large its type is."""
    lines: list[tuple[str, float, float]] = []
    cur: list[str] = []
    pos: list[float | None] = [None, None]

    def flush() -> None:
        text = _squash("".join(cur))
        if text:
            lines.append((text, pos[0] or 0.0, pos[1] or 0.0))
        cur.clear()
        pos[0] = pos[1] = None

    def visit(text: str, cm: Any, tm: Any, _font: Any, size: Any) -> None:
        parts = text.split("\n")
        for k, part in enumerate(parts):
            if k:
                flush()
            if part.strip():
                if pos[0] is None:
                    try:
                        pos[0] = float(tm[5]) * float(cm[3]) + float(cm[5])
                        pos[1] = round(float(size or 0) * (abs(float(tm[3])) or abs(float(tm[0])) or 1.0), 1)
                    except (TypeError, ValueError, IndexError):
                        pos[0], pos[1] = 0.0, 0.0
            cur.append(part)

    page.extract_text(visitor_text=visit)
    flush()
    return lines


def _paragraphs(lines: list[tuple[str, float, float]], body_size: float, levels: dict[float, int]) -> list[str]:
    """Join printed lines into paragraphs using the gaps between them, and mark lines set in larger type as headings."""
    gaps = sorted(a[1] - b[1] for a, b in zip(lines, lines[1:]) if a[2] == b[2] == body_size and 0 < a[1] - b[1] < 4 * body_size)
    step = gaps[len(gaps) // 4] if gaps else 0.0  # the ordinary distance between two lines of one paragraph
    if not step:
        return unwrap([t for t, _, _ in lines])
    out: list[str] = []
    prev: tuple[str, float, float] | None = None
    for ln in lines:
        text, y, size = ln
        if size in levels and len(text) <= 150:
            if prev is not None and prev[2] == size and out and out[-1].startswith("#") and 0 < prev[1] - y < 1.6 * size:
                out[-1] += " " + text  # a heading that runs over two lines
            else:
                out.append("#" * levels[size] + " " + text)
        elif (prev is None or prev[2] != size or not 0 < prev[1] - y <= 1.35 * step or _BULLET.match(text) or out[-1].startswith("#")):
            out.append(text)
        elif out[-1].endswith("-") and len(out[-1]) > 1 and out[-1][-2].isalpha() and text[:1].islower():
            out[-1] = out[-1][:-1] + text
        else:
            out[-1] += " " + text
        prev = ln
    return out


def _table_segments(body: str, start: int, heading: str) -> list[Segment]:
    out, pos, t0, header, n = [], start, None, [], 0
    for line in body[start:].split("\n"):
        if line.startswith("|"):
            if t0 is None:
                t0, header, n = pos, [_squash(c) for c in line.strip("|").split("|")], 0
            n += 0 if _RULE.match(line) else 1
        elif t0 is not None:
            out.append(Segment(t0, pos, "table", heading=heading, meta={"header": header, "n_rows": n - 1}))
            t0 = None
        pos += len(line) + 1
    return out


def parse_pdf(data: bytes, ref: str, title: str = "") -> RawDoc:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError as e:  # pragma: no cover
        raise Unreadable("Reading PDF files needs the pypdf package (pip install pypdf).") from e
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise Unreadable("This PDF is protected with a password. Remove the password and drop it again.")
        pages, layouts = [], []
        for p in reader.pages:
            pages.append(_page_lines(p))
            try:
                layouts.append(p.extract_text(extraction_mode="layout") or "")
            except Exception:  # noqa: BLE001  the layout reader is a refinement; the plain text is enough to go on
                layouts.append("")
        info = reader.metadata or {}
        doc_title = _squash(str(info.get("/Title") or ""))
        if re.match(r"(?i)^(untitled|document\d*|microsoft word\b.*|.*\.(docx?|pdf|pptx?|rtf|odt))$", doc_title):
            doc_title = ""  # what a writing program fills in when nobody gave a title
        made = str(info.get("/ModDate") or info.get("/CreationDate") or "")
    except Unreadable:
        raise
    except (PyPdfError, ValueError, KeyError, RecursionError, AttributeError, TypeError, OSError, IndexError) as e:
        raise Unreadable(f"This file could not be read as a PDF ({type(e).__name__}). It may be damaged.") from e
    if sum(len(t) for p in pages for t, _, _ in p) < 20:
        raise Unreadable("This PDF has no text in it. It is probably a scan: only PDFs with selectable text can be read (there is no OCR).")
    drop = _furniture([[t for t, _, _ in p] for p in pages])
    pages = [[ln for i, ln in enumerate(p) if not ((i < 2 or i >= len(p) - 2) and re.sub(r"\d+", "#", ln[0]) in drop)] for p in pages]
    meta: dict[str, Any] = {"pages": len(pages)}
    m = re.match(r"D:(\d{4})(\d{2})(\d{2})", made)
    if m and "1990" <= m.group(1) <= "2100":
        meta["date"] = "-".join(m.groups())
    flat = [t for p in pages for t, _, _ in p]
    if looks_like_transcript(flat):
        return transcript_from_lines(flat, ref, title or doc_title, meta)
    sizes: Counter[float] = Counter()
    for p in pages:
        for t, _, size in p:
            sizes[size] += len(t)
    body_size = sizes.most_common(1)[0][0]
    big = sorted((z for z in sizes if z >= 1.12 * body_size and body_size > 0), reverse=True)
    levels = {z: min(i + 1, 4) for i, z in enumerate(big)}  # the largest type is the top heading
    out: list[str] = []
    marks: list[tuple[int, int]] = []  # (index of the first line of the page, page number)
    for n, (p, lay) in enumerate(zip(pages, layouts), 1):
        marks.append((len(out), n))
        spans, at = find_tables([t for t, _, _ in p], pdf_tables(lay)), 0
        for a, b, md in spans:
            out += _paragraphs(p[at:a], body_size, levels) + ["", *md, ""]
            at = b
        out += _paragraphs(p[at:], body_size, levels)
    raw = page_from_lines(out, ref, title or doc_title, meta)
    if not any(ln.startswith("#") for ln in out):  # no headings to go by: one section per page, named after the page
        body, segs = "", []
        bounds = [i for i, _ in marks] + [len(out)]
        for (first, n), last in zip(marks, bounds[1:]):
            start = len(body)
            for ln in out[first:last]:
                if ln.strip():
                    body += (ln.strip() if ln.startswith("|") else _squash(ln)) + "\n"
            if body[start:].strip():
                segs += _table_segments(body, start, f"Page {n}")
                segs.append(Segment(start, len(body), "section", heading=f"Page {n}", meta={"page": n}))
        raw = RawDoc("page", ref, title or doc_title or ref, body, segs, meta)
    return raw


# ---- Word and PowerPoint: zip archives of XML ----------------------------------------------------------------------

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_DC = "{http://purl.org/dc/terms/}"
MAX_XML = 80 * 1024 * 1024  # a zip bomb stops here


def _zip_xml(z: zipfile.ZipFile, name: str) -> ET.Element | None:
    try:
        info = z.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_XML:
        raise Unreadable("This file unpacks to more than the reader accepts.")
    raw = z.read(name)
    if b"<!DOCTYPE" in raw[:2048] or b"<!ENTITY" in raw[:2048]:  # Office never writes one; refuse entity tricks
        raise Unreadable("This file has an unexpected structure and was not read.")
    return ET.fromstring(raw)


def _office(data: bytes, what: str) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise Unreadable(f"This is not a readable {what}. Old binary formats (.doc, .ppt) are not supported: save it as .docx, .pptx or PDF.") from e


def _core_date(z: zipfile.ZipFile) -> str | None:
    core = _zip_xml(z, "docProps/core.xml")
    if core is None:
        return None
    for tag in ("modified", "created"):
        el = core.find(_DC + tag)
        if el is not None and el.text and re.match(r"\d{4}-\d{2}-\d{2}", el.text):
            return el.text[:10]
    return None


def _w_text(el: ET.Element) -> str:
    out = []
    for n in el.iter():
        if n.tag == _W + "t":
            out.append(n.text or "")
        elif n.tag in (_W + "tab",):
            out.append(" ")
        elif n.tag in (_W + "br", _W + "cr"):
            out.append(" ")
    return _squash("".join(out))


def parse_docx(data: bytes, ref: str, title: str = "") -> RawDoc:
    with _office(data, "Word document") as z:
        doc = _zip_xml(z, "word/document.xml")
        if doc is None:
            raise Unreadable("This is not a readable Word document (.docx).")
        date = _core_date(z)
    body_el = doc.find(_W + "body")
    lines: list[str] = []
    for el in (body_el if body_el is not None else []):
        if el.tag == _W + "p":
            text = _w_text(el)
            if not text:
                lines.append("")
                continue
            ppr = el.find(_W + "pPr")
            style = ppr.find(_W + "pStyle") if ppr is not None else None
            sval = (style.get(_W + "val") or "") if style is not None else ""
            hm = re.match(r"(?i)heading\s*(\d)", sval)
            if hm or sval.lower() == "title":
                lines += ["", "#" * (int(hm.group(1)) if hm else 1) + " " + text]
            elif ppr is not None and ppr.find(_W + "numPr") is not None or sval.lower().startswith("list"):
                lines.append("- " + text)
            else:
                lines += ["", text]
        elif el.tag == _W + "tbl":
            rows = [[_w_text(c).replace("|", "/") for c in tr.findall(_W + "tc")] for tr in el.findall(_W + "tr")]
            rows = [r for r in rows if any(r)]
            if rows:
                lines.append("")
                lines.append("| " + " | ".join(rows[0]) + " |")
                lines.append("|" + "---|" * len(rows[0]))
                lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
                lines.append("")
    if not any(ln.strip() for ln in lines):
        raise Unreadable("This Word document has no text in it.")
    if looks_like_transcript(lines):
        return transcript_from_lines(lines, ref, title, {"date": date} if date else {})
    return page_from_lines(lines, ref, title, {"date": date} if date else {})


def parse_pptx(data: bytes, ref: str, title: str = "") -> RawDoc:
    with _office(data, "PowerPoint file") as z:
        names = sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=lambda n: int(re.findall(r"\d+", n)[-1]))
        slides = [_zip_xml(z, n) for n in names]
        date = _core_date(z)
    lines: list[str] = []
    for i, s in enumerate(slides, 1):
        if s is None:
            continue
        head, rest = "", []
        for sp in s.iter(_P + "sp"):
            ph = sp.find(f"{_P}nvSpPr/{_P}nvPr/{_P}ph")
            paras = [_squash("".join(t.text or "" for t in p.iter(_A + "t"))) for p in sp.iter(_A + "p")]
            paras = [p for p in paras if p]
            if ph is not None and ph.get("type") in ("title", "ctrTitle") and paras and not head:
                head = " ".join(paras)
            else:
                rest += paras
        for tbl in s.iter(_A + "tbl"):
            rows = [[_squash("".join(t.text or "" for t in c.iter(_A + "t"))).replace("|", "/") for c in tr.findall(_A + "tc")] for tr in tbl.findall(_A + "tr")]
            rows = [r for r in rows if any(r)]
            if rows:
                rest += ["", "| " + " | ".join(rows[0]) + " |", "|" + "---|" * len(rows[0]), *["| " + " | ".join(r) + " |" for r in rows[1:]], ""]
        if head or rest:
            lines += ["", f"## {head or f'Slide {i}'}", *rest]
    if not any(ln.strip() for ln in lines):
        raise Unreadable("These slides have no text in them.")
    return page_from_lines(lines, ref, title, {"slides": len(slides), **({"date": date} if date else {})})


# ---- HTML ----------------------------------------------------------------------------------------------------------

def parse_html(text: str, ref: str, title: str = "") -> RawDoc:
    from bs4 import BeautifulSoup, Comment, Doctype

    soup = BeautifulSoup(text, "html.parser")
    for node in soup.find_all(string=lambda t: isinstance(t, (Comment, Doctype))):
        node.extract()
    doc_title = _squash(soup.title.get_text()) if soup.title else ""
    for tag in soup(["script", "style", "noscript", "template", "svg", "nav", "head"]):
        tag.decompose()
    plain = [_squash(ln) for ln in soup.get_text("\n").split("\n")]
    plain = [ln for ln in plain if ln]
    raw = I.parse_confluence_storage(str(soup), ref, title or doc_title or ref)
    if len(raw.body) < 0.6 * sum(len(ln) for ln in plain):  # markup the structured reader does not walk: keep every word instead
        raw = page_from_lines([x for ln in plain for x in (ln, "")], ref, title or doc_title)
    if not raw.body.strip():
        raise Unreadable("This page has no text in it.")
    return raw


# ---- one door ------------------------------------------------------------------------------------------------------

def parse_bytes(name: str, data: bytes, ref: str | None = None) -> RawDoc:
    """Read one file. `name` decides the format; `ref` is the stable id of the source (default: the name)."""
    p = PurePath(name)
    suf, stem = p.suffix.lower(), p.stem
    ref = ref or p.name
    if suf not in KINDS:
        raise Unreadable(f"{suf or 'Files without an extension'} is not a kind of file the reader knows. It reads {', '.join(s[1:] for s in SUPPORTED)}.")
    if not data:
        raise Unreadable("This file is empty.")
    if suf == ".pdf":
        raw = parse_pdf(data, ref, "")
    elif suf == ".docx":
        raw = parse_docx(data, ref, "")
    elif suf == ".pptx":
        raw = parse_pptx(data, ref, "")
    else:
        text = decode(data)
        if suf == ".json":
            try:
                d = json.loads(text)
            except ValueError as e:
                raise Unreadable(f"This is not valid JSON ({e}).") from e
            if not isinstance(d, dict):
                raise Unreadable("This JSON is not a transcript ({\"turns\": [...]}) or a page ({\"storage\": \"...\"}).")
            ref = str(d.get("id") or ref)  # an export names its own source
            if d.get("source_type") == "page" or "storage" in d:
                raw = I.parse_confluence_storage(str(d.get("storage", d.get("body", ""))), ref, d.get("title", stem),
                                                 {k: v for k, v in d.items() if k not in ("storage", "body", "title")})
            elif isinstance(d.get("turns"), list):
                raw = I.parse_transcript_json(d, ref)
            else:
                raise Unreadable("This JSON is not a transcript ({\"turns\": [...]}) or a page ({\"storage\": \"...\"}).")
        elif suf in (".vtt", ".srt"):
            raw = I.parse_vtt_srt(text, ref, stem)
        elif suf in (".html", ".htm", ".xhtml"):
            raw = parse_html(text, ref, "")
        else:
            raw = _text_doc(text, ref, "", {})
    if not raw.body.strip():
        raise Unreadable("No text could be read from this file.")
    if not raw.title or raw.title == ref:
        raw.title = re.sub(r"[_\-]+", " ", stem).strip() or ref
    raw.meta = {**raw.meta, "format": suf[1:]}
    return raw
