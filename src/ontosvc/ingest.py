"""Ingestion: connectors, parsers, PII redaction, segmentation and chunking.

Every source becomes an immutable, revisioned Document with a canonical text body.
Segments (speaker turns, page sections) and chunks carry character offsets into
that body, so each extracted fact can cite a stable span.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Protocol

from . import store as S
from .store import Store


@dataclass
class Segment:
    start: int
    end: int
    kind: str  # turn | section | table
    speaker: str | None = None
    role: str | None = None
    heading: str | None = None
    t_start: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class RawDoc:
    source_type: str  # transcript | page
    source_ref: str
    title: str
    body: str
    segments: list[Segment]
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Chunk:
    id: str
    doc_id: str
    idx: int
    start: int
    end: int
    text: str
    source_type: str = "transcript"
    segments: list[dict[str, Any]] = field(default_factory=list)  # offsets relative to the chunk
    doc_meta: dict[str, Any] = field(default_factory=dict)


# ---- transcripts -----------------------------------------------------------------

def _build_transcript(ref: str, title: str, turns: Iterable[dict[str, Any]], meta: dict[str, Any]) -> RawDoc:
    roles = {p["name"]: p.get("role") for p in meta.get("participants", []) if isinstance(p, dict)}
    body, segs = "", []
    for t in turns:
        text = " ".join(str(t.get("text", "")).split())
        if not text:
            continue
        speaker = (t.get("speaker") or "Unknown").strip()
        prefix = f"{speaker}: "
        start = len(body) + len(prefix)
        body += prefix + text + "\n"
        segs.append(Segment(start, start + len(text), "turn", speaker=speaker,
                            role=t.get("role") or roles.get(speaker), t_start=t.get("t")))
    return RawDoc("transcript", ref, title, body, segs, meta)


def parse_transcript_json(data: dict[str, Any] | str, ref: str = "") -> RawDoc:
    d = json.loads(data) if isinstance(data, str) else data
    meta = {k: v for k, v in d.items() if k not in ("turns", "title")}
    return _build_transcript(ref or d.get("id", "transcript"), d.get("title", ref), d.get("turns", []), meta)


_CUE = re.compile(r"(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3})\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3})")
_VOICE = re.compile(r"^<v\s+([^>]+)>(.*?)(?:</v>)?$", re.S)
_SPEAKER = re.compile(r"^([A-Z][\w .'\-()]{0,48}?):\s+(.*)$", re.S)


def parse_vtt_srt(text: str, ref: str, title: str = "", meta: dict[str, Any] | None = None) -> RawDoc:
    """WebVTT and SRT share the cue shape; speakers come from <v Name> tags or a 'Name:' prefix."""
    turns: list[dict[str, Any]] = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        lines = [ln for ln in block.strip().split("\n") if ln.strip()]
        idx = next((i for i, ln in enumerate(lines) if _CUE.search(ln)), None)
        if idx is None:
            continue
        t0 = _CUE.search(lines[idx]).group(1)  # type: ignore[union-attr]
        payload = " ".join(lines[idx + 1:]).strip()
        m = _VOICE.match(payload) or _SPEAKER.match(payload)
        speaker, said = (m.group(1).strip(), m.group(2).strip()) if m else (None, re.sub(r"<[^>]+>", "", payload))
        if turns and (speaker is None or speaker == turns[-1]["speaker"]):
            turns[-1]["text"] += " " + said  # continuation cue of the same speaker
        else:
            turns.append({"speaker": speaker or "Unknown", "t": t0, "text": said})
    return _build_transcript(ref, title or ref, turns, meta or {})


def parse_transcript_text(text: str, ref: str, title: str = "", meta: dict[str, Any] | None = None) -> RawDoc:
    turns: list[dict[str, Any]] = []
    for ln in text.splitlines():
        m = _SPEAKER.match(ln.strip())
        if m:
            turns.append({"speaker": m.group(1).strip(), "text": m.group(2)})
        elif ln.strip() and turns:
            turns[-1]["text"] += " " + ln.strip()
        elif ln.strip():
            turns.append({"speaker": "Unknown", "text": ln.strip()})
    return _build_transcript(ref, title or ref, turns, meta or {})


# ---- Confluence-style pages --------------------------------------------------------

def parse_confluence_storage(html: str, ref: str, title: str = "", meta: dict[str, Any] | None = None) -> RawDoc:
    """Convert Confluence storage-format XHTML to canonical Markdown with section and table segments."""
    from bs4 import BeautifulSoup, NavigableString, Tag

    soup = BeautifulSoup(html, "html.parser")
    body = ""
    segs: list[Segment] = []
    path: list[tuple[int, str]] = []
    sec_start = 0

    def heading_path() -> str:
        return " > ".join(h for _, h in path)

    def close_section() -> None:
        nonlocal sec_start
        if body[sec_start:].strip():
            segs.append(Segment(sec_start, len(body), "section", heading=heading_path() or title))
        sec_start = len(body)

    def text_of(node: Any) -> str:
        return " ".join(node.get_text(" ", strip=True).split())

    def walk(node: Any) -> None:
        nonlocal body, sec_start
        for ch in node.children:
            if isinstance(ch, NavigableString):
                if str(ch).strip() and node.name in (None, "[document]", "div", "ac:rich-text-body", "body"):
                    body += " ".join(str(ch).split()) + "\n"
                continue
            if not isinstance(ch, Tag):
                continue
            name = ch.name.lower()
            if re.fullmatch(r"h[1-6]", name):
                close_section()
                level = int(name[1])
                while path and path[-1][0] >= level:
                    path.pop()
                path.append((level, text_of(ch)))
                body += "#" * level + " " + text_of(ch) + "\n"
            elif name == "p":
                t = text_of(ch)
                if t:
                    body += t + "\n"
            elif name in ("ul", "ol"):
                for li in ch.find_all("li", recursive=False):
                    body += "- " + text_of(li) + "\n"
            elif name == "table":
                rows = [[text_of(c) for c in tr.find_all(["th", "td"])] for tr in ch.find_all("tr")]
                rows = [r for r in rows if any(r)]
                if rows:
                    t0 = len(body)
                    body += "| " + " | ".join(rows[0]) + " |\n"
                    body += "|" + "---|" * len(rows[0]) + "\n"
                    for r in rows[1:]:
                        body += "| " + " | ".join(r) + " |\n"
                    segs.append(Segment(t0, len(body), "table", heading=heading_path() or title,
                                        meta={"header": rows[0], "n_rows": len(rows) - 1}))
            elif name in ("script", "style"):
                continue
            else:  # div, macros (ac:structured-macro, ac:rich-text-body) and other containers
                walk(ch)

    walk(soup)
    close_section()
    return RawDoc("page", ref, title or ref, body, segs, meta or {})


# ---- PII redaction ------------------------------------------------------------------

_PII = [("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")),
        ("CARD", re.compile(r"\b(?:\d[ -]?){13,16}\b")),
        ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
        ("PHONE", re.compile(r"(?<![\w-])\+?\d{1,3}[ .-]?\(?\d{2,4}\)?[ .-]\d{3,4}[ .-]\d{3,4}\b"))]


class Redactor(Protocol):
    def redact(self, text: str) -> tuple[str, list[tuple[int, int, int, int]], list[dict[str, str]]]: ...


class RegexRedactor:
    """Default redactor. Replaces PII with stable tokens (same value, same token) so identity keys
    such as email addresses still resolve entities. Swap for Presidio behind the same interface."""

    def redact(self, text: str) -> tuple[str, list[tuple[int, int, int, int]], list[dict[str, str]]]:
        hits: list[tuple[int, int, str, str]] = []
        for kind, rx in _PII:
            for m in rx.finditer(text):
                if not any(m.start() < e and s < m.end() for s, e, _, _ in hits):
                    hits.append((m.start(), m.end(), kind, m.group()))
        hits.sort()
        out, edits, mapping, pos = "", [], [], 0
        for s, e, kind, val in hits:
            token = f"[{kind}_{hashlib.sha256(val.lower().encode()).hexdigest()[:8]}]"
            out += text[pos:s]
            edits.append((s, e, len(out), len(out) + len(token)))
            out += token
            mapping.append({"token": token, "original": val, "kind": kind})
            pos = e
        return out + text[pos:], edits, mapping


def _remap(pos: int, edits: list[tuple[int, int, int, int]]) -> int:
    shift = 0
    for s, e, ns, ne in edits:
        if pos >= e:
            shift = ne - e
        elif pos > s:
            return ne
        else:
            break
    return pos + shift


# ---- chunking and persistence ---------------------------------------------------------

def make_chunks(raw: RawDoc, max_chars: int = 4800, overlap_turns: int = 1) -> list[tuple[int, int]]:
    """Structure-aware chunk spans: whole speaker turns up to about 1,200 tokens with one turn of
    overlap, or one page section per chunk (long sections are split on line breaks)."""
    spans: list[tuple[int, int]] = []
    if raw.source_type == "transcript":
        turns = [s for s in raw.segments if s.kind == "turn"]
        i = 0
        while i < len(turns):
            j = i
            line_start = raw.body.rfind("\n", 0, turns[i].start) + 1
            while j + 1 < len(turns) and turns[j + 1].end - line_start <= max_chars:
                j += 1
            spans.append((line_start, min(len(raw.body), turns[j].end + 1)))
            if j + 1 >= len(turns):
                break
            i = max(i + 1, j + 1 - overlap_turns)
    else:
        for s in [s for s in raw.segments if s.kind == "section"]:
            a = s.start
            while s.end - a > max_chars:
                cut = raw.body.rfind("\n", a, a + max_chars)
                cut = cut + 1 if cut > a else a + max_chars
                spans.append((a, cut))
                a = cut
            if raw.body[a:s.end].strip():
                spans.append((a, s.end))
    return spans or ([(0, len(raw.body))] if raw.body.strip() else [])


def ingest(store: Store, raw: RawDoc, redactor: Redactor | None = None, max_chars: int = 4800) -> str:
    """Store a document revision. Idempotent on identical content; a changed body creates revision n+1
    and re-validates evidence that pointed at the previous revision."""
    if redactor is not None:
        body, edits, mapping = redactor.redact(raw.body)
        for s in raw.segments:
            s.start, s.end = _remap(s.start, edits), _remap(s.end, edits)
        raw.body = body
    else:
        mapping = []
    prev = store.rows(S.documents, S.documents.c.source_ref == raw.source_ref, order=S.documents.c.revision.desc(), limit=1)
    if prev and prev[0]["body"] == raw.body:
        return prev[0]["id"]
    revision = prev[0]["revision"] + 1 if prev else 1
    doc_id = store.insert(S.documents, source_type=raw.source_type, source_ref=raw.source_ref, title=raw.title,
                          revision=revision, body=raw.body, meta=raw.meta, status="chunked", tenant="default")
    store.insert_many(S.segments, [dict(doc_id=doc_id, idx=i, start=s.start, end=s.end, kind=s.kind, speaker=s.speaker,
                                        role=s.role, heading=s.heading, t_start=s.t_start, meta=s.meta)
                                   for i, s in enumerate(raw.segments)])
    store.insert_many(S.chunks, [dict(doc_id=doc_id, idx=i, start=a, end=b, text=raw.body[a:b])
                                 for i, (a, b) in enumerate(make_chunks(raw, max_chars))])
    store.insert_many(S.pii_map, [dict(doc_id=doc_id, **m) for m in mapping])
    if prev:
        store.update(S.documents, S.documents.c.id == prev[0]["id"], status="superseded")
        revalidate_evidence(store, prev[0]["id"], doc_id, raw.body, revision)
    return doc_id


def revalidate_evidence(store: Store, old_doc: str, new_doc: str, new_body: str, revision: int) -> dict[str, int]:
    """Facts whose quote survives in the new revision are re-pointed; the rest go to review, never deleted."""
    kept = lost = 0
    for ev in store.rows(S.evidence, S.evidence.c.doc_id == old_doc):
        pos = new_body.find(ev["quote"])
        if pos >= 0:
            store.update(S.evidence, S.evidence.c.id == ev["id"], doc_id=new_doc, revision=revision,
                         start=pos, end=pos + len(ev["quote"]))
            kept += 1
        else:
            lost += 1
            if ev["target_kind"] == "assertion" and not store.rows(
                    S.review_items, S.review_items.c.target_id == ev["target_id"], S.review_items.c.status == "open"):
                store.insert(S.review_items, kind="revalidate", target_id=ev["target_id"], status="open", priority=0.6,
                             confidence=0.0, payload={"reason": "source revision no longer contains the quote",
                                                      "quote": ev["quote"], "doc_id": new_doc})
    return {"kept": kept, "lost": lost}


def load_chunks(store: Store, doc_id: str) -> list[Chunk]:
    doc = store.get(S.documents, doc_id)
    if doc is None:
        raise KeyError(doc_id)
    segs = store.rows(S.segments, S.segments.c.doc_id == doc_id, order=S.segments.c.idx)
    out = []
    for c in store.rows(S.chunks, S.chunks.c.doc_id == doc_id, order=S.chunks.c.idx):
        inside = [dict(start=max(s["start"], c["start"]) - c["start"], end=min(s["end"], c["end"]) - c["start"],
                       kind=s["kind"], speaker=s["speaker"], role=s["role"], heading=s["heading"], meta=s["meta"] or {})
                  for s in segs if s["start"] < c["end"] and s["end"] > c["start"]]
        out.append(Chunk(c["id"], doc_id, c["idx"], c["start"], c["end"], c["text"], doc["source_type"], inside,
                         {**(doc["meta"] or {}), "title": doc["title"], "revision": doc["revision"]}))
    return out


def parse_file(path: Path) -> RawDoc:
    text = path.read_text(encoding="utf-8")
    ref, suf = path.name, path.suffix.lower()
    if suf == ".json":
        d = json.loads(text)
        if d.get("source_type") == "page" or "storage" in d:
            return parse_confluence_storage(d.get("storage", d.get("body", "")), d.get("id", ref), d.get("title", ref),
                                            {k: v for k, v in d.items() if k not in ("storage", "body", "title")})
        return parse_transcript_json(d, d.get("id", ref))
    if suf in (".vtt", ".srt"):
        return parse_vtt_srt(text, ref)
    if suf in (".html", ".xhtml", ".xml"):
        return parse_confluence_storage(text, ref, path.stem)
    return parse_transcript_text(text, ref)


# ---- connectors ------------------------------------------------------------------------

class Connector(Protocol):
    def list_changed(self, since: str | None) -> list[str]: ...
    def fetch(self, ref: str) -> RawDoc: ...


class DirectoryConnector:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def list_changed(self, since: str | None = None) -> list[str]:
        return sorted(str(p) for p in self.root.rglob("*") if p.is_file() and p.suffix.lower() in
                      (".json", ".vtt", ".srt", ".txt", ".html", ".xhtml"))

    def fetch(self, ref: str) -> RawDoc:
        return parse_file(Path(ref))


class ConfluenceConnector:
    """Confluence Cloud REST v2. The page version number is used as the upstream revision marker.
    Not exercised against a live site in this repository's tests (HTTP is mocked)."""

    def __init__(self, base_url: str, email: str, api_token: str, space_id: str, client: Any = None):
        import httpx

        self.space_id = space_id
        self.http = client or httpx.Client(base_url=base_url.rstrip("/"), auth=(email, api_token), timeout=30)

    def list_changed(self, since: str | None = None) -> list[str]:
        refs, url = [], f"/wiki/api/v2/spaces/{self.space_id}/pages?limit=100&sort=-modified-date"
        while url:
            data = self.http.get(url).raise_for_status().json()
            for p in data.get("results", []):
                if since and p.get("version", {}).get("createdAt", "") <= since:
                    return refs
                refs.append(p["id"])
            url = data.get("_links", {}).get("next")
        return refs

    def fetch(self, ref: str) -> RawDoc:
        p = self.http.get(f"/wiki/api/v2/pages/{ref}?body-format=storage").raise_for_status().json()
        meta = {"space_id": p.get("spaceId"), "upstream_version": p.get("version", {}).get("number"),
                "date": p.get("version", {}).get("createdAt", "")[:10], "parent_id": p.get("parentId")}
        return parse_confluence_storage(p["body"]["storage"]["value"], f"confluence:{ref}", p.get("title", ref), meta)


def sync(store: Store, connector: Connector, since: str | None = None, redactor: Redactor | None = None) -> list[str]:
    return [ingest(store, connector.fetch(ref), redactor) for ref in connector.list_changed(since)]
