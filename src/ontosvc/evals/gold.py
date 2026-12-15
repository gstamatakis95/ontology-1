"""Synthetic known-answer gold set: sample a KB from a seed ontology, then write transcripts and
Confluence-style pages that mention a known subset of it, with every mention tagged at generation
time. Noise: disfluencies, coreference ("we", "they", "it"), ASR name variants, negated,
hypothetical and requested statements, small talk, synonyms, and outdated pages.

The text is cleaner and more regular than real calls, so this set is for regression and scale,
never the release authority (see docs/evaluation.md).
"""
from __future__ import annotations

import datetime as dt
import html
import json
import random
import re
from pathlib import Path
from typing import Any

from .domains import DOMAINS, FIRST, LAST

FILLERS = ["", "", "", "So ", "Right, ", "Um, ", "Yeah, ", "Okay so ", "And ", "Just to confirm, ", "From what I can see, "]
TAILS = ["", "", "", "", ", as far as I know", ", if I remember correctly", " at the moment", ", by the way"]
SMALL_TALK = ["Thanks for joining today.", "Can you hear me okay?", "Let me share my screen.", "Sorry, my dog is barking.",
              "Give me one second.", "Happy Friday, by the way.", "I was in Lisbon last week so I am catching up.",
              "That makes sense.", "Okay, got it.", "Let me check that for you.", "Sure, go ahead.",
              "Thanks, that is helpful.", "I will follow up by email after this call."]
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]


def plural(w: str) -> str:
    if w.endswith("y") and w[-2] not in "aeiou":
        return w[:-1] + "ies"
    return w + ("es" if w.endswith(("s", "x", "ch", "sh")) else "s")


def article(w: str) -> str:
    return "an" if w[0].lower() in "aeiou" else "a"


class KB:
    def __init__(self, domain: dict[str, Any], rng: random.Random):
        self.d, self.rng = domain, rng
        self.cls = {c["id"]: c for c in domain["classes"]}
        self.rel = {r["id"]: r for r in domain["relations"]}
        self.att = {a["id"]: a for a in domain["attributes"]}
        self.entities: dict[str, dict[str, Any]] = {}
        self.facts: list[dict[str, Any]] = []  # {s,p,o|v,kind,valid_from?,valid_to?}
        self._build()

    def ancestors(self, cid: str) -> list[str]:
        out = []
        while self.cls[cid].get("parent"):
            cid = self.cls[cid]["parent"]
            out.append(cid)
        return out

    def is_a(self, cid: str, anc: str) -> bool:
        return cid == anc or anc in self.ancestors(cid)

    def instances(self, cid: str) -> list[str]:
        return [e["id"] for e in self.entities.values() if self.is_a(e["cls"], cid)]

    def _names(self, spec: dict[str, Any], n: int, used: set[str]) -> list[str]:
        rng, out = self.rng, []
        while len(out) < n:
            k = spec["kind"]
            if k == "person":
                name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
            elif k == "combo":
                name = f"{rng.choice(spec['a'])} {rng.choice(spec['b'])}"
            elif k == "code":
                name = f"{spec['prefix']}-{rng.randint(100, 9999)}"
            else:
                name = spec["items"][len(out)]
            if name not in used:
                used.add(name)
                out.append(name)
        return out

    def _value(self, gen: tuple, name: str) -> Any:
        rng = self.rng
        if gen[0] == "int":
            return rng.randint(gen[1], gen[2])
        if gen[0] == "date":
            return dt.date(gen[1], rng.randint(1, 12), rng.randint(1, 28)).isoformat()
        if gen[0] == "money":
            return f"{rng.randint(gen[1], gen[2]) * 1000}.00 USD"
        if gen[0] == "enum":
            return rng.choice(gen[1])
        if gen[0] == "email":
            return re.sub(r"[^a-z.]", "", name.lower().replace(" ", ".")) + "@example.org"
        raise ValueError(gen)

    def _build(self) -> None:
        rng, used = self.rng, set()
        for c in self.d["classes"]:
            if "names" in c:
                for name in self._names(c["names"], c["n"], used):
                    eid = f"{c['id']}:{name}"
                    self.entities[eid] = {"id": eid, "cls": c["id"], "name": name}
        for r in self.d["relations"]:
            objs = self.instances(r["range"])
            for s in self.instances(r["domain"]):
                lo, hi = r["per_subject"]
                for o in rng.sample(objs, min(len(objs), rng.randint(lo, hi))):
                    self.facts.append({"s": s, "p": r["id"], "o": o, "kind": "rel"})
                if r.get("temporal") and rng.random() < 0.35 and len(objs) > 1:
                    cur = next(f for f in self.facts if f["s"] == s and f["p"] == r["id"])
                    old = rng.choice([o for o in objs if o != cur["o"]])
                    change = dt.date(2026, rng.randint(5, 8), rng.randint(1, 28)).isoformat()
                    cur["valid_from"] = change
                    self.facts.append({"s": s, "p": r["id"], "o": old, "kind": "rel", "valid_to": change})
        for a in self.d["attributes"]:
            for s in self.instances(a["domain"]):
                self.facts.append({"s": s, "p": a["id"], "v": self._value(a["gen"], self.entities[s]["name"]), "kind": "attr"})

    def about(self, eid: str, date: str | None = None) -> list[dict[str, Any]]:
        out = []
        for f in self.facts:
            if eid not in (f["s"], f.get("o")):
                continue
            if date and ((f.get("valid_to") and date >= f["valid_to"]) or (f.get("valid_from") and date < f["valid_from"])):
                continue
            out.append(f)
        return out


class Writer:
    """Realises facts as sentences and keeps mention offsets."""

    def __init__(self, kb: KB, rng: random.Random, spoken: bool):
        self.kb, self.rng, self.spoken = kb, rng, spoken
        self.seen: set[str] = set()
        self.last_subject: str | None = None

    def value_text(self, att: dict[str, Any], v: Any) -> str:
        rng, t = self.rng, att["datatype"]
        if t == "date":
            d = dt.date.fromisoformat(v)
            return rng.choice([f"{MONTHS[d.month - 1]} {d.day}, {d.year}", f"{d.day} {MONTHS[d.month - 1]} {d.year}", v])
        if t == "money":
            n = int(float(v.split()[0]))
            return rng.choice([f"${n:,}", f"{n:,} dollars", f"USD {n:,}"])
        return str(v)

    def mention(self, eid: str, allow_type: bool = True) -> tuple[str, int, int, str]:
        """Returns (text, mention start, mention end, kind). Type words sit outside the mention span."""
        e, rng = self.kb.entities[eid], self.rng
        c = self.kb.cls[e["cls"]]
        name, kind = e["name"], "name"
        if self.spoken and " " in name and c["names"]["kind"] == "combo" and rng.random() < 0.06:
            a, b = name.split(" ", 1)
            m = re.match(r"([A-Z][a-z]{3,}?)(wind|water|clad|haven|crest|line|bridge)$", a)
            if m:
                name, kind = f"{m.group(1)} {m.group(2).capitalize()} {b}", "variant"
        first = eid not in self.seen
        self.seen.add(eid)
        if c.get("postfix"):
            word = c["label"] if rng.random() < 0.8 else rng.choice(c.get("aliases") or [c["label"]])
            if rng.random() < (0.85 if first else 0.6):
                return f"the {name} {word}", 4, 4 + len(name), kind
            return name, 0, len(name), kind
        if allow_type and rng.random() < (0.6 if first else 0.12):
            r = rng.random()
            parent = c.get("parent")
            word = c["label"] if r < 0.6 else (rng.choice(c["aliases"]) if c.get("aliases") and r < 0.85
                                               else (self.kb.cls[parent]["label"] if parent else c["label"]))
            det = rng.choice(["the", "our"]) if self.kb.d["call"]["focus"] == c["id"] or rng.random() < 0.3 else "the"
            pre = f"{det} {word} "
            return pre + name, len(pre), len(pre) + len(name), kind
        return name, 0, len(name), kind

    def sentence(self, f: dict[str, Any], status: str = "asserted", speaker_ent: str | None = None,
                 we_ent: str | None = None, decorate: bool = True) -> dict[str, Any] | None:
        kb, rng = self.kb, self.rng
        spec = kb.rel[f["p"]] if f["kind"] == "rel" else kb.att[f["p"]]
        key = {"asserted": "t", "negated": "neg", "hypothetical": "hyp", "requested": "req"}[status]
        if not spec.get(key):
            return None
        tpl = rng.choice(spec[key])
        tpl = tpl[1:] if tpl.startswith("~") else tpl
        s_ent = f["s"]
        # pronoun choices for the subject, only when the template leads with it
        pron = None
        if tpl.startswith("{s}") and status in ("asserted", "negated", "hypothetical"):
            if self.spoken and speaker_ent and s_ent == speaker_ent and rng.random() < 0.6:
                pron = "I"
            elif self.spoken and we_ent and s_ent == we_ent and rng.random() < 0.45:
                pron = "we"
            elif self.last_subject == s_ent and rng.random() < 0.3:
                top = (kb.ancestors(kb.entities[s_ent]["cls"]) or [kb.entities[s_ent]["cls"]])[-1]
                pron = "they" if top in ("Organization", "Person", "Party", "Vendor") else "it"
        pword = None
        if pron and " no longer " in tpl:
            pron = None
        if pron:
            rest = tpl[3:]
            if rest.startswith("'s "):
                pword, tpl = {"I": "my", "we": "our", "they": "their", "it": "its"}[pron], "{s}" + rest[2:]
            else:
                pword = pron
                vm = re.match(r" (\w+)", rest)
                if vm and pron != "it":  # subject-verb agreement
                    v = vm.group(1)
                    conj = {"is": "am" if pron == "I" else "are", "was": "was" if pron == "I" else "were",
                            "has": "have", "does": "do"}.get(v)
                    if conj is None and v.endswith("s") and len(v) > 3:
                        conj = v[:-3] + "y" if v.endswith("ies") else v[:-1]
                    if conj:
                        tpl = "{s} " + conj + rest[1 + len(v):]
        mentions: list[dict[str, Any]] = []
        out = ""
        pos = 0
        for m in re.finditer(r"\{(s|o|v)\}", tpl):
            out += tpl[pos:m.start()]
            pos = m.end()
            slot = m.group(1)
            if slot == "v":
                out += self.value_text(spec, f["v"])
            elif slot == "s" and pword and m.start() == 0:
                mentions.append({"start": len(out), "end": len(out) + len(pword), "entity": s_ent, "kind": "pronoun"})
                out += pword
            else:
                eid = f["s"] if slot == "s" else f["o"]
                text, a, b, kind = self.mention(eid, allow_type=not tpl[pos:].startswith("'s"))
                mentions.append({"start": len(out) + a, "end": len(out) + b, "entity": eid, "kind": kind})
                out += text
        out += tpl[pos:]
        self.last_subject = s_ent
        pre = rng.choice(FILLERS) if (decorate and self.spoken) else ""
        tail = rng.choice(TAILS) if (decorate and self.spoken and status == "asserted") else ""
        if not pre and out[0].islower() and not (mentions and mentions[0]["start"] == 0 and mentions[0]["kind"] != "pronoun"):
            out = out[0].upper() + out[1:]
        elif pre and out.startswith("I "):
            pass
        end = "?" if status == "requested" and out.lower().startswith(("could", "can")) else "."
        text = pre + out + tail + end
        for m in mentions:
            m["start"] += len(pre)
            m["end"] += len(pre)
        fact = {k: f[k] for k in ("s", "p", "kind") if k in f}
        fact.update({"o": f["o"]} if "o" in f else {"v": f["v"]})
        fact["status"] = status
        return {"text": text, "mentions": mentions, "facts": [fact]}


def _counterfactual(kb: KB, f: dict[str, Any], rng: random.Random) -> dict[str, Any] | None:
    """A statement that is NOT true in the KB, for negated, hypothetical and requested turns."""
    if f["kind"] == "rel":
        truths = {x["o"] for x in kb.facts if x["s"] == f["s"] and x["p"] == f["p"]}
        pool = [o for o in kb.instances(kb.rel[f["p"]]["range"]) if o not in truths]
        return {**{k: f[k] for k in ("s", "p", "kind")}, "o": rng.choice(pool)} if pool else None
    v = kb._value(kb.att[f["p"]]["gen"], kb.entities[f["s"]]["name"])
    return None if v == f["v"] else {**{k: f[k] for k in ("s", "p", "kind")}, "v": v}


def _neighbourhood(kb: KB, focus: str, date: str, rng: random.Random, n: int) -> list[dict[str, Any]]:
    first = kb.about(focus, date)
    hop = {x for f in first for x in (f["s"], f.get("o")) if x and x != focus}
    second = [f for e in sorted(hop) for f in kb.about(e, date) if focus not in (f["s"], f.get("o"))]
    rng.shuffle(second)
    picked = first + second[: max(0, n - len(first))]
    rng.shuffle(picked)
    return picked[:n]


def make_transcript(kb: KB, rng: random.Random, idx: int, focus: str, date: str) -> dict[str, Any]:
    call = kb.d["call"]
    w = Writer(kb, rng, spoken=True)
    if call["customer_link"]:
        custs = [f["s"] for f in kb.facts if f["p"] == call["customer_link"] and f["o"] == focus]
        customer = rng.choice(custs) if custs else None
    else:
        customer = focus
    agent = rng.choice(kb.instances(call["agent"]))
    cname = kb.entities[customer]["name"] if customer else "Customer"
    aname = kb.entities[agent]["name"]
    turns: list[dict[str, Any]] = []

    def say(speaker: str, pieces: list[dict[str, Any]]) -> None:
        turns.append({"speaker": speaker, "pieces": pieces})

    say(aname, [{"text": rng.choice(["Hi, thanks for joining.", "Hello, thanks for making the time."]), "mentions": [], "facts": []}])
    if customer and call["customer_link"]:
        fname = kb.entities[focus]["name"]
        text = f"Hi, this is {cname} from {fname}."
        w.seen.update({customer, focus})
        say(cname, [{"text": text, "mentions": [
            {"start": 12, "end": 12 + len(cname), "entity": customer, "kind": "name"},
            {"start": 18 + len(cname), "end": 18 + len(cname) + len(fname), "entity": focus, "kind": "name"}],
            "facts": [{"s": customer, "p": call["customer_link"], "o": focus, "kind": "rel", "status": "asserted"}]}])
    elif customer:
        text = f"Hi, this is {cname}."
        w.seen.add(customer)
        say(cname, [{"text": text, "mentions": [{"start": 12, "end": 12 + len(cname), "entity": customer, "kind": "name"}], "facts": []}])
    plan: list[tuple[dict[str, Any], str]] = [(f, "asserted") for f in _neighbourhood(kb, focus, date, rng, rng.randint(8, 12))]
    for status, k in (("negated", rng.randint(1, 2)), ("hypothetical", rng.randint(1, 2)), ("requested", rng.randint(0, 1))):
        cands = [f for f, _ in plan if (kb.rel.get(f["p"]) or kb.att.get(f["p"]) or {}).get(
            {"negated": "neg", "hypothetical": "hyp", "requested": "req"}[status])]
        for base in rng.sample(cands, min(k, len(cands))):
            cf = _counterfactual(kb, base, rng)
            if cf:
                plan.insert(rng.randint(1, len(plan)), (cf, status))
    we_ent = focus if call["customer_link"] else None
    i = 0
    while i < len(plan):
        by_customer = customer is not None and rng.random() < 0.5
        speaker_ent = customer if by_customer else agent
        pieces = []
        if rng.random() < 0.3:
            pieces.append({"text": rng.choice(SMALL_TALK), "mentions": [], "facts": []})
        for _ in range(rng.randint(1, 3)):
            if i >= len(plan):
                break
            f, status = plan[i]
            i += 1
            p = w.sentence(f, status, speaker_ent=speaker_ent, we_ent=we_ent if by_customer else None)
            if p:
                pieces.append(p)
        if pieces:
            say(cname if by_customer else aname, pieces)
        w.last_subject = None if rng.random() < 0.5 else w.last_subject
    say(aname, [{"text": "Thanks, I think that covers everything.", "mentions": [], "facts": []}])
    participants = [{"name": aname, "role": "internal"}] + ([{"name": cname, "role": "customer"}] if customer else [])
    raw = {"id": f"call-{idx:03d}", "title": f"Call with {kb.entities[focus]['name']}", "date": date,
           "participants": participants,
           "turns": [{"speaker": t["speaker"], "t": f"00:{k:02d}:00", "text": " ".join(p["text"] for p in t["pieces"])}
                     for k, t in enumerate(turns)]}
    pieces = [dict(p, speaker=t["speaker"], speaker_entity=(customer if t["speaker"] == cname else agent))
              for t in turns for p in t["pieces"]]
    return {"id": raw["id"], "source_type": "transcript", "title": raw["title"], "date": date, "raw": raw, "pieces": pieces}


def _page(pid: str, title: str, date: str, blocks: list[tuple[str, Any]]) -> dict[str, Any]:
    """blocks: ('h2', text) | ('p', [pieces]) | ('ul', [pieces]) | ('table', (header, [row pieces]))."""
    out, pieces = [f"<h1>{html.escape(title)}</h1>"], []
    for kind, content in blocks:
        if kind == "h2":
            out.append(f"<h2>{html.escape(content)}</h2>")
        elif kind == "p":
            out.append("<p>" + html.escape(" ".join(p["text"] for p in content)) + "</p>")
            pieces += content
        elif kind == "ul":
            out.append("<ul>" + "".join(f"<li>{html.escape(p['text'])}</li>" for p in content) + "</ul>")
            pieces += content
        elif kind == "table":
            header, rows = content
            out.append("<table><tbody><tr>" + "".join(f"<th>{html.escape(h)}</th>" for h in header) + "</tr>" +
                       "".join("<tr>" + "".join(f"<td>{html.escape(c)}</td>" for c in r["cells"]) + "</tr>" for r in rows) +
                       "</tbody></table>")
            pieces += rows
    return {"id": pid, "source_type": "page", "title": title, "date": date,
            "raw": {"id": pid, "source_type": "page", "title": title, "date": date, "storage": "".join(out)}, "pieces": pieces}


def make_table_page(kb: KB, rng: random.Random, pid: str, spec: dict[str, Any], date: str) -> dict[str, Any]:
    c = kb.cls[spec["cls"]]
    head0 = (rng.choice(c["aliases"]) if c.get("aliases") and rng.random() < 0.25 else c["label"]).capitalize()
    cols = [kb.rel.get(x) or kb.att[x] for x in spec["cols"]]
    header = [head0] + [x["header"] for x in cols]
    rows = []
    for s in rng.sample(kb.instances(spec["cls"]), min(8, len(kb.instances(spec["cls"])))):
        cells, facts, ments = [kb.entities[s]["name"]], [], []
        ok = True
        for x in cols:
            fs = [f for f in kb.about(s, date) if f["s"] == s and f["p"] == x["id"]]
            if not fs:
                cells.append("")
                continue
            f = fs[0]
            cells.append(kb.entities[f["o"]]["name"] if "o" in f else Writer(kb, rng, False).value_text(x, f["v"]))
            facts.append({**{k: f[k] for k in ("s", "p", "kind")}, **({"o": f["o"]} if "o" in f else {"v": f["v"]}), "status": "asserted"})
        if not ok:
            continue
        text = "| " + " | ".join(cells) + " |"
        pos = 2
        for ci, cell in enumerate(cells):
            ent = s if ci == 0 else next((f["o"] for f in facts if f["p"] == cols[ci - 1]["id"] and "o" in f), None)
            if ent and cell:
                ments.append({"start": pos, "end": pos + len(cell), "entity": ent, "kind": "name"})
            pos += len(cell) + 3
        rows.append({"text": text, "cells": cells, "mentions": ments, "facts": facts})
    intro = {"text": f"This page lists every {c['label']} we track, updated on {date}.", "mentions": [], "facts": []}
    return _page(pid, spec["title"], date, [("p", [intro]), ("table", (header, rows))])


def make_glossary(kb: KB, rng: random.Random, pid: str, classes: list[dict[str, Any]], date: str) -> dict[str, Any]:
    items, notes = [], []
    for c in classes:
        items.append({"text": f"{c['label'].capitalize()}: {c['definition']}", "mentions": [], "facts": [],
                      "tbox": {"define": c["id"]}})
        if c.get("parent") and rng.random() < 0.7:
            pl = kb.cls[c["parent"]]["label"]
            notes.append({"text": rng.choice([f"{article(c['label']).capitalize()} {c['label']} is a kind of {pl}.",
                                              f"Every {c['label']} is {article(pl)} {pl}.",
                                              f"{plural(c['label']).capitalize()} are a type of {pl}."]),
                          "mentions": [], "facts": [], "tbox": {"subclass": [c["id"], c["parent"]]}})
        for al in c.get("aliases", []):
            if rng.random() < 0.6:
                notes.append({"text": rng.choice([f"{plural(c['label']).capitalize()} are also called {plural(al)}.",
                                                  f"{article(c['label']).capitalize()} {c['label']} is also known as {article(al)} {al}."]),
                              "mentions": [], "facts": [], "tbox": {"synonym": [c["id"], al]}})
    rng.shuffle(notes)
    return _page(pid, f"Glossary part {pid[-1]}", date, [("h2", "Terms"), ("ul", items), ("h2", "Notes"), ("p", notes)])


def make_brief(kb: KB, rng: random.Random, pid: str, focus: str, date: str) -> dict[str, Any]:
    w = Writer(kb, rng, spoken=False)
    facts = _neighbourhood(kb, focus, date, rng, rng.randint(7, 11))
    pieces = [p for p in (w.sentence(f) for f in facts) if p]
    extra = []
    for status in ("negated", "hypothetical"):
        cands = [f for f in facts if (kb.rel.get(f["p"]) or kb.att.get(f["p"]) or {}).get("neg" if status == "negated" else "hyp")]
        if cands:
            cf = _counterfactual(kb, rng.choice(cands), rng)
            p = cf and w.sentence(cf, status)
            if p:
                extra.append(p)
    half = len(pieces) // 2
    name = kb.entities[focus]["name"]
    return _page(pid, f"Brief: {name}", date, [("h2", "Summary"), ("p", pieces[:half]), ("h2", "Details"),
                                               ("ul", pieces[half:]), ("h2", "Open questions"), ("p", extra)])


def generate(domain_name: str, seed: int = 7, n_calls: int = 48, n_briefs: int = 14) -> dict[str, Any]:
    domain = DOMAINS[domain_name]
    rng = random.Random(f"{domain_name}-{seed}")
    kb = KB(domain, rng)
    docs: list[dict[str, Any]] = []
    focuses = kb.instances(domain["call"]["focus"])
    for i in range(n_calls):
        date = (dt.date(2026, 2, 1) + dt.timedelta(days=int(i * 300 / n_calls))).isoformat()
        docs.append(make_transcript(kb, rng, i, focuses[i % len(focuses)], date))
    pi = 0
    for spec in domain["tables"]:
        docs.append(make_table_page(kb, rng, f"page-table-{pi}", spec, "2026-10-15"))
        docs.append(make_table_page(kb, rng, f"page-tableb-{pi}", spec, "2026-11-20"))
        pi += 1
    cl = list(domain["classes"])
    rng.shuffle(cl)
    for k in range(2):
        docs.append(make_glossary(kb, rng, f"page-glossary-{k + 1}", cl[k::2], "2026-01-10"))
    pool = [e for c in domain["classes"] if "names" in c for e in kb.instances(c["id"])[:3]]
    for k, focus in enumerate(rng.sample(pool, min(n_briefs, len(pool)))):
        early = k % 3 == 0  # some briefs are old and may state values that later calls supersede
        docs.append(make_brief(kb, rng, f"page-brief-{k:02d}", focus, "2026-03-01" if early else "2026-11-01"))
    # split: glossaries and the first copy of each reference table are always in train (they are schema
    # evidence); the later table snapshots alternate between test and holdout; the rest is 60/20/20 by type
    for d in docs:
        d["domain"] = domain_name
    by_type: dict[str, list[dict[str, Any]]] = {}
    for d in docs:
        by_type.setdefault("glossary" if "glossary" in d["id"] else d["id"].rsplit("-", 1)[0], []).append(d)
    for t, ds in by_type.items():
        order = list(ds)
        rng.shuffle(order)
        for j, d in enumerate(order):
            frac = j / len(order)
            d["split"] = "train" if (t in ("glossary", "page-table") or frac < 0.6) else ("test" if frac < 0.8 else "holdout")
            if t == "page-tableb":
                d["split"] = "test" if j % 2 == 0 else "holdout"
    ontology = {
        "classes": [{k: c.get(k) for k in ("id", "label", "definition", "aliases", "parent", "high_stakes")} for c in domain["classes"]],
        "relations": [{"id": r["id"], "label": r["label"], "definition": r["definition"], "domain": r["domain"],
                       "range": r["range"], "cardinality": r["card"], "temporal": bool(r.get("temporal")),
                       # a curated ontology lists a few synonyms, not every paraphrase: keep two (inverse ones marked "~")
                       "aliases": [("~" if t.startswith("~") else "") + re.sub(r"\{.\}|~", "", t).strip()
                                   for t in r["t"][:2]] + ([r["header"].lower()] if r.get("header") else [])}
                      for r in domain["relations"]],
        "attributes": [{"id": a["id"], "label": a["label"], "definition": a["definition"], "domain": a["domain"],
                        "datatype": a["datatype"], "key": bool(a.get("key")),
                        "enum_values": [v.lower() for v in a["gen"][1]] if a["gen"][0] == "enum" else [],
                        "aliases": [a["header"].lower()] if a["header"].lower() != a["label"] else []}
                       for a in domain["attributes"]],
        "disjoint": [list(x) for x in domain["disjoint"]],
    }
    return {"gold_version": f"synthetic-{domain_name}-seed{seed}-v2", "domain": domain_name, "ontology": ontology,
            "entities": list(kb.entities.values()), "facts": kb.facts,
            "competency_questions": domain["competency_questions"], "documents": docs}


def write(out_dir: str | Path, seed: int = 7) -> list[Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in DOMAINS:
        p = out_dir / f"{name}.json"
        p.write_text(json.dumps(generate(name, seed), indent=1, ensure_ascii=False), encoding="utf-8")
        paths.append(p)
    return paths
