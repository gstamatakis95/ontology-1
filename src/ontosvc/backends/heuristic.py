"""Deterministic rule-based backend: no model calls, no domain vocabulary.

It reads text with classic pattern families (capitalised-name detection, determiner and
apposition typing, Hearst and genus definitions, entity-connector-entity open relations,
possessive and prepositional attributes, table structure, cue-word assertion status, and
recency coreference). It is the offline baseline and the CI backend; the Claude backend
implements the same contract with prompts.
"""
from __future__ import annotations

import re
from typing import Any

from ..text import norm_label, norm_name, singular
from ..values import find_values
from .base import ConceptCard, Extraction, Mention, RawFact, SchemaView, TypeHint, Usage

COMMON = set("""The A An So Right Um Yeah Okay And Just From Hi Hello Thanks Thank Can Could Please Let Sorry Give Happy
That This It Its They Their We Our I My You Your Sure If Every Each What Which Who When Yes No Well OK But Or Also Then
There Here He She His Her Is Are Was Do Does Will Would As At In On For To Of With By Not All Some Any Monday Tuesday
Wednesday Thursday Friday Saturday Sunday January February March April May June July August September October November
December USD EUR GBP Summary Details Notes Terms""".split())
FUNCTION = set("""with for of to by from at in on about is are was were be been has have had and or but that which who the a
an our their your this these those it they we you i not no new old current same other more most very also just still
only all some any each every than then so if as us me my its his her into over under after before between during""".split())
AUX = set("is are was were be been being am has have had do does did will 's".split())
NEG = set("not never n't".split())
MODAL = set("might may could would should can".split())
ADV = set("currently now also just really still already actually recently probably definitely".split())
HYP_PHRASES = ["thinking about", "considering", "planning to", "looking to", "interested in"]
NEG_RX = re.compile(r"\b(not|never|no longer|n't)\b", re.I)
# "may" the verb, not the month: "since 1 May 2026", "in May" and "May 3" are dates
_MAY = r"(?<!\d )(?<!\bin )(?<!\bof )(?<!\bsince )(?<!\buntil )(?<!\bfrom )(?<!\bto )(?<!\bearly )(?<!\blate )may(?! \d)"
HYP_RX = re.compile(rf"\b(might|{_MAY}|if|thinking about|considering|would|planning to)\b", re.I)
HEDGE_RX = re.compile(r",?\s*\b(if I remember correctly|if I(?: am|'m) not mistaken|if memory serves|as far as I know|as far as I can tell|I think|I believe|I guess)\b", re.I)
REQ_RX = re.compile(r"^(?:[\w ]+, |[A-Za-z]+ ){0,2}(could you|can you|please|would you)\b", re.I)
NAME_RX = re.compile(r"\b[A-Z][A-Za-z0-9]*(?:-\d+)?(?: (?:of |& )?[A-Z][A-Za-z0-9]*(?:-\d+)?)*")
PRON_RX = re.compile(r"\b([Ww]e|[Oo]ur|I|[Mm]y|[Tt]hey|[Tt]heir|[Ii]t|[Ii]ts)\b")
SENT_RX = re.compile(r"(?<=[.?!])\s+(?=[A-Z\[\"'])")
PREFIX_RX = re.compile(r"(?:^|\s)(the|our|a|an|this|that|their|your)\s+((?:[a-z]+\s){1,3})$", re.I)
GLOSS_RX = re.compile(r"^(?:-\s*)?([A-Z][a-z]+(?: [a-z]+){0,2}): (.+)$")
GENUS_RX = re.compile(r"^(?:An?|The) ([a-z]+(?: [a-z]+)?) (?:that|which|who|where|caused|for|on|in|of|we|or|to)\b")
ISA_RX = re.compile(r"\b(?:An?|Every|Each) ([a-z]+(?: [a-z]+){0,2}) is (?:a kind of|a type of|a sort of|an?) ([a-z]+(?: [a-z]+){0,2})\.", re.I)
ISA_PL_RX = re.compile(r"\b([A-Z][a-z]+(?: [a-z]+){0,2}) are (?:a |an )?(?:kind|type|sort)s? of ([a-z]+(?: [a-z]+){0,2})\.")
SYN_RX = re.compile(r"\b([A-Z][a-z]+(?: [a-z]+){0,2}) are also called ([a-z]+(?: [a-z]+){0,2})\.")
SYN2_RX = re.compile(r"\b(?:An?|The) ([a-z]+(?: [a-z]+){0,2}) is also known as (?:an? )?([a-z]+(?: [a-z]+){0,2})\.", re.I)


def stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    for suf in ("ing", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[: -len(suf)]
            break
    return w[:-1] if w.endswith("e") and len(w) > 3 else w


def pred_key(label: str) -> str:
    """Normalisation key for predicate surface forms ('moved to', 'moves to' and 'move to' agree)."""
    return " ".join(stem(t) for t in re.findall(r"[a-z0-9]+", label.lower()) if t not in AUX)


def clean_connector(c: str) -> str | None:
    c = c.lower().replace("n't", " not").replace("'s", " ")
    c = re.sub(r"\bno longer\b", " ", c)
    for ph in HYP_PHRASES:
        c = c.replace(ph, " ")
    c = re.sub(r"[^a-z0-9 ]", " ", c)
    m = re.search(r"\b(?:the|our|a|an|their|your|his|her)((?: [a-z]+){0,3})\s*$", c)  # trailing determiner phrase
    if m and not any(t in FUNCTION for t in m.group(1).split()):
        c = c[:m.start()]
    toks = [t for t in c.split() if t not in AUX and t not in NEG and t not in MODAL and t not in ADV]
    while toks and toks[0] in ("that", "and", "then", "who", "which"):
        toks = toks[1:]
    if not toks or len(toks) > 5:
        return None
    return " ".join(toks)


class HeuristicBackend:
    name = "heuristic-v1"
    needs_lexicon_passes = True  # learns type words from the corpus, then re-reads with them

    def __init__(self) -> None:
        self.usage = Usage()
        self._definitions: dict[str, str] = {}

    # ---- document context ------------------------------------------------------
    def prepare(self, chunks: list[Any]) -> dict[str, Any]:
        """Find which organisation each speaker says they are from, so 'we' can be resolved."""
        we: dict[str, str] = {}
        for ch in chunks:
            for seg in ch.segments:
                sp = seg.get("speaker")
                if not sp or sp in we:
                    continue
                text = ch.text[seg["start"]:seg["end"]]
                m = re.search(rf"(?:this is|I am|I'm) {re.escape(sp)} (?:from|with|at) ({NAME_RX.pattern})", text)
                if m:
                    we[sp] = m.group(1)
        return {"we": we}

    # ---- extraction ---------------------------------------------------------------
    def extract(self, chunk: Any, schema: SchemaView, context: dict[str, Any]) -> Extraction:
        self.usage.calls += 1
        lex = {norm_label(x) for x in schema.type_lexicon}
        for c in schema.classes:
            lex.update(norm_label(x) for x in [c["label"], *c.get("aliases", [])])
        out = Extraction()
        low_words = set(re.findall(r"\b[a-z]+\b", chunk.text))
        self._last_subject: str | None = None
        for seg in chunk.segments:
            a, b = seg["start"], seg["end"]
            if seg["kind"] == "table":
                self._table(chunk.text[a:b], a, out)
                continue
            if chunk.source_type == "page" and seg["kind"] == "section":
                pos = a
                for line in chunk.text[a:b].split("\n"):
                    if line.strip() and not line.startswith(("#", "|")):
                        self._line(line, pos, None, None, lex, low_words, context, out)
                    pos += len(line) + 1
            elif seg["kind"] == "turn":
                self._line(chunk.text[a:b], a, seg.get("speaker"), seg.get("role"), lex, low_words, context, out)
        return out

    def _line(self, line: str, off: int, speaker: str | None, role: str | None, lex: set[str], low: set[str],
              ctx: dict[str, Any], out: Extraction) -> None:
        body = line[2:] if line.startswith("- ") else line
        boff = off + (len(line) - len(body))
        g = GLOSS_RX.match(body)
        if g and len(g.group(2).split()) >= 3:
            label, definition = g.group(1).lower(), g.group(2)
            out.hints.append(TypeHint(kind="definition", a=label, b=definition, quote=body, start=boff, end=boff + len(body)))
            gm = GENUS_RX.match(definition)
            if gm and norm_label(gm.group(1)) != norm_label(label):
                out.hints.append(TypeHint(kind="genus", a=label, b=gm.group(1), quote=body, start=boff, end=boff + len(body)))
            return
        pos = 0
        for sent in SENT_RX.split(body):
            start = body.find(sent, pos)
            pos = start + len(sent)
            self._sentence(sent, boff + start, speaker, role, lex, low, ctx, out)

    def _sentence(self, sent: str, off: int, speaker: str | None, role: str | None, lex: set[str], low: set[str],
                  ctx: dict[str, Any], out: Extraction) -> None:
        q0, q1 = off, off + len(sent)
        for rx, kind in ((ISA_RX, "subclass"), (ISA_PL_RX, "subclass"), (SYN_RX, "synonym"), (SYN2_RX, "synonym")):
            m = rx.search(sent)
            if m and not (kind == "subclass" and "also" in m.group(0)):
                out.hints.append(TypeHint(kind=kind, a=m.group(1).lower(), b=m.group(2).lower(), quote=sent, start=q0, end=q1))
                return
        values = find_values(sent)
        # --- entity mentions with typing evidence ------------------------------------
        ents: list[dict[str, Any]] = []
        for m in NAME_RX.finditer(sent):
            words, s = m.group().split(" "), m.start()
            while words and (words[0] in COMMON or (s == 0 and words[0].lower() in low and len(words) == 1)):
                s += len(words[0]) + 1
                words = words[1:]
            while words and words[-1] in ("of", "&"):
                words = words[:-1]
            if not words:
                continue
            text = " ".join(words)
            e = s + len(text)
            if any(s < ve and vs < e for vs, ve, _, _ in values):
                continue
            ent = {"text": text, "start": s, "end": e, "bs": s, "ae": e, "type": None, "pron": False}
            pm = PREFIX_RX.search(sent[:s])
            if pm and not any(t in FUNCTION for t in pm.group(2).split()):
                ent["type"], ent["bs"] = pm.group(2).strip(), pm.start() + (1 if sent[pm.start()].isspace() else 0)
            am = re.match(r" ([a-z]+)(?: ([a-z]+))?", sent[e:])
            if am:
                two = f"{am.group(1)} {am.group(2)}" if am.group(2) else None
                after_two = sent[e + am.end():e + am.end() + 1]
                det = sent[max(0, ent["bs"] - 4):ent["bs"]].lower() == "the " or bool(re.search(r"\bthe $", sent[:s]))
                if two and norm_label(two) in lex:
                    ent["type"], ent["ae"] = two, e + am.end()
                elif norm_label(am.group(1)) in lex and am.group(1) not in FUNCTION:
                    ent["type"], ent["ae"] = am.group(1), e + am.end(1)
                elif det and not ent["type"] and am.group(1) not in FUNCTION:
                    # "the <Name> <noun>" closing a clause introduces a new postfix type word
                    if two and after_two in (".", ",", "?", "") and am.group(2) not in FUNCTION:
                        ent["type"], ent["ae"] = two, e + am.end()
                    elif sent[e + am.end(1):e + am.end(1) + 1] in (".", ",", "?", "'", ""):
                        ent["type"], ent["ae"] = am.group(1), e + am.end(1)
                if ent["ae"] > e and re.search(r"\bthe $", sent[:s]):
                    ent["bs"] = s - 4
            cm = re.match(r",? is (?:a|an|one of our|one of the) ([a-z]+(?: [a-z]+)?)[.,]", sent[e:])
            if cm and cm.group(1).split()[0] not in FUNCTION:
                ent["type"] = cm.group(1)
            ents.append(ent)
        # --- subject pronoun -------------------------------------------------------
        first_item = min([x["bs"] for x in ents] + [v[0] for v in values] + [len(sent)])
        pron = None
        for m in PRON_RX.finditer(sent[:first_item]):
            if "," not in sent[m.end():first_item]:
                pron = m
        if pron is not None:
            w = pron.group(1).lower()
            ref = (ctx.get("we", {}).get(speaker or "") if (w in ("we", "our") and role != "internal") else
                   speaker if w in ("i", "my") else self._last_subject if w in ("they", "their", "it", "its") else None)
            if ref:
                ents.append({"text": ref, "start": pron.start(), "end": pron.end(), "bs": pron.start(), "ae": pron.end(),
                             "type": None, "pron": True, "poss": w in ("our", "my", "their", "its")})
        ents.sort(key=lambda x: x["start"])
        cue = HEDGE_RX.sub(" ", sent)  # epistemic hedges do not change the status of a statement
        status = ("requested" if REQ_RX.search(cue) else "hypothetical" if HYP_RX.search(cue)
                  else "negated" if NEG_RX.search(cue) else "asserted")
        facts: list[RawFact] = []
        used_vals: set[int] = set()
        dead: set[int] = set()  # indexes of name spans that turned out to be literal values

        def value_at(p: int) -> tuple[str, str | None, int] | None:
            for i, (vs, ve, dt_, _) in enumerate(values):
                if vs == p:
                    used_vals.add(i)
                    return sent[vs:ve], dt_, ve
            m = re.match(r"([\w\[\]'-]+(?: [\w'-]+){0,4}?)(?=[.,;?!]| at the moment|$)", sent[p:])
            if not m or m.group(1).lower() in FUNCTION:
                return None
            for i, x in enumerate(ents):
                if x["start"] >= p and x["end"] <= p + m.end():
                    dead.add(i)
            return m.group(1), None, p + m.end()

        def fact(subj: dict[str, Any], pred: str, obj: dict[str, Any] | None = None, val: tuple | None = None,
                 conf: float = 0.85) -> None:
            facts.append(RawFact(subject=subj["text"], subject_type=subj["type"], predicate=pred,
                                 object=obj["text"] if obj else None, object_type=obj["type"] if obj else None,
                                 value=val[0] if val else None, datatype=val[1] if val else None, status=status,
                                 quote=sent, start=q0, end=q1, speaker=speaker,
                                 confidence=conf - (0.15 if subj.get("pron") else 0.0)))

        attr_subjects: set[int] = set()
        for i, x in enumerate(ents):
            # possessive attribute: "<E>'s <attr> is <value>" / "our <attr> is <value>"
            pm = re.match(r"(?: [a-z]+){0,2}'s ", sent[x["end"]:]) if not x["pron"] else (
                re.match(r" ", sent[x["end"]:]) if x.get("poss") else None)
            if pm:
                rest0 = x["end"] + pm.end()
                am = re.match(r"([a-z][a-z ]{1,40}?) (?:is|was|are) (?:about |around )?", sent[rest0:])
                if am:
                    v = value_at(rest0 + am.end())
                    if v:
                        fact(x, am.group(1).strip(), val=v)
                        attr_subjects.add(i)
                        continue
            # prepositional attribute: "the <attr> for|of|on <E> is <value>"
            bm = re.search(r"\b[Tt]he ([a-z][a-z ]{1,40}?) (?:for|of|on) $", sent[:x["bs"]])
            am2 = re.match(r" (?:is|was) (?:about |around )?", sent[x["ae"]:])
            if bm and am2 and not x["pron"]:
                v = value_at(x["ae"] + am2.end())
                if v:
                    fact(x, bm.group(1).strip(), val=v)
                    attr_subjects.add(i)
        live = [x for i, x in enumerate(ents) if i not in dead]
        # verb attribute: "<E> <connector> <literal>" with no entity in between
        for vi, (vs, ve, dt_, _) in enumerate(values):
            if vi in used_vals:
                continue
            prev = [x for x in live if x["ae"] <= vs]
            if not prev or any(x["bs"] >= prev[-1]["ae"] and x["ae"] <= vs for x in live if x is not prev[-1]):
                continue
            subj = prev[-1]
            unit = re.match(r" ([a-z]+)\b", sent[ve:]) if dt_ in ("integer", "number") else None
            pred = unit.group(1) if (unit and unit.group(1) not in FUNCTION) else clean_connector(sent[subj["ae"]:vs])
            if pred and not (unit is None and dt_ in ("integer", "number") and pred in FUNCTION):
                fact(subj, pred, val=(sent[vs:ve], dt_, ve), conf=0.8)
                attr_subjects.add(ents.index(subj))
        # relations between consecutive entities
        prev_rel: tuple[dict[str, Any], str] | None = None
        for i in range(len(live) - 1):
            x, y = live[i], live[i + 1]
            if y["pron"] or any(x["ae"] <= v[0] < y["bs"] for v in values):
                continue
            raw = sent[x["ae"]:y["bs"]]
            if re.search(r"[.;:?!]", raw):
                continue
            if raw.strip(" ,").lower() in ("and", "or", "", "and also", "as well as") and prev_rel:
                fact(prev_rel[0], prev_rel[1], obj=y, conf=0.7)
                continue
            pred = clean_connector(raw)
            if not pred:
                continue
            if i == 0 and status == "requested":
                vm = re.search(r"\b(?:you|please) ([a-z]+) (?:the |our )?(?:[a-z]+ ){0,2}$", sent[:x["bs"]].lower().rstrip() + " ")
                if vm and vm.group(1) not in FUNCTION:
                    pred = f"{vm.group(1)} {pred}"
            fact(x, pred, obj=y)
            prev_rel = (x, pred)
        subj0 = next((x for x in live if not x.get("poss")), None) or (live[0] if live else None)
        if facts and subj0 is not None:
            self._last_subject = subj0["text"]
        elif live and not live[0]["pron"]:
            self._last_subject = live[0]["text"]
        out.facts += facts
        for i, x in enumerate(ents):
            if i in dead:
                continue
            out.mentions.append(Mention(text=x["text"], start=off + x["start"], end=off + x["end"], type_label=x["type"],
                                        pronoun=x["pron"], refers_to=x["text"] if x["pron"] else None))

    def _table(self, text: str, off: int, out: Extraction) -> None:
        lines = text.split("\n")
        rows, pos = [], 0
        for ln in lines:
            if ln.startswith("|") and not set(ln) <= set("|- "):
                cells, p = [], 1
                for cell in ln.strip().strip("|").split("|"):
                    lead = len(cell) - len(cell.lstrip())
                    cells.append((cell.strip(), pos + p + lead))
                    p += len(cell) + 1
                rows.append((ln, pos, cells))
            pos += len(ln) + 1
        if len(rows) < 2:
            return
        header = [c[0] for c in rows[0][2]]
        for ln, lpos, cells in rows[1:]:
            if not cells or not cells[0][0]:
                continue
            name, npos = cells[0]
            out.mentions.append(Mention(text=name, start=off + npos, end=off + npos + len(name), type_label=header[0].lower()))
            for j, (cell, cpos) in enumerate(cells[1:], start=1):
                if not cell or j >= len(header):
                    continue
                vals = find_values(cell)
                base = dict(subject=name, subject_type=header[0].lower(), predicate=header[j].lower(), quote=ln.strip(),
                            start=off + lpos, end=off + lpos + len(ln), confidence=0.9)
                if vals and vals[0][0] == 0 and vals[0][1] == len(cell):
                    out.facts.append(RawFact(**base, value=cell, datatype=vals[0][2]))
                elif NAME_RX.fullmatch(cell):
                    out.mentions.append(Mention(text=cell, start=off + cpos, end=off + cpos + len(cell)))
                    out.facts.append(RawFact(**base, object=cell))
                else:
                    out.facts.append(RawFact(**base, value=cell))

    # ---- judgement steps ------------------------------------------------------------
    def define(self, card: ConceptCard, usages: list[str]) -> str:
        if card.definition:
            return card.definition
        if card.kind == "class":
            ex = ", ".join(card.examples[:3])
            return f"A {card.label} mentioned in the sources" + (f", for example {ex}." if ex else ".")
        return f"Relates things as in: {usages[0]}" if usages else f"The {card.label} of something."

    def same_concept(self, a: ConceptCard, b: ConceptCard) -> tuple[str, float]:
        na, nb = norm_label(a.label), norm_label(b.label)
        if a.kind != "class":
            na, nb = pred_key(a.label), pred_key(b.label)
        if na == nb:
            return "same", 0.95
        ta, tb = na.split(), nb.split()
        if a.kind == "class":
            if len(ta) > len(tb) and ta[-len(tb):] == tb:
                return "narrower", 0.8  # "enterprise plan" is a kind of "plan"
            if len(tb) > len(ta) and tb[-len(ta):] == ta:
                return "broader", 0.8
        return "different", 0.6

    def choose_parent(self, child: ConceptCard, candidates: list[ConceptCard]) -> tuple[int | None, float]:
        ct = norm_label(child.label).split()
        for i, c in enumerate(candidates):  # head-noun match wins, else trust the ranked order
            pt = norm_label(c.label).split()
            if len(ct) > len(pt) and ct[-len(pt):] == pt:
                return i, 0.85
        return (0, 0.6) if candidates else (None, 0.0)

    def verify(self, fact: RawFact, span_text: str) -> tuple[bool, float]:
        low = span_text.lower()
        parts = [fact.object or fact.value or ""]
        if fact.subject and fact.subject.lower() not in low and not re.search(r"\b(we|our|i|my|they|their|it|its)\b", low):
            return False, 0.9
        ok = all(p.lower() in low for p in parts if p)
        return ok, 0.9 if ok else 0.9

    def cluster_entities(self, records: list[dict[str, Any]]) -> list[list[int]]:
        def key(r: dict[str, Any]) -> str:
            return norm_name(r["name"]).replace(" ", "")

        groups: list[list[int]] = []
        for i, r in enumerate(records):
            for g in groups:
                h = records[g[0]]
                if key(h) == key(r) or (h.get("key") and h.get("key") == r.get("key")):
                    g.append(i)
                    break
            else:
                groups.append([i])
        return groups

    def curate(self, message: str, ontology: dict[str, Any]) -> list[dict[str, Any]]:
        """Parse simple edit commands. Labels may be quoted; the caller resolves them to ids."""
        ops: list[dict[str, Any]] = []
        lab = r"['\"]?([\w][\w \-]*?)['\"]?"
        for part in re.split(r"(?:;|\.\s+|\band then\b|\bthen\b)", message):
            p = part.strip().rstrip(".")
            if not p:
                continue
            m = re.match(rf"(?i)rename {lab} to {lab}$", p)
            if m:
                ops.append({"op": "rename", "target": m.group(1), "label": m.group(2)})
                continue
            m = re.match(rf"(?i)merge {lab} (?:into|with) {lab}$", p)
            if m:
                ops.append({"op": "merge", "source": m.group(1), "target": m.group(2)})
                continue
            m = re.match(rf"(?i)split {lab} into (.+)$", p)
            if m:
                parts = [x.strip(" '\"") for x in re.split(r",| and ", m.group(2)) if x.strip(" '\"")]
                ops.append({"op": "split", "source": m.group(1), "into": [{"label": x} for x in parts]})
                continue
            m = re.match(rf"(?i)(?:move|put) {lab} under {lab}$", p)
            if m:
                ops.append({"op": "set_parent", "target": m.group(1), "parent": m.group(2)})
                continue
            m = re.match(rf"(?i)(?:delete|remove|deprecate|drop) (?:the )?(?:class |property |relation )?{lab}$", p)
            if m:
                ops.append({"op": "deprecate", "target": m.group(1)})
                continue
            m = re.match(rf"(?i)add (?:a )?(?:class|type) {lab}(?: under {lab})?$", p)
            if m:
                ops.append({"op": "add_class", "label": m.group(1), "parent": m.group(2)})
                continue
            m = re.match(rf"(?i)(?:pin|lock) {lab}$", p)
            if m:
                ops.append({"op": "lock", "target": m.group(1)})
                continue
            m = re.match(rf"(?i)(?:define|describe) {lab} as (.+)$", p)
            if m:
                ops.append({"op": "set_definition", "target": m.group(1), "definition": m.group(2)})
        return ops
