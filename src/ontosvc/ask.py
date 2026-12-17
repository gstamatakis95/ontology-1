"""Ask the graph: a question in plain words, an answer made only of facts on record, each with its source quotes.

The steps, all of them rules (no model call, no cost, the same answer every time):

  1. understand  find the entities, properties and classes the question names, and the time it is about on each axis
                 (asktime.py): a day or period in the world, a moment of our own knowledge, or both;
  2. retrieve    read the facts at that point through the same read side every screen uses (Elasticsearch read models
                 or the in-process fallback), time travel included; with nothing to hold on to, fall back to hybrid search;
  3. select      keep the facts that match, rank them, and number them as citations with their quotes;
  4. write       say it in sentences that each carry a citation number, compare the past with today, draw the timeline.

Optionally a model rewrites step 4 only (`mode=claude`). It sees nothing but the numbered facts and quotes, and an
answer that cites a number it was not given is thrown away in favour of the rules answer.
"""
from __future__ import annotations

import calendar
import datetime as dt
import difflib
import os
import re
import time
from collections import defaultdict
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException

from . import asktime
from . import bitemporal as bt
from . import store as S
from .explore import Explorer

USABLE = ("committed", "superseded", "pending")
MAX_CITED = 8
STOP = set("""a an the of to in on at by for from with about and or is are was were be been being do does did has have had will would
can could should it its this that these those there here what which who whom whose when where why how many much any all some
tell me show give list find us we you i our your their his her they them as so if than then also please per vs not no yes get
got know known knew believe believed think thought say said did does into over under up down out off again ever still just only
kind sort thing things something anything record recorded graph knowledge base system data fact facts currently now today
time during since before after until between last next past previous ago same day week month quarter year change changed changes
history happened happen look looked like have having am s t""".split())
IRREGULAR = {"used": "use", "using": "use", "uses": "use", "ran": "run", "paid": "pay", "pays": "pay", "people": "person", "has": "have",
             "had": "have", "owned": "own", "costs": "price", "cost": "price", "located": "locat", "location": "locat", "based": "locat",
             "employer": "work", "employed": "work", "subscription": "subscrib", "seats": "seat", "users": "seat", "licences": "seat",
             "licenses": "seat", "tier": "plan", "package": "plan"}
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9&.\-]*(?:'[a-z]+)?")
_CMP = re.compile(r"\b(more than|over|above|greater than|at least|less than|under|below|fewer than|at most|exactly)\s+\$?(\d[\d,.]*)\s*(k|m)?\b", re.I)


def stem(w: str) -> str:
    w = w.lower()
    if w in IRREGULAR:
        return IRREGULAR[w]
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith("sses"):
        w = w[:-2]
    elif w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 3:
        w = w[:-1]
    if w.endswith("ing") and len(w) > 5:
        w = w[:-3]
    elif w.endswith("ed") and len(w) > 4:
        w = w[:-2]
    if w.endswith("e") and len(w) > 4:
        w = w[:-1]
    return IRREGULAR.get(w, w)


def _norm(w: str) -> str:
    return re.sub(r"'s$|[.\-&]+$", "", w.lower())


def _key(text: str) -> tuple[str, ...]:
    return tuple(_norm(m.group()) for m in _WORD.finditer(text or ""))


def _nice(d: str | None) -> str:
    if not d:
        return ""
    try:
        x = dt.date.fromisoformat(d[:10])
    except ValueError:
        return d
    return f"{x.day} {calendar.month_abbr[x.month]} {x.year}"


def _moment(t: str | None) -> str:
    if not t:
        return ""
    x = dt.datetime.fromisoformat(t)
    if (x.hour, x.minute) == (23, 59):  # the last instant of a day reads as that day
        return _nice(t)
    return f"{_nice(t)} {x.hour:02d}:{x.minute:02d} UTC"


def _period(f: dict[str, Any]) -> str:
    a, b = f.get("valid_from"), f.get("valid_to")
    if a and b:
        return f"from {_nice(a)} until {_nice(b)}"
    if a:
        return f"since {_nice(a)}"
    if b:
        return f"until {_nice(b)}"
    return ""


def _value(f: dict[str, Any]) -> str:
    return f["object"]["name"] if f.get("object") else str(f.get("value") if f.get("value") is not None else f.get("value_norm") or "")


def _num(v: Any) -> float | None:
    m = re.search(r"-?\d[\d,]*\.?\d*", str(v or ""))
    try:
        return float(m.group().replace(",", "")) if m else None
    except ValueError:
        return None


def _verb(label: str) -> tuple[str, str] | None:
    """('subscribe', 'to') for a property label that reads as a verb in the third person ('subscribes to'), else None."""
    first, _, rest = label.partition(" ")
    if first.endswith("s") and not first.endswith("ss") and len(first) > 3 and first not in ("status", "address", "business"):
        base = first[:-3] + "y" if first.endswith("ies") else first[:-1]
        return base, rest
    return None


def sentence(f: dict[str, Any], past: bool = False) -> str:
    """One fact as a sentence, with its subject and value in bold."""
    s = f["subject"]["name"] if f.get("subject") else "Something"
    p, v = f["property"]["label"], _value(f)
    stance = f.get("assertion_status") or "asserted"
    if f["property"].get("kind") == "data":
        core = f"**{s}**'s {p} {'was' if past else 'is'} **{v}**"
        neg = f"**{s}**'s {p} {'was' if past else 'is'} not **{v}**"
    else:
        core = f"**{s}** {p} **{v}**"
        vb = _verb(p)
        neg = f"**{s}** {'did' if past else 'does'} not {vb[0]} {vb[1]} **{v}**".replace("  ", " ") if vb else f"It is not the case that **{s}** {p} **{v}**"
    if stance == "negated":
        return neg
    if stance not in ("asserted", None):
        return f"{core} ({stance}, not stated as fact)"
    return core


# ---- what the question names --------------------------------------------------------------------------------
class Lexicon:
    """Names of everything in the graph, for finding them in a question. Rebuilt when entities or the schema change."""

    def __init__(self, svc: Any):
        st = svc.store
        self.o = st.ontology()
        self.ents: dict[str, dict[str, Any]] = {}
        self.names: dict[tuple[str, ...], list[str]] = defaultdict(list)
        self.by_token: dict[str, set[str]] = defaultdict(set)
        for e in st.rows(S.entities, S.entities.c.status == "active"):
            c = self.o.classes.get(e["class_id"])
            self.ents[e["id"]] = {"id": e["id"], "name": e["name"], "class_id": e["class_id"], "class": c.label if c else None}
            for n in [e["name"], *(e["aliases"] or [])]:
                k = _key(n)
                if k and e["id"] not in self.names[k]:
                    self.names[k].append(e["id"])
            for t in _key(e["name"]):
                if len(t) > 2 and t not in STOP:
                    self.by_token[t].add(e["id"])
        self.longest = max((len(k) for k in self.names), default=1)
        self.classes = [(c, [tuple(stem(t) for t in _key(n)) for n in [c.label, *c.aliases] if n]) for c in self.o.active_classes()]
        self.props = [(p, [[stem(t) for t in _key(n) if t not in ("to", "of", "by", "in", "for", "on", "at", "is", "has")] for n in [p.label, *p.aliases] if n])
                      for p in self.o.active_properties()]
        cwords = {f for _, forms in self.classes for f in forms}
        # an alias that is only a class word ("account" for "raised by") names the class, not the property
        self.props = [(p, [f for f in forms if tuple(f) not in cwords]) for p, forms in self.props]
        self.vocab = {s for _, forms in self.classes for f in forms for s in f} | {s for _, forms in self.props for f in forms for s in f}

    @classmethod
    def of(cls, svc: Any) -> "Lexicon":
        st = svc.store
        with S.view():
            import sqlalchemy as sa

            with st.engine.connect() as c:
                stamp = (tuple(c.execute(sa.select(sa.func.count(), sa.func.max(S.entities.c.created_at))).one()), st.ontology().version_str,
                         c.execute(sa.select(sa.func.max(S.oplog.c.seq))).scalar())
            got = getattr(svc, "_ask_lexicon", None)
            if got is None or got[0] != stamp:
                got = (stamp, cls(svc))
                svc._ask_lexicon = got
            return got[1]


def understand(svc: Any, question: str, spans: list[list[int]], ctx_entities: list[str], ctx_properties: list[str]) -> dict[str, Any]:
    """Entities, properties and classes named in the question. `spans` are the stretches already read as times."""
    lex = Lexicon.of(svc)
    words = [{"raw": m.group(), "n": _norm(m.group()), "i": m.start(), "j": m.end(), "used": ""} for m in _WORD.finditer(question)]
    for w in words:
        if any(a <= w["i"] < b for a, b in spans):
            w["used"] = "time"
        w["s"] = stem(w["n"])
        w["cap"] = w["raw"][:1].isupper() and w["i"] > 0
    ents: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    notes: list[str] = []
    for n in range(min(lex.longest, len(words)), 0, -1):
        for k in range(0, len(words) - n + 1):
            win = words[k:k + n]
            if any(w["used"] for w in win):
                continue
            key = tuple(w["n"] for w in win)
            ids = lex.names.get(key)
            if not ids:
                continue
            if n == 1 and (key[0] in STOP or len(key[0]) < 3 or (win[0]["s"] in lex.vocab and not win[0]["raw"][:1].isupper())):
                continue  # one common word that is also schema vocabulary: read it as the schema word
            for w in win:
                w["used"] = "entity"
            if len(ids) == 1:
                ents.append(lex.ents[ids[0]])
            else:
                ambiguous.append({"text": " ".join(w["raw"] for w in win), "options": [lex.ents[i] for i in ids[:6]]})
    # classes and properties from the words that are left
    free = [w for w in words if not w["used"]]
    stems = [w["s"] for w in free]
    classes = []
    for c, forms in lex.classes:
        for f in forms:
            n = len(f)
            hit = next((k for k in range(len(stems) - n + 1) if tuple(stems[k:k + n]) == f), None) if n else None
            if hit is not None:
                classes.append({"id": c.id, "label": c.label})
                for w in free[hit:hit + n]:
                    w["cls"] = c.id
                break
    sset = {w["s"] for w in free if w["n"] not in STOP}
    props: list[tuple[float, Any]] = []
    for p, forms in lex.props:
        best = 0.0
        for f in forms:
            if f:
                got = sum(1 for t in f if t in sset)
                if got:
                    best = max(best, got / len(f) + (0.05 * got))
        if best >= 0.5:
            props.append((best, p))
    # a name given in part ("Juniper") or with a typo ("Junipr Retail")
    if not ents and not ambiguous:
        could: list[tuple[dict[str, Any], set[str], bool]] = []
        for w in free:
            if w["n"] in STOP or len(w["n"]) < 4 or w["s"] in lex.vocab:
                continue
            ids, fuzzy = set(lex.by_token.get(w["n"], ())), False
            if not ids and (w["cap"] or len(w["n"]) > 5):
                close = difflib.get_close_matches(w["n"], list(lex.by_token), n=1, cutoff=0.82)
                ids, fuzzy = (set(lex.by_token[close[0]]), True) if close else (set(), False)
            if ids:
                could.append((w, ids, fuzzy))
        if could:
            ids = set.intersection(*(c[1] for c in could)) or could[0][1]
            used = [c for c in could if c[1] & ids]
            text = " ".join(c[0]["raw"] for c in used)
            for c in used:
                c[0]["used"] = "entity"
            if len(ids) == 1:
                ents.append(lex.ents[next(iter(ids))])
                if any(c[2] for c in used) or _key(text) != _key(ents[0]["name"]):
                    notes.append(f"Read “{text}” as {ents[0]['name']}.")
            elif len(ids) <= 6:
                ambiguous.append({"text": text, "options": [lex.ents[i] for i in sorted(ids, key=lambda i: lex.ents[i]["name"])]})
    carried = False
    follow_up = re.search(r"^\s*(?:and|what about|how about|then|also|same)\b|\b(?:it|its|it's|they|their|them|that|those|this one|the same)\b", question, re.I)
    if not ents and not ambiguous and ctx_entities and follow_up:  # a follow-up: "and in June?", "what about its seats?"
        ents = [lex.ents[i] for i in ctx_entities if i in lex.ents][:2]
        carried = bool(ents)
    seen: set[str] = set()
    ents = [e for e in ents if not (e["id"] in seen or seen.add(e["id"]))]  # type: ignore[func-returns-value]
    o = lex.o
    # a class word that is the other end of a property of a named entity names that property ("which plan is Acme on")
    if not props and ents and classes:
        for p in o.active_properties("object"):
            for e in ents:
                for c in classes:
                    if (o.is_a(e["class_id"], p.domain) and (o.is_a(c["id"], p.range) or o.is_a(p.range, c["id"]))) or \
                            (o.is_a(e["class_id"], p.range) and (o.is_a(c["id"], p.domain) or o.is_a(p.domain, c["id"]))):
                        props.append((0.6, p))
    if not props and carried and ctx_properties and not classes:
        props = [(0.5, o.properties[i]) for i in ctx_properties if i in o.properties]
    props.sort(key=lambda x: -x[0])
    top = props[0][0] if props else 0
    plist, pseen = [], set()
    for sc, p in props:
        if sc >= top - 0.26 and p.id not in pseen:
            pseen.add(p.id)
            plist.append({"id": p.id, "label": p.label, "kind": p.kind, "cardinality": p.cardinality, "range": p.range, "domain": p.domain})
    # a class word that only served to name the property's range is not a filter of its own
    cmp_ = _CMP.search(question)
    flt = None
    if cmp_:
        n = float(cmp_[2].replace(",", "")) * {"k": 1e3, "m": 1e6}.get((cmp_[3] or "").lower(), 1)
        op = {"more than": ">", "over": ">", "above": ">", "greater than": ">", "at least": ">=", "less than": "<", "under": "<", "below": "<",
              "fewer than": "<", "at most": "<=", "exactly": "=="}[cmp_[1].lower()]
        flt = {"op": op, "n": n, "label": f"{cmp_[1].lower()} {cmp_[2]}{cmp_[3] or ''}"}
    return {"entities": ents[:3], "properties": plist[:3], "classes": classes[:3], "ambiguous": ambiguous, "notes": notes, "carried": carried,
            "filter": flt, "count": bool(re.search(r"\bhow many\b|\bnumber of\b|\bcount\b", question, re.I)),
            "listing": bool(re.search(r"^\s*(?:list|show|name)\b|\b(?:are there|do we have|exist)\b", question, re.I)),
            "yesno": bool(re.match(r"\s*(?:does|do|did|is|are|was|were|has|have|had)\b", question, re.I)),
            "keywords": [w["n"] for w in free if w["n"] not in STOP and len(w["n"]) > 2]}


# ---- reading facts at a point -----------------------------------------------------------------------------------
class Reader:
    def __init__(self, svc: Any):
        self.svc, self.ex = svc, Explorer(svc)
        self.reads: list[dict[str, Any]] = []

    def _history(self) -> Any:
        s = self.svc.search
        return s.history if s.enabled else None

    def facts(self, valid_at: str | None, tx_at: str | None, state: str = "live", limit: int = 400, **f: Any) -> list[dict[str, Any]]:
        t0 = time.time()
        with S.view(valid_at, tx_at, history=self._history()):
            r = self.ex.facts(state=state, limit=limit, sort="recent", **f)
        self.reads.append({"step": "facts", "valid_at": valid_at, "tx_at": tx_at, "state": state, **f, "found": r["total"],
                           "ms": round((time.time() - t0) * 1000, 1)})
        return r["items"]

    def by_ids(self, ids: list[str], tx_at: str | None) -> list[dict[str, Any]]:
        out = []
        with S.view(None, tx_at, history=self._history()):
            for i in ids:
                try:
                    out.append(self.ex.fact(i))
                except KeyError:
                    pass
        return out


def _holds_now(f: dict[str, Any], today: str) -> bool:
    return f["state"] in ("committed", "pending") and (not f.get("valid_to") or f["valid_to"][:10] > today)


def _overlaps(f: dict[str, Any], frm: str | None, to: str | None) -> bool:
    return f["state"] in USABLE and bt.overlaps(f.get("valid_from"), f.get("valid_to"), frm, to)


def _cite(f: dict[str, Any], n: int, role: str = "answer") -> dict[str, Any]:
    return {"n": n, "kind": "fact", "role": role, "id": f["id"], "text": re.sub(r"\*\*", "", sentence(f)),
            "subject": f.get("subject") and {k: f["subject"][k] for k in ("id", "name", "class")},
            "property": {k: f["property"].get(k) for k in ("id", "label", "kind")},
            "object": f.get("object") and {k: f["object"][k] for k in ("id", "name", "class")}, "value": _value(f),
            "stance": f.get("assertion_status"), "state": f.get("state"), "review": f.get("review"), "confidence": f.get("confidence"),
            "locked": f.get("locked"), "valid_from": f.get("valid_from"), "valid_to": f.get("valid_to"), "learned_at": f.get("created_at"),
            "evidence": [{k: e.get(k) for k in ("quote", "doc_id", "doc_title", "start", "end", "speaker", "context")} for e in (f.get("evidence") or [])[:3]],
            "evidence_count": f.get("evidence_count") or len(f.get("evidence") or [])}


class Cites:
    """Citation numbers in order of first use."""

    def __init__(self) -> None:
        self.list: list[dict[str, Any]] = []
        self.by_id: dict[str, int] = {}

    def n(self, f: dict[str, Any], role: str = "answer") -> int:
        if f["id"] not in self.by_id:
            self.by_id[f["id"]] = len(self.list) + 1
            self.list.append(_cite(f, len(self.list) + 1, role))
        return self.by_id[f["id"]]

    def passage(self, r: dict[str, Any], words: list[str]) -> int:
        text = r.get("text") or ""
        at = min((p for p in (text.lower().find(w) for w in words) if p >= 0), default=0)
        a = max(0, at - 80)
        snip = ("…" if a else "") + text[a:a + 300].strip() + ("…" if a + 300 < len(text) else "")
        self.list.append({"n": len(self.list) + 1, "kind": "passage", "role": "context", "id": r["id"], "text": r.get("label") or "source",
                          "evidence": [{"quote": snip, "doc_id": r.get("doc_id"), "doc_title": r.get("label"),
                                        "start": (r.get("start") or 0) + a, "end": (r.get("start") or 0) + min(len(text), a + 300)}], "evidence_count": 1})
        return len(self.list)


def _score(f: dict[str, Any], u: dict[str, Any], kw: set[str]) -> float:
    ids = {e["id"] for e in u["entities"]}
    pids = {p["id"] for p in u["properties"]}
    s = 0.0
    ends = {(f.get("subject") or {}).get("id"), (f.get("object") or {}).get("id")}
    s += 3.0 * len(ids & ends)
    s += 2.0 if f["property"]["id"] in pids else 0.0
    text = set(stem(t) for t in _key(f"{(f.get('subject') or {}).get('name', '')} {f['property']['label']} {_value(f)}"))
    s += len(kw & text) / (len(kw) or 1)
    s += 0.3 * (f.get("confidence") or 0) + {"ACCEPTED": 0.3, "REVIEWED": 0.2}.get(f.get("review") or "", 0)
    s -= 0.4 if f.get("state") == "pending" else 0
    s -= 0.2 if (f.get("assertion_status") or "asserted") != "asserted" else 0
    return s


def _scope_words(valid: dict[str, Any] | None, known: dict[str, Any] | None) -> str:
    out = ""
    if valid and str(valid.get("source") or "").startswith("same day") and known and known.get("at"):
        return f", as known on {_moment(known['at'])}"
    if valid and valid.get("at"):
        out += f" on {_nice(valid['at'])}"
    elif valid and (valid.get("from") or valid.get("to")):
        out += f" {'in' if valid.get('to') else ''} {valid['label']}".replace("  ", " ")
    if known and known.get("at"):
        out += f", as known on {_moment(known['at'])}"
    return out


def _question_for(s: str, p: dict[str, Any], when: str = "") -> str:
    vb = _verb(p["label"]) if p.get("kind") != "data" else None
    if when:
        return f"What did {s} {vb[0]} {vb[1]} {when}?".replace("  ", " ") if vb else f"What was {s}'s {p['label']} {when}?"
    return f"What does {s} {vb[0]} {vb[1]}?".replace(" ?", "?").replace("  ", " ") if vb else f"What is {s}'s {p['label']}?"


def suggestions(svc: Any) -> dict[str, Any]:
    """Starter questions written from what is in the graph, so each one has an answer."""
    with S.view():
        rd = Reader(svc)
        facts = [f for f in rd.facts(None, None, "all", 1500) if f["state"] in USABLE and f.get("subject")]
        ax = svc.history().axes()
        first: dict[str, str] = {}  # the day each fact was first on record
        for v in svc.history().learned(None, None, "assertions", 20000):
            first[v["id"]] = min(first.get(v["id"], v["tx_from"]), v["tx_from"])
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for f in facts:
        groups[(f["subject"]["id"], f["property"]["id"])].append(f)
    moving = sorted((g for g in groups.values() if len({_value(f) for f in g}) > 1 and g[0]["property"].get("cardinality") == "one"
                     and all(f.get("valid_from") for f in g)), key=lambda g: (-len(g), g[0]["subject"]["name"]))
    out: list[dict[str, str]] = []
    if moving:
        g = sorted(moving[0], key=lambda f: f["valid_from"])
        s, p = g[0]["subject"]["name"], g[0]["property"]
        mid = dt.date.fromisoformat(g[0]["valid_from"][:10]) + dt.timedelta(days=3)
        out.append({"group": "Right now", "q": _question_for(s, p)})
        out.append({"group": "A day in the world", "q": _question_for(s, p, f"on {mid.day} {calendar.month_name[mid.month]} {mid.year}")})
        out.append({"group": "How it changed", "q": f"How did {s}'s {p['label']} change over time?" if p.get("kind") == "data" else
                    f"What is the history of what {s} {p['label']}?"})
        # a day on which our belief about this pair differed from today's: the day before its latest fact was learned
        learned = sorted({first[f["id"]][:10] for f in g if f["id"] in first})
        if len(learned) > 1:
            day = dt.date.fromisoformat(learned[-1]) - dt.timedelta(days=1)
            out.append({"group": "What we believed then", "q": f"What did we believe on {day.day} {calendar.month_name[day.month]} {day.year} about "
                        + (f"{s}'s {p['label']}?" if p.get("kind") == "data" else f"what {s} {p['label']}?")})
        every = sorted({first[f["id"]][:10] for f in facts if f["id"] in first})
        if len(every) > 2:
            since = dt.date.fromisoformat(every[-1]) - dt.timedelta(days=21)
            out.append({"group": "What we learned", "q": f"What did we learn since {since.day} {calendar.month_name[since.month]} {since.year}?"})
    inverse: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for f in facts:
        if f.get("object") and f["state"] != "superseded" and (f.get("assertion_status") or "asserted") == "asserted":
            inverse[(f["object"]["id"], f["property"]["id"])].append(f)
    many = sorted((g for g in inverse.values() if len(g) > 1), key=lambda g: (-len(g), g[0]["object"]["name"]))
    if many:
        f = many[0][0]
        out.append({"group": "Who and which", "q": f"Who {f['property']['label']} {f['object']['name']}?"})
    if not out and facts:
        out.append({"group": "Right now", "q": f"What do we know about {facts[0]['subject']['name']}?"})
    elif facts:
        out.append({"group": "Everything about one thing", "q": f"What do we know about {(many[1][0] if len(many) > 1 else facts[0])['subject']['name']}?"})
    return {"questions": out, "axes": {"tx": ax.get("tx"), "valid": ax.get("valid")}}


# ---- the answer ---------------------------------------------------------------------------------------------------
def ask(svc: Any, question: str, valid_at: str | None = None, tx_at: str | None = None, world: str | None = None, known_at: str | None = None,
        ctx_entities: list[str] | None = None, ctx_properties: list[str] | None = None, mode: str = "rules",
        today: dt.date | None = None) -> dict[str, Any]:
    """Answer one question.

    Three things can say which point in time to read, strongest first: `world` / `known_at`, set by the person by hand
    (a day, an instant, or "now"); a time named in the question; `valid_at` / `tx_at`, the point the caller is looking
    at anyway (the time bar)."""
    t0 = time.time()
    question = (question or "").strip()
    if not question:
        raise ValueError("ask a question")
    if len(question) > 600:
        raise ValueError("the question is too long (600 characters at most)")
    today = today or dt.datetime.now(dt.timezone.utc).date()
    tday = today.isoformat()
    tm = asktime.read(question, today)
    valid, known = tm["valid"], tm["known"]
    if world:
        w = None if world == "now" else bt.norm_time(world)[:10]  # type: ignore[index]
        valid = {"at": w, "label": _nice(w) if w else "now", "source": "you", "now": not w}
    elif valid is None and valid_at:
        valid = {"at": bt.norm_time(valid_at)[:10], "label": _nice(bt.norm_time(valid_at)), "source": "time bar"}  # type: ignore[index]
    if known_at:
        k = None if known_at == "now" else bt.norm_time(known_at if len(known_at) > 10 else known_at + "T23:59:59.999999+00:00")
        known = {"at": k, "label": f"on {_moment(k)}" if k else "now", "source": "you", "now": not k}
        if tm["intent"] == "changes":
            tm["intent"] = "lookup"
    elif known is None and tx_at:
        known = {"at": bt.norm_time(tx_at), "label": f"on {_moment(bt.norm_time(tx_at))}", "source": "time bar"}
    if known and known.get("at") and known["at"][:10] >= (today + dt.timedelta(1)).isoformat():
        known = {**known, "at": None}
    if known and known.get("at") and valid is None and tm["intent"] != "changes":
        # only a day of knowledge was named: the world on that same day, as it was known that day
        valid = {"at": known["at"][:10], "label": _nice(known["at"]), "source": "same day as the knowledge"}
    tx = known.get("at") if known else None
    v_at = valid.get("at") if valid else None
    v_from, v_to = (valid.get("from"), valid.get("to")) if valid else (None, None)
    period = bool(v_from or v_to)
    intent = tm["intent"]
    with S.view():  # names are read from current belief, so a renamed or merged entity is still found
        u = understand(svc, question, tm["spans"], ctx_entities or [], ctx_properties or [])
        ax = svc.history().axes()
    rd = Reader(svc)
    cites = Cites()
    notes: list[str] = list(u["notes"])
    lines: list[str] = []
    status = "answered"
    compare = timeline_ = None
    more = None
    first = (ax.get("tx") or {}).get("min")
    interp = {"intent": intent, "entities": u["entities"], "properties": [{k: p[k] for k in ("id", "label", "kind")} for p in u["properties"]],
              "classes": u["classes"], "filter": u["filter"], "carried": u["carried"],
              "valid": {"at": v_at, "from": v_from, "to": v_to, "label": (valid or {}).get("label") or "now", "source": (valid or {}).get("source") or "default"},
              "known": {"at": tx, "from": (known or {}).get("from"), "label": (known or {}).get("label") or "now", "source": (known or {}).get("source") or "default"}}
    scope = _scope_words(valid, known)
    past = bool((v_at and v_at < tday) or (v_to and v_to <= tday))
    kw = {stem(k) for k in u["keywords"]}

    lead_fact: list[dict[str, Any]] = []  # the first fact of the answer, for follow-up questions

    def finish() -> dict[str, Any]:
        if not lead_fact and cites.list and cites.list[0]["kind"] == "fact":
            lead_fact.append(cites.list[0])
        log = svc.history()
        for c in cites.list:  # when the knowledge base first held each fact: the start of its first version, not the row's timestamp
            if c["kind"] == "fact":
                vs = log.versions_of("assertions", c["id"])
                c["learned_at"] = min((v["tx_from"] for v in vs), default=c.get("learned_at"))
        quotes = sum(len(c["evidence"]) for c in cites.list)
        docs = {e["doc_id"] for c in cites.list for e in c["evidence"] if e.get("doc_id")}
        out = {"question": question, "answer": "\n".join(lines).strip(), "writer": "rules", "status": status, "interpretation": interp,
               "citations": cites.list, "compare": compare, "timeline": timeline_, "ambiguous": u["ambiguous"], "notes": notes, "more": more,
               "followups": _followups(u, interp, status, first, tday, lead_fact[0] if lead_fact else None),
               "context": {"entity_ids": [e["id"] for e in u["entities"]], "property_ids": [p["id"] for p in u["properties"]]},
               "stats": {"facts": sum(1 for c in cites.list if c["kind"] == "fact"), "quotes": quotes, "sources": len(docs),
                         "reviewed": sum(1 for c in cites.list if c.get("review") in ("ACCEPTED", "REVIEWED")),
                         "engine": "elasticsearch" if svc.search.enabled else "in-process", "reads": rd.reads,
                         "took_ms": round((time.time() - t0) * 1000, 1)}, "cost_usd": 0.0}
        if mode == "claude" and cites.list and status in ("answered", "partial"):
            _rewrite(svc, out)
            out["stats"]["took_ms"] = round((time.time() - t0) * 1000, 1)
        return out

    if tx and first and tx < first:
        status = "none"
        lines.append(f"Nothing was on record yet on {_moment(tx)}. The first thing this knowledge base learned dates from **{_moment(first)}**.")
        return finish()
    if u["ambiguous"] and not u["entities"]:
        status = "ambiguous"
        a = u["ambiguous"][0]
        lines.append(f"“{a['text']}” could be {len(a['options'])} things on record. Which one do you mean?")
        return finish()

    # -- what changed in our knowledge ---------------------------------------------------------------------------
    if intent == "changes":
        return _changes(svc, rd, u, known, cites, lines, notes, finish, interp)

    ents, props = u["entities"], u["properties"]
    pids = {p["id"] for p in props}
    o = Lexicon.of(svc).o

    # -- a list of entities of a class, nothing else asked ---------------------------------------------------------
    if not ents and u["classes"] and not u["filter"] and (not props or u["listing"]) and not u["count"]:
        with S.view(v_at, tx, history=rd._history()):
            r = rd.ex.entities(class_id=u["classes"][0]["id"], limit=40)
        names = [e["name"] for e in r["items"] if e.get("status", "active") == "active"]
        label = u["classes"][0]["label"]
        if not names:
            status = "none"
            lines.append(f"There is no {label} on record{scope}.")
        else:
            lines.append(f"There {'is' if r['total'] == 1 else 'are'} **{r['total']}** {label}{'' if r['total'] == 1 else 's'} on record{scope}: " + ", ".join(names[:40]) + (" and more" if r["total"] > len(names) else "") + ".")
            notes.append("A list of entities is read straight from the graph; open one to see its facts and their sources.")
            interp["entity_list"] = [{"id": e["id"], "name": e["name"]} for e in r["items"][:40]]
        return finish()

    # -- candidate facts ------------------------------------------------------------------------------------------
    raw: list[dict[str, Any]] = []   # everything known (at tx) about what was named, any valid time
    cand: list[dict[str, Any]] = []  # what holds in the scope asked for

    def in_scope(fs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if intent == "history":
            return [f for f in fs if _overlaps(f, v_from, v_to)] if period else [f for f in fs if f["state"] in USABLE]
        if period:
            return [f for f in fs if _overlaps(f, v_from, v_to)]
        return [f for f in fs if _holds_now(f, tday)]

    point = bool(v_at) and intent != "history"
    if ents:
        for e in ents:
            raw += rd.facts(None, tx, "all", 400, entity_id=e["id"])
            if point:
                cand += rd.facts(v_at, tx, "live", 400, entity_id=e["id"])
        if not point:
            cand = in_scope(raw)
        if len(ents) > 1:  # facts that link two of the named things answer better than facts about either
            ids = {e["id"] for e in ents}
            both = [f for f in cand if {(f.get("subject") or {}).get("id"), (f.get("object") or {}).get("id")} >= ids and len(ids) == 2]
            cand = both or cand
    elif props or u["classes"]:
        keys = [{"property_id": p["id"]} for p in props[:2]] or [{"class_id": c["id"]} for c in u["classes"][:1]]
        for k in keys:
            if point:
                cand += rd.facts(v_at, tx, "live", 600, **k)
            else:
                got = rd.facts(None, tx, "all", 600, **k)
                raw += got
                cand += in_scope(got)
    else:
        # nothing named that the graph knows: hybrid search (keywords and vectors, fused by rank)
        if not tx and not v_at and not period:
            from .search.api import run_search
            from .search.core import When

            res = run_search(svc, question, ["facts"], "hybrid", 8, {}, When(), None, True)
            rd.reads.append({"step": "hybrid search", "kind": "facts", "found": len(res["results"]), "retrievers": (res.get("trace") or {}).get("retrievers")})
            cand = [f for f in rd.by_ids([r["id"] for r in res["results"]], None) if f["state"] in USABLE]
            cand = [f for f in cand if kw & {stem(t) for t in _key(f"{(f.get('subject') or {}).get('name', '')} {f['property']['label']} {_value(f)}")}]
        else:
            pool = rd.facts(v_at, tx, "live", 1500) if point else in_scope(rd.facts(None, tx, "all", 1500))
            cand = [f for f in pool if kw & {stem(t) for t in _key(f"{(f.get('subject') or {}).get('name', '')} {f['property']['label']} {_value(f)}")}]
    seen: set[str] = set()
    cand = [f for f in cand if not (f["id"] in seen or seen.add(f["id"]))]  # type: ignore[func-returns-value]
    seen = set()
    raw = [f for f in raw if f["state"] in USABLE and not (f["id"] in seen or seen.add(f["id"]))]  # type: ignore[func-returns-value]

    relaxed = False
    if pids:
        hit = [f for f in cand if f["property"]["id"] in pids]
        if hit or not ents:
            cand = hit
        else:
            relaxed = True
    if u["classes"] and ents and cand:
        eids = {e["id"] for e in ents}
        cl = {c["id"] for c in u["classes"]}

        def other_is(f: dict[str, Any]) -> bool:
            for end in (f.get("subject"), f.get("object")):
                if end and end["id"] not in eids and any(o.is_a(end.get("class_id"), c) for c in cl):
                    return True
            return False
        cand = [f for f in cand if other_is(f)] or cand
    if u["filter"] and cand:
        op, n = u["filter"]["op"], u["filter"]["n"]
        test = {">": lambda x: x > n, ">=": lambda x: x >= n, "<": lambda x: x < n, "<=": lambda x: x <= n, "==": lambda x: x == n}[op]
        cand = [f for f in cand if (x := _num(_value(f))) is not None and test(x)]
    cand.sort(key=lambda f: (-_score(f, u, kw), f.get("valid_from") or "", f["id"]))
    asserted = [f for f in cand if (f.get("assertion_status") or "asserted") == "asserted"]

    subj = ents[0]["name"] if ents else None
    ptxt = " or ".join(f"“{p['label']}”" for p in props[:2])

    def today_compare(then: list[dict[str, Any]]) -> dict[str, Any] | None:
        """The same question asked of today, when the answer is about another time."""
        if not ((v_at and v_at != tday) or tx) or not (ents or props):
            return None
        now_: list[dict[str, Any]] = []
        if ents:
            for e in ents:
                now_ += [f for f in rd.facts(None, None, "live", 400, entity_id=e["id"]) if _holds_now(f, tday)]
            if len(ents) > 1:
                ids = {e["id"] for e in ents}
                now_ = [f for f in now_ if {(f.get("subject") or {}).get("id"), (f.get("object") or {}).get("id")} >= ids] or now_
        else:
            now_ = [f for f in rd.facts(None, None, "live", 600, property_id=props[0]["id"]) if _holds_now(f, tday)]
        if pids:
            now_ = [f for f in now_ if f["property"]["id"] in pids]
        sig = lambda fs: {((f.get("subject") or {}).get("id"), f["property"]["id"], _value(f), f.get("assertion_status")) for f in fs}  # noqa: E731
        now_.sort(key=lambda f: (-_score(f, u, kw), f["id"]))
        if sig(now_) == sig(then):
            return {"same": True, "text": "Nothing about this is different today."} if then else None
        if not now_:
            return {"same": False, "text": "Today nothing on record holds for this."}
        diff = [f for f in now_ if next(iter(sig([f]))) not in sig(then)] or now_
        return {"same": False, "text": " ".join(f"{sentence(f)} [{cites.n(f, 'today')}]{(', ' + _period(f)) if _period(f) else ''}." for f in diff[:4])
                + (f" And {len(diff) - 4} more." if len(diff) > 4 else "")}

    # -- nothing in scope --------------------------------------------------------------------------------------------
    if not cand or (relaxed and intent != "history"):
        near = [f for f in raw if f["property"]["id"] in pids] if pids else list(raw)
        pivot = dt.date.fromisoformat((v_at or v_from or tday)[:10])

        def away(f: dict[str, Any]) -> int:
            a_, b_ = f.get("valid_from"), f.get("valid_to")
            lo, hi = dt.date.fromisoformat(a_[:10]) if a_ else dt.date.min, dt.date.fromisoformat(b_[:10]) if b_ else dt.date.max
            return 0 if lo <= pivot < hi else min(abs((pivot - lo).days) if a_ else 10 ** 6, abs((pivot - hi).days) if b_ else 10 ** 6)
        if ents and near:
            status = "partial"
            what = f"what {ptxt} was for **{subj}**" if pids else f"anything about **{subj}**"
            lines.append(f"Nothing on record says {what}{scope or ' today'}. The nearest in time that is on record:")
            for f in sorted(sorted(near, key=lambda f: (away(f), f["id"]))[:3], key=lambda f: f.get("valid_from") or ""):
                lines.append(f"- {sentence(f, True)} [{cites.n(f, 'context')}]{(', ' + _period(f)) if _period(f) else ''}.")
        elif ents and (cand or raw):
            status = "partial"
            rest = cand or sorted(raw, key=lambda f: (away(f), f["id"]))
            lines.append(f"Nothing on record{', as known on ' + _moment(tx) + ',' if tx else ''} links **{subj}** to {ptxt} at any time. What {'was' if tx else 'is'} on record about {subj}:")
            for f in rest[:5]:
                lines.append(f"- {sentence(f, past)} [{cites.n(f, 'context')}]{(', ' + _period(f)) if _period(f) else ''}.")
        else:
            status = "none"
            _passages(svc, rd, question, u, cites, lines, notes, tx, subj, ptxt, scope)
        if status == "partial" and pids:
            compare = today_compare([])
        return finish()

    # -- how many ----------------------------------------------------------------------------------------------------
    one_data = len(props) == 1 and props[0]["kind"] == "data"
    if u["count"] and not one_data:
        eids = {e["id"] for e in ents}
        others = {}
        for f in asserted:
            for end in (f.get("subject"), f.get("object")):
                if end and end["id"] not in eids:
                    others.setdefault(end["id"], (end, f))
                    break
        what = u["classes"][0]["label"] if u["classes"] else "thing"
        lines.append(f"**{len(others)}** {what}{'' if len(others) == 1 else 's'} match{'es' if len(others) == 1 else ''}{scope}:")
        for end, f in list(others.values())[:MAX_CITED]:
            lines.append(f"- {sentence(f, past)} [{cites.n(f)}]{(', ' + _period(f)) if _period(f) else ''}.")
        if len(others) > MAX_CITED:
            more = {"count": len(others) - MAX_CITED, "entity_id": ents[0]["id"] if ents else None, "property_id": props[0]["id"] if props else None}
        return finish()

    # -- history: every value along the days of the world ---------------------------------------------------------------
    if intent == "history":
        hist = sorted(cand, key=lambda f: (f["property"]["label"], (f.get("subject") or {}).get("name") or "", f.get("valid_from") or "", f["id"]))
        if not pids and ents:
            lines.append(f"Everything on record about **{subj}** over time{_scope_words(None, known)}:")
        else:
            lines.append(f"{'The history' if ents else 'Every value'} on record{(' for **' + subj + '**') if subj else ''}{_scope_words(valid if period else None, known)}:")
        for f in hist[:12]:
            lines.append(f"- {sentence(f, bool(f.get('valid_to') and f['valid_to'][:10] <= tday))} [{cites.n(f)}]{(', ' + _period(f)) if _period(f) else ', no dates known'}.")
        if len(hist) > 12:
            more = {"count": len(hist) - 12, "entity_id": ents[0]["id"] if ents else None, "property_id": props[0]["id"] if props else None}
        timeline_ = _timeline(svc, hist, v_at, tx, tday)
        return finish()

    # -- lookup: what holds at the point ---------------------------------------------------------------------------------
    shown = cand[:MAX_CITED]
    if not pids and ents and len(ents) == 1 and not u["classes"]:
        lines.append(f"This is what is on record about **{subj}**{scope or ' today'}:")
        for f in sorted(shown, key=lambda f: (f["property"]["label"], f.get("valid_from") or "")):
            lines.append(f"- {sentence(f, past)} [{cites.n(f)}]{(', ' + _period(f)) if _period(f) else ''}.")
    elif len(shown) == 1:
        f = shown[0]
        lead = scope.lstrip(", ")
        lead = f"{lead[0].upper()}{lead[1:]}, " if lead else ""
        s = sentence(f, past)
        yn = ("No. " if f.get("assertion_status") == "negated" else "Yes. ") if u["yesno"] and f.get("assertion_status") in ("asserted", "negated", None) else ""
        lines.append(f"{yn}{lead}{s if lead or s.startswith('**') else s[0].upper() + s[1:]} [{cites.n(f)}].")
        if _period(f):
            lines.append(f"That {'held' if f.get('valid_to') and f['valid_to'][:10] <= tday else 'holds'} {_period(f)}.")
    else:
        lines.append(f"**{len(cand)}** facts on record match{scope}:")
        for f in shown:
            lines.append(f"- {sentence(f, past)} [{cites.n(f)}]{(', ' + _period(f)) if _period(f) else ''}.")
    if len(cand) > len(shown):
        more = {"count": len(cand) - len(shown), "entity_id": ents[0]["id"] if ents else None, "property_id": props[0]["id"] if props else None}
    # a property that takes one value at a time, with two values at once: say so
    by: dict[tuple[str, str], set[str]] = defaultdict(set)
    for f in asserted:
        if f["property"].get("cardinality") == "one" and f.get("subject") and not period:
            by[(f["subject"]["id"], f["property"]["label"])].add(_value(f))
    for (_, pl), vals in by.items():
        if len(vals) > 1:
            notes.append(f"The sources disagree: “{pl}” takes one value at a time, and {len(vals)} are on record for the same moment. Worth a review.")
    ends_shown = {end["id"] for f in cand for end in (f.get("subject"), f.get("object")) if end}
    for e in ents:  # a question that joins two conditions is only half answered: say which half
        if e["id"] not in ends_shown:
            notes.append(f"{e['name']} was recognised in the question but is not part of these facts. Questions that combine two conditions are not supported yet.")
    if any(f["state"] == "pending" for f in shown):
        notes.append("At least one of these facts is held for review because the agents were not sure of it.")
    if all(c.get("review") == "UNREVIEWED" for c in cites.list):
        notes.append("No person has reviewed these facts yet.")
    compare = today_compare(cand)
    timeline_ = _timeline(svc, shown, v_at, tx, tday) if ents and (pids or len(shown) <= 3) else None
    return finish()


def _passages(svc: Any, rd: Reader, question: str, u: dict[str, Any], cites: Cites, lines: list[str], notes: list[str], tx: str | None,
              subj: str | None, ptxt: str, scope: str) -> None:
    """No fact answers: say so, and show the source passages that mention the words, which is not the same as an answer."""
    lines.append("No fact on record answers this" + (f"{scope}." if scope else "."))
    if tx:
        notes.append("Source passages are only searched as they are today, so none are shown for a question about past knowledge.")
        return
    from .search.api import run_search
    from .search.core import When

    res = run_search(svc, question, ["chunks"], "hybrid", 3, {}, When(), None, True)
    rd.reads.append({"step": "hybrid search", "kind": "passages", "found": len(res["results"]), "retrievers": (res.get("trace") or {}).get("retrievers")})
    hits = [r for r in res["results"] if any(k in (r.get("text") or "").lower() for k in u["keywords"])]
    if hits:
        lines.append("These source passages mention the words of the question. They are text nobody has turned into facts, not an answer:")
        for r in hits:
            lines.append(f"- {r.get('label') or 'A source'} [{cites.passage(r, u['keywords'])}]")
    else:
        notes.append("Try naming an entity as it appears in the graph, or a property from the schema.")


def _changes(svc: Any, rd: Reader, u: dict[str, Any], known: dict[str, Any] | None, cites: Cites, lines: list[str], notes: list[str],
             finish: Any, interp: dict[str, Any]) -> dict[str, Any]:
    """What our knowledge gained, changed or dropped in a window of transaction time."""
    from .temporal_api import Labels

    frm, to = (known or {}).get("from"), (known or {}).get("at")
    T = svc.history()
    vs = T.learned(bt.norm_time(frm) if frm else None, bt.norm_time(to) if to else None, "assertions", 3000)
    ids = {e["id"] for e in u["entities"]}
    pids = {p["id"] for p in u["properties"]}
    if ids:
        vs = [v for v in vs if {v["data"].get("subject_id"), v["data"].get("object_id")} & ids]
    if pids:
        vs = [v for v in vs if v["data"].get("property_id") in pids]
    if not frm:
        vs = sorted(vs, key=lambda v: v["tx_from"])[-40:]
        notes.append("No start was named, so this covers the most recent changes on record.")
    rd.reads.append({"step": "versions learned", "tx_from": frm, "tx_to": to, "found": len(vs)})
    new = [v for v in vs if not v.get("prev_vid")]
    changed = [v for v in vs if v.get("prev_vid")]
    label = (known or {}).get("label") or "recently"
    if not vs:
        lines.append(f"Nothing on record changed {label}.")
        return {**finish(), "status": "none"}
    lab = Labels(svc.store)
    lines.append(f"{label[0].upper() + label[1:]}, **{len({v['id'] for v in new})}** new fact{'s were' if len(new) != 1 else ' was'} learned and "
                 f"**{len({v['id'] for v in changed})}** existing one{'s were' if len({v['id'] for v in changed}) != 1 else ' was'} changed.")
    latest: dict[str, dict[str, Any]] = {}
    for v in sorted(vs, key=lambda v: v["tx_from"]):
        latest[v["id"]] = v
    picks = sorted(latest.values(), key=lambda v: (not v.get("prev_vid"), v["tx_from"]), reverse=True)[:MAX_CITED]
    facts = {f["id"]: f for f in rd.by_ids([v["id"] for v in picks], None)}
    for v in picks:
        f = facts.get(v["id"])
        d = lab.fact(v["data"])
        what = "Learned" if not v.get("prev_vid") else {"superseded": "Ended", "retracted": "Withdrawn", "rejected": "Rejected", "merged": "Merged"}.get(d["state"], "Changed")
        if f:
            lines.append(f"- {what} on {_nice(v['tx_from'])}: {sentence(f)} [{cites.n(f)}]{(', ' + _period(v)) if _period(v) else ''}.")
        else:
            lines.append(f"- {what} on {_nice(v['tx_from'])}: {d['subject']} {d['property']} {d['value']} (no longer on record).")
    if len(latest) > len(picks):
        k = len(latest) - len(picks)
        notes.append(f"{k} more fact{'s' if k != 1 else ''} changed in this window. The Time screen compares two points in full.")
    interp["intent"] = "changes"
    return finish()


def _timeline(svc: Any, facts: list[dict[str, Any]], v_at: str | None, tx: str | None, today: str) -> dict[str, Any] | None:
    """Bars along valid time for the (subject, property) pairs of the answer: what the answer sits inside."""
    from .temporal_api import timeline

    pairs = []
    for f in facts:
        k = ((f.get("subject") or {}).get("id"), f["property"]["id"])
        if k[0] and k not in pairs:
            pairs.append(k)
    if not pairs or len({s for s, _ in pairs}) > 1 or len(pairs) > 3:
        return None
    lanes = []
    cited = {f["id"] for f in facts}
    for sid in dict.fromkeys(s for s, _ in pairs):
        try:
            with S.view():
                tl = timeline(svc.store, sid, tx, T=svc.history())
        except KeyError:
            continue
        for lane in tl["lanes"]:
            if lane["inverse"] or (sid, lane["property_id"]) not in pairs:
                continue
            bars = [{"id": b["id"], "value": str(b["value"] if b["value"] is not None else ""), "valid_from": b["valid_from"], "valid_to": b["valid_to"],
                     "stance": b["assertion_status"], "state": b["state"], "cited": b["id"] in cited}
                    for b in lane["bars"] if b["state"] in USABLE and (b["valid_from"] or b["valid_to"])]
            if bars:
                lanes.append({"subject": tl["entity"]["name"], "property": lane["property"], "bars": bars})
    if not lanes or sum(len(x["bars"]) for x in lanes) < 2:
        return None
    return {"lanes": lanes[:4], "at": v_at, "today": today, "known_at": tx}


def _followups(u: dict[str, Any], interp: dict[str, Any], status: str, first_tx: str | None, today: str, lead: dict[str, Any] | None) -> list[str]:
    """Next questions that have an answer, written out in full so each one stands on its own."""
    out: list[str] = []
    ents = u["entities"]
    if u["ambiguous"] and not ents:
        return []
    s = (lead["subject"]["name"] if lead and lead.get("subject") else None) or (ents[0]["name"] if ents else None)
    p = lead["property"] if lead and u["properties"] else None
    if s and p and status != "none":
        verb = p.get("kind") != "data"
        if interp["valid"]["at"] or interp["known"]["at"]:
            out.append(_question_for(s, p).replace("?", " today?"))
        if interp["intent"] != "history":
            out.append(f"What is the history of what {s} {p['label']}?" if verb else f"How did {s}'s {p['label']} change over time?")
        if first_tx and first_tx[:10] < today and not interp["known"]["at"] and interp["intent"] != "changes":
            d = dt.date.fromisoformat(first_tx[:10]) + (min(dt.date.fromisoformat(today), dt.date.fromisoformat(first_tx[:10]) + dt.timedelta(days=240))
                                                        - dt.date.fromisoformat(first_tx[:10])) / 2
            out.append(f"What did we believe on {d.day} {calendar.month_name[d.month]} {d.year} about " + (f"what {s} {p['label']}?" if verb else f"{s}'s {p['label']}?"))
    if s:
        if u["properties"] or interp["intent"] != "lookup":
            out.append(f"What do we know about {s}?")
        if first_tx and first_tx[:10] < today and interp["intent"] != "changes":
            out.append(f"What changed about {s} since {calendar.month_name[int(first_tx[5:7])]} {first_tx[:4]}?")
    return out[:4]


# ---- optional: a model writes the sentences ------------------------------------------------------------------------------
ANSWER_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["answer", "enough"],
                 "properties": {"answer": {"type": "string"}, "enough": {"type": "boolean"}}}
ANSWER_SYSTEM = """You write the answer to a question about a knowledge graph, using only the numbered facts you are given.

Rules:
- Every statement of fact carries the number of the fact it comes from in square brackets, like [2]. Use only the numbers given.
- Do not add anything the facts do not say. No outside knowledge, no guesses. If the facts do not answer the question, say what is
  missing and set "enough" to false.
- The scope line says which day in the world and which moment of knowledge the facts were read at. Answer for that scope and say it
  in the answer when it is not the present. Facts marked "today" describe the present, for comparison.
- A fact marked "denied" says the statement does not hold. A fact marked "held for review" is uncertain: say so.
- Write one to three short sentences in plain words, or a short list with "- " when several facts are parallel. Put the answer first.
  Use **bold** for the one or two key values. Write dates as given (19 Feb 2026). No headings, no preamble, no closing remark.
- Write for a reader who sees only your answer. Do not talk about "the facts", "the scope", "retrieval", this prompt or the
  numbering: say what is the case, and let the bracketed number be the only reference."""


def writer(svc: Any) -> Any:
    """The model backend that writes answers, or None. The service's own backend when it is Claude; else a separate one
    when ONTOSVC_ASK_BACKEND=claude, so the demo can extract with rules and still have Claude write answers."""
    b = svc.backend
    if not hasattr(b, "_call"):
        if os.environ.get("ONTOSVC_ASK_BACKEND", "") != "claude":
            return None
        b = getattr(svc, "_ask_backend", None)
        if b is None:
            from .config import make_backend

            try:
                b = svc._ask_backend = make_backend("claude")
            except Exception:  # no SDK or no credentials: the rules writer stays
                return None
    from .backends import claude as C

    C.SCHEMAS.setdefault("answer", ANSWER_SCHEMA)
    C.MAX_TOKENS.setdefault("answer", 2500)
    b.cfg.models.setdefault("answer", os.environ.get("ONTOSVC_MODEL_ANSWER", "claude-haiku-5-5"))
    b.cfg.effort.setdefault("answer", os.environ.get("ONTOSVC_EFFORT_ANSWER", "low"))
    return b


def writer_status(svc: Any) -> dict[str, Any]:
    b = writer(svc)
    if b is None:
        return {"available": False, "why": "No model is configured. Answers are written by rules from the facts, at no cost."}
    return {"available": True, "model": b.cfg.models["answer"], "spent_usd": round(b.ledger.spent, 4), "budget_usd": b.cfg.budget_usd}


def _rewrite(svc: Any, out: dict[str, Any]) -> None:
    """Replace the rules answer with a model's wording of the same facts, if it keeps to them."""
    b = writer(svc)
    if b is None:
        out["writer_note"] = "No model is configured, so this answer was written by rules."
        return
    if out["status"] != "answered":
        # Live check: on "nothing in scope" answers the model talked about the facts instead of answering. Rules keep those.
        out["writer_note"] = "Nothing on record fits the question as asked, so this answer was written by rules."
        return
    it = out["interpretation"]
    rows = []
    for c in out["citations"]:
        if c["kind"] != "fact":
            rows.append(f"[{c['n']}] source passage, not a fact: “{c['evidence'][0]['quote']}”")
            continue
        tags = [t for t in ("today" if c["role"] == "today" else "", "nearest on record, outside the scope asked" if c["role"] == "context" else "",
                            "denied" if c["stance"] == "negated" else "", "held for review" if c["state"] == "pending" else "",
                            f"reviewed by a person: {c['review'].lower()}" if c["review"] in ("ACCEPTED", "REVIEWED") else "") if t]
        span = f"held from {_nice(c['valid_from']) or 'an unknown start'} {'until ' + _nice(c['valid_to']) if c['valid_to'] else 'and still holds'}"
        quotes = " / ".join(f"“{e['quote']}” ({e['doc_title']})" for e in c["evidence"][:2])
        rows.append(f"[{c['n']}] {c['subject']['name'] if c['subject'] else '?'} | {c['property']['label']} | {c['value']} | {span}"
                    f"{' | ' + ', '.join(tags) if tags else ''}\n    quotes: {quotes or 'none'}")
    scope = f"world: {it['valid']['label']}; knowledge: {it['known']['label']}"
    user = f"Question: {out['question']}\nScope: {scope}\nStatus of retrieval: {out['status']}\n\nFacts:\n" + "\n".join(rows)
    before = b.ledger.spent
    try:
        data = b._call("answer", ANSWER_SYSTEM, user)
    except Exception as e:  # budget reached, no credentials, network: the rules answer stands
        out["writer_note"] = f"The model could not be used ({str(e)[:140]}), so this answer was written by rules."
        return
    out["cost_usd"] = round(b.ledger.spent - before, 6)
    text = ((data or {}).get("answer") or "").strip()
    used = {int(n) for n in re.findall(r"\[(\d+)\]", text)}
    have = {c["n"] for c in out["citations"]}
    if not text or not used or not used <= have:
        out["writer_note"] = "The model's answer did not keep to the numbered facts, so the rules answer is shown instead."
        return
    out["answer"], out["writer"], out["model"] = text, "claude", b.cfg.models["answer"]
    if data and data.get("enough") is False and out["status"] == "answered":
        out["status"] = "partial"


# ---- routes and tools --------------------------------------------------------------------------------------------------
def install(app: FastAPI, svc: Any, dep: list[Any]) -> None:
    r = APIRouter(prefix="/ask", dependencies=dep, tags=["ask"])

    @r.get("")
    def ask_(q: str, valid_at: str | None = None, tx_at: str | None = None, world: str | None = None, known: str | None = None,
             entities: str = "", properties: str = "", mode: str = "rules") -> dict[str, Any]:
        """Answer a question from the graph. Every sentence cites the facts it rests on, and every fact its source quotes.
        A time in the question is read on the right axis: "in March" is a time in the world, "what did we believe in March"
        a time of our knowledge. `valid_at` / `tx_at` set the point to read at when the question names none; `world` / `known`
        (a day, an instant or `now`) set it whatever the question says. `entities` / `properties` are the ids the previous
        answer was about, for a follow-up that names none. `mode=rules` costs nothing; `mode=claude` has a model word the
        answer from the same facts."""
        if mode not in ("rules", "claude"):
            raise HTTPException(400, "mode is rules or claude")
        try:
            return ask(svc, q, valid_at, tx_at, world, known, [x for x in entities.split(",") if x], [x for x in properties.split(",") if x], mode)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @r.get("/suggest")
    def suggest() -> dict[str, Any]:
        """Starter questions written from what is in the graph."""
        return {**suggestions(svc), "writer": writer_status(svc)}

    app.include_router(r)


def register_tools(server: Any, svc: Any) -> None:
    @server.tool()
    def ask_graph(question: str, valid_at: str | None = None, tx_at: str | None = None) -> dict[str, Any]:
        """Answer a question from the graph with numbered citations: each cited fact comes with its valid interval, review
        status and source quotes. Times in the question are understood ("in March", "what did we believe on 1 June").
        valid_at / tx_at set the point when the question names none. No model is called."""
        try:
            a = ask(svc, question, valid_at, tx_at)
        except ValueError as e:
            return {"error": str(e)}
        return {"answer": a["answer"], "status": a["status"], "scope": {"world": a["interpretation"]["valid"], "knowledge": a["interpretation"]["known"]},
                "today": (a["compare"] or {}).get("text"), "notes": a["notes"],
                "citations": [{"n": c["n"], "fact": c["text"], "id": c["id"], "valid_from": c.get("valid_from"), "valid_to": c.get("valid_to"),
                               "review": c.get("review"), "confidence": c.get("confidence"),
                               "quotes": [{"quote": e["quote"], "source": e["doc_title"]} for e in c["evidence"]]} for c in a["citations"]]}
