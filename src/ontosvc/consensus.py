"""Consensus over independent readings of one corpus.

An LLM backend answers the open extraction differently every time it is sampled: the same sentence yields
"contact" or "person", "raised a ticket" or "opened a ticket". One reading consolidated into a schema is
therefore one draw from a distribution of schemas. Discovery with such a backend makes K complete readings
(extraction sample, vocabulary consolidation, clustering, hierarchy, properties), and this module merges them:

1. align   the classes of different readings by label, type words and shared instances; the properties by the
           (subject, object) pairs and attribute values they were observed on, in either direction;
2. vote    an element is kept when a majority of the readings contain it;
3. decide  label, parent, domain, range, datatype and cardinality by majority, with rule-based tie breaks
           that do not depend on sampling counts.

Alignment is extensional: the readings saw the same documents, so two properties that connect the same entity
pairs are the same property whatever each reading called it. No model call is made here.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from .backends.heuristic import pred_key
from .text import norm_label


class _Groups:
    """Union-find that keeps at most one member per reading in a group, with an orientation bit per member."""

    def __init__(self) -> None:
        self.root: dict[Any, Any] = {}
        self.members: dict[Any, dict[Any, bool]] = {}

    def add(self, k: Any) -> None:
        self.root[k] = k
        self.members[k] = {k: False}

    def union(self, a: Any, b: Any, flip: bool = False) -> bool:
        ra, rb = self.root[a], self.root[b]
        if ra == rb:
            return False
        if {m[0] for m in self.members[ra]} & {m[0] for m in self.members[rb]}:
            return False  # two elements of one reading are different elements by that reading's own judgement
        rel = self.members[ra][a] ^ self.members[rb][b] ^ flip
        for m, f in self.members.pop(rb).items():
            self.members[ra][m] = f ^ rel
            self.root[m] = ra
        return True


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def _class_groups(views: list[Any]) -> list[list[tuple[int, str]]]:
    items = [(v, k) for v, d in enumerate(views) for k in sorted(d.cl)]
    g = _Groups()
    for it in items:
        g.add(it)
    cl = lambda it: views[it[0]].cl[it[1]]  # noqa: E731
    words = {it: {norm_label(cl(it)["label"]), *cl(it)["members"]} for it in items}
    cands = []
    for i, a in enumerate(items):
        for b in items[i + 1:]:
            if a[0] == b[0]:
                continue
            ca, cb = cl(a), cl(b)
            ha, hb = norm_label(ca["label"]), norm_label(cb["label"])
            jac = _jaccard(ca["inst"], cb["inst"])
            if ca["bound"] and ca["bound"] == cb["bound"]:
                score = 4.0
            elif ha == hb:
                score = 3.0
            elif ha in words[b] or hb in words[a]:
                score = 2.0 + jac
            elif words[a] & words[b]:
                score = 1.0 + jac
            elif jac >= 0.5 and len(ca["inst"] & cb["inst"]) >= 2:
                score = jac
            else:
                continue
            cands.append((-score, ha, hb, a, b))
    for _, _, _, a, b in sorted(cands):
        g.union(a, b)
    return [sorted(m) for m in g.members.values()]


def _prop_keys(p: dict[str, Any]) -> set[tuple[str, bool]]:
    return {(pred_key(x.lstrip("~")), x.startswith("~")) for x in [p["label"], *p["aliases"]]}


CLEAR_SHARE = 0.6  # a type seen on at least this share is the domain or range without looking further
COVER_SHARE = 0.7  # share of a class's instances that other classes must account for before it is folded into their parent
NOISE_SHARE = 0.1  # a type seen on less than this share of a property's subjects (or objects) is a typing slip


def merge(views: list[Any], need: int | None = None) -> dict[str, Any]:
    """Merge K readings (Discovery objects that have run their clustering) into one set of class clusters,
    parents and properties in the shape Discovery._ops expects. Returns them with a record of what was voted out."""
    k_views = len(views)
    need = need or k_views // 2 + 1
    report: dict[str, Any] = {"views": k_views, "need": need, "classes_dropped": [], "properties_dropped": [], "label_votes": []}

    # ---- classes ----------------------------------------------------------------------------------------
    groups = _class_groups(views)
    cl: dict[str, dict[str, Any]] = {}
    gid: dict[tuple[int, str], str] = {}  # (reading, cluster) -> consensus key
    taken: set[str] = set()
    # Kept: a majority of the readings has the class; or the sources define the term themselves (a quoted
    # glossary definition is stated knowledge, and one reading that found it is enough); or the readings only
    # disagree on whether a word is a kind of its parent or another name for it, and then the distinction wins,
    # because a reading that keeps two words apart has seen a difference that the merging readings did not.
    index = {it: gi for gi, ms in enumerate(groups) for it in ms}
    why: dict[int, str] = {}
    for gi, ms in enumerate(groups):
        cs = [views[v].cl[c] for v, c in ms]
        if len(ms) >= need:
            why[gi] = "majority"
        elif any(c["bound"] for c in cs):
            why[gi] = "existing"
        elif any(c.get("stated") for c in cs):
            why[gi] = "defined in the sources"
    for gi, ms in enumerate(groups):
        if gi in why:
            continue
        heads_ = {norm_label(views[v].cl[c]["label"]) for v, c in ms}
        pgs = {index.get((v, views[v].parent.get(c) or "")) for v, c in ms}
        pg = next(iter(pgs))
        if len(pgs) != 1 or pg is None or why.get(pg) is None:
            continue
        have = {v for v, _ in ms}
        if all(any(v2 == u and heads_ & set(views[v2].cl[c2]["members"]) for v2, c2 in groups[pg]) for u in range(k_views) if u not in have):
            why[gi] = "kind of its parent in some readings, another name for it in the others"
    ranked = sorted(range(len(groups)), key=lambda gi: (-len(groups[gi]), -sum(len(views[v].cl[c]["inst"]) for v, c in groups[gi]), groups[gi]))
    for gi in ranked:
        ms = groups[gi]
        cs = [views[v].cl[c] for v, c in ms]
        bound = next((c["bound"] for c in cs if c["bound"]), None)
        heads = Counter(norm_label(c["label"]) for c in cs)
        if gi not in why:
            report["classes_dropped"].append({"labels": sorted(heads), "readings": len(ms)})
            continue
        if why[gi] != "majority":
            report.setdefault("classes_kept_below_majority", []).append({"label": sorted(heads)[0], "readings": len(ms), "why": why[gi]})
        present = Counter(w for c in cs for w in {norm_label(c["label"]), *c["members"]})
        order = sorted(heads, key=lambda w: (-heads[w], -present[w], len(w.split()), w))
        word = next((w for w in order if w not in taken), None)
        if word is None:
            report["classes_dropped"].append({"labels": sorted(heads), "readings": len(ms), "why": "label taken"})
            continue
        taken.add(word)
        if len(heads) > 1:
            report["label_votes"].append({"kind": "class", "chosen": word, "votes": dict(heads)})
        lead = next((c for c in cs if norm_label(c["label"]) == word and c.get("stated")), None) or next(c for c in cs if norm_label(c["label"]) == word)
        aliases = sorted({a for c in cs for a in [c["label"], *c["aliases"]] if norm_label(a) != word})
        pconf = [c["parent_conf"] for c in cs if c.get("parent_conf") is not None]
        cl[word] = {"key": word, "members": sorted({m for c in cs for m in c["members"]}), "head": word, "label": lead["label"],
                    "bound": bound, "aliases": aliases, "inst": set().union(*(c["inst"] for c in cs)),
                    "docs": set().union(*(c["docs"] for c in cs)),
                    "definition": lead["definition"] or next((c["definition"] for c in cs if c["definition"]), ""),
                    "ev": lead["ev"], "parent": None, "readings": len(ms),
                    "inst_votes": Counter(e for c in cs for e in c["inst"])}
        if pconf:
            cl[word]["parent_conf"] = round(sum(pconf) / len(pconf), 3)
        for it in ms:
            gid[it] = word
    # an alias names one class only: the label of another class wins over an alias, then the class more readings gave it to
    alias_votes: dict[str, Counter] = defaultdict(Counter)
    for ms in groups:
        for v, c in ms:
            if (v, c) in gid:
                for a in views[v].cl[c]["aliases"]:
                    alias_votes[norm_label(a)][gid[(v, c)]] += 1
    for word, c in cl.items():
        keep = []
        for a in c["aliases"]:
            na = norm_label(a)
            owner = sorted(alias_votes[na].items(), key=lambda kv: (-kv[1], kv[0]))[0][0] if alias_votes[na] else word
            if na not in cl and owner == word and na not in {norm_label(x) for x in keep}:
                keep.append(a)
        c["aliases"] = keep

    def anc_groups(v: int, c: str) -> list[str]:
        out, cur, seen = [], views[v].parent.get(c), {c}
        while cur and cur not in seen:
            seen.add(cur)
            if (v, cur) in gid:
                out.append(gid[(v, cur)])
            cur = views[v].parent.get(cur)
        return out

    # Each reading votes for the direct parent it gave the class: its nearest ancestor that the consensus kept.
    # A reading can only vote for a parent it knows, so the share is taken among the readings that have both
    # classes. A parent that one reading found in a glossary is not outvoted by two readings that never saw it.
    direct: dict[str, Counter] = defaultdict(Counter)
    has: dict[str, set[int]] = defaultdict(set)
    for (v, c), word in gid.items():
        has[word].add(v)
        up = [h for h in anc_groups(v, c) if h != word]
        if up:
            direct[word][up[0]] += 1
    share = {w: {h: n / len(has[w] & has[h]) for h, n in direct[w].items()} for w in cl}
    parent: dict[str, str] = {}

    def cycle(child: str, par: str) -> bool:
        cur: str | None = par
        while cur:
            if cur == child:
                return True
            cur = parent.get(cur)
        return False

    for w in sorted(cl, key=lambda k: (-len(cl[k]["inst"]), k)):
        for h in sorted((h for h, x in share[w].items() if x > 0.5), key=lambda h: (-share[w][h], -direct[w][h], h)):
            if not cycle(w, h):
                parent[w] = h
                cl[w]["parent"] = h
                break

    # A generic word beside the role words. One reading types a caller "person" where another types the same
    # caller "policyholder", so the union of the readings shows what no single reading can: nearly every instance
    # of the generic class is, elsewhere, an instance of one of several classes that already share a parent.
    # The generic class is then another name for that parent, not a class of its own beside its children.
    for w in sorted(cl):
        if w not in cl or cl[w]["bound"] or not cl[w]["inst"]:
            continue
        inst = cl[w]["inst"]
        by_parent: dict[str, list[str]] = defaultdict(list)
        for h in sorted(cl):
            if h != w and parent.get(h) and parent[h] != w and len(cl[h]["inst"] & inst) >= 2:
                by_parent[parent[h]].append(h)
        for par, kids in sorted(by_parent.items()):
            covered = set().union(*(cl[h]["inst"] & inst for h in kids))
            if par in cl and len(kids) >= 2 and len(covered) >= COVER_SHARE * len(inst) and not cycle(w, par) and par != w:
                tgt, src = cl[par], cl.pop(w)
                tgt["aliases"] = sorted({*tgt["aliases"], src["label"], *src["aliases"]} - {tgt["label"]})
                tgt["members"] = sorted({*tgt["members"], *src["members"]})
                tgt["inst"] |= src["inst"]
                tgt["docs"] |= src["docs"]
                for it, word in list(gid.items()):
                    if word == w:
                        gid[it] = par
                for h, p_ in list(parent.items()):
                    if p_ == w:
                        parent[h] = par
                        cl[h]["parent"] = par
                parent.pop(w, None)
                report.setdefault("classes_folded", []).append({"label": src["label"], "into": tgt["label"], "covered_by": [cl[h]["label"] for h in kids]})
                break

    def to_group(v: int, c: str | None) -> str | None:
        if c is None:
            return None
        return gid.get((v, c)) or next(iter(anc_groups(v, c)), None)

    def related(a: str | None, b: str | None) -> bool:
        return bool(a and b) and (a in chain(b) or b in chain(a))

    def chain(x: str) -> list[str]:
        out, cur = [x], parent.get(x)
        while cur and cur not in out:
            out.append(cur)
            cur = parent.get(cur)
        return out

    def lca(counts: Counter) -> str | None:
        """The class that covers the types observed on one side of a property (types under a tenth are noise)."""
        total = sum(counts.values())
        keep = sorted((c for c, n in counts.items() if n / total >= NOISE_SHARE), key=lambda c: (-counts[c], c)) if total else []
        if not keep:
            return None
        if counts[keep[0]] / total >= CLEAR_SHARE:
            return keep[0]
        chains = [chain(c) for c in keep]
        for c in chains[0]:
            if all(c in ch for ch in chains[1:]):
                return c
        return keep[0]

    def wording(fc: Counter) -> str:
        top = max(fc.values())
        return sorted((f for f, n in fc.items() if 2 * n >= top), key=lambda f: (len(f.split()), len(f), f))[0]

    # ---- properties -------------------------------------------------------------------------------------
    items = [(v, i) for v, d in enumerate(views) for i in range(len(d.props))]
    pr = lambda it: views[it[0]].props[it[1]]  # noqa: E731
    dom = {it: to_group(it[0], pr(it)["domain"]) for it in items}
    rng = {it: (to_group(it[0], pr(it)["range"]) if pr(it)["kind"] == "object" else None) for it in items}
    keys = {it: _prop_keys(pr(it)) for it in items}
    g = _Groups()
    for it in items:
        g.add(it)
    cands = []
    for i, a in enumerate(items):
        pa = pr(a)
        sa = set(pa["pairs"])
        for b in items[i + 1:]:
            pb = pr(b)
            if a[0] == b[0] or pa["kind"] != pb["kind"]:
                continue
            sb = set(pb["pairs"])
            best = None
            for flip in ((False, True) if pa["kind"] == "object" else (False,)):
                qb = {(o, s) for s, o in sb} if flip else sb
                inter = len(sa & qb)
                ov = inter / min(len(sa), len(sb)) if sa and sb else 0.0
                kb = {(w, inv ^ flip) for w, inv in keys[b]}
                same_label = (pred_key(pa["label"]), False) in kb and (pred_key(pb["label"]), flip) in keys[a]
                shared = bool(keys[a] & kb)
                da, ra = dom[a], rng[a]
                db, rb = (rng[b], dom[b]) if flip else (dom[b], rng[b])
                typed = related(da, db) and (pa["kind"] == "data" or related(ra, rb))
                if pa["bound"] and pa["bound"] == pb["bound"]:
                    score = 4.0
                elif inter >= 2 and ov >= 0.5 and (shared or typed):
                    score = 2.0 + ov + (1.0 if same_label else 0.0)
                elif shared and typed and (pa["kind"] == "object" or inter >= 1 or not (sa and sb)):
                    score = 1.0 + ov + (1.0 if same_label else 0.0)
                else:
                    continue
                if best is None or score > best[0]:
                    best = (score, flip)
            if best:
                cands.append((-best[0], pa["label"], pb["label"], a, b, best[1]))
    for _, _, _, a, b, flip in sorted(cands):
        g.union(a, b, flip)

    class_words = {pred_key(w) for c in cl.values() for w in [c["label"], *c["aliases"], *c["members"]]}
    props: list[dict[str, Any]] = []
    used: set[tuple[str, str, str]] = set()
    pgroups = sorted(g.members.values(), key=lambda ms: (-len(ms), -sum(len(pr(m)["pairs"]) for m in ms), sorted(ms)))
    for members in pgroups:
        ms = sorted(members)
        ps = [pr(m) for m in ms]
        bound_m = next((m for m in ms if pr(m)["bound"]), None)
        votes = Counter((pred_key(pr(m)["label"]), members[m]) for m in ms)
        if len(ms) < need and bound_m is None:
            report["properties_dropped"].append({"labels": sorted({p["label"] for p in ps}), "readings": len(ms),
                                                 "domain": sorted({str(dom[m]) for m in ms})})
            continue
        # Label and direction come from the wordings of all readings pooled, by the rule one reading uses on its
        # own counts (canonical_wording): among the wordings used at least half as often as the most used one,
        # the shortest. Three pooled samples move that choice far less than a vote between three single choices.
        forms: dict[tuple[str, bool], Counter] = defaultdict(Counter)
        sentence: Counter = Counter()  # uses outside table headers: a sentence wording names a property better than a column
        for m in ms:
            for mm, fc in pr(m)["forms"].items():
                base = mm.split("#")[0]
                kf = (base.split("@")[0], pr(m)["flip"][mm] ^ members[m])
                forms[kf].update(fc)
                if "@" not in base:
                    sentence[kf] += sum(fc.values())
        total = {kf: sum(fc.values()) for kf, fc in forms.items()}
        mass = Counter()
        for kf, n in total.items():
            mass[kf[1]] += n
        way = mass[True] > mass[False]  # the direction most of the pooled uses read in
        worded = [kf for kf in total if sentence[kf] >= 2 and kf[1] == way] or [kf for kf in total if kf[1] == way] or list(total)
        worded = [kf for kf in worded if kf[0] not in class_words] or worded  # a class name is a column header, not a relation
        top = max(total[kf] for kf in worded)
        order = sorted((kf for kf in worded if 2 * total[kf] >= top), key=lambda kf: (len(kf[0].split()), len(kf[0]), kf))
        order += sorted((kf for kf in total if kf not in order), key=lambda kf: (-total[kf], kf))
        chosen = None
        for kf in order:
            fl = {m: members[m] ^ kf[1] for m in ms}
            sd, so = Counter(), Counter()
            for m in ms:
                cs, co = (pr(m)["sig_o"], pr(m)["sig_s"]) if fl[m] else (pr(m)["sig_s"], pr(m)["sig_o"])
                for c_, n in cs.items():
                    if to_group(m[0], c_):
                        sd[to_group(m[0], c_)] += n
                for c_, n in co.items():
                    if to_group(m[0], c_):
                        so[to_group(m[0], c_)] += n
            d = lca(sd)
            r = lca(so) if ps[0]["kind"] == "object" else None
            if not d or (ps[0]["kind"] == "object" and not r):
                continue
            label = wording(forms[kf])
            sig = (ps[0]["kind"], d, norm_label(label))
            if sig in used:
                continue
            chosen = (kf, fl, d, r, label)
            used.add(sig)
            break
        if chosen is None:
            report["properties_dropped"].append({"labels": sorted({p["label"] for p in ps}), "readings": len(ms), "why": "no typed label free"})
            continue
        kf, fl, d, r, label = chosen
        lead = dict(pr(next((m for m in ms if not fl[m]), ms[0])))
        lead["label"] = label
        dv = Counter((rng[m] if fl[m] else dom[m]) for m in ms)
        rv = Counter((dom[m] if fl[m] else rng[m]) for m in ms)
        if len(votes) > 1 or len(dv) > 1 or len(rv) > 1:
            report["label_votes"].append({"kind": "property", "chosen": label, "domain_chosen": d, "range_chosen": r,
                                          "labels": {f"{'~' if f else ''}{w}": n for (w, f), n in votes.items()},
                                          "pooled": {f"{'~' if f else ''}{w}": n for (w, f), n in sorted(total.items(), key=lambda kv: -kv[1])[:6]},
                                          "types": [dict(sd), dict(so)],
                                          "domain": {str(k_): n for k_, n in dv.items()}, "range": {str(k_): n for k_, n in rv.items()}})
        pairs: dict[tuple[str, str], set[str]] = defaultdict(set)
        pair_votes: Counter = Counter()
        for m in ms:
            for (s, o), docs in pr(m)["pairs"].items():
                key = (o, s) if fl[m] else (s, o)
                pairs[key] |= docs
                pair_votes[key] += 1
        seen_alias: set[tuple[str, bool]] = {(pred_key(lead["label"]), False)}
        aliases = []
        for m in ms:
            for a in [pr(m)["label"], *pr(m)["aliases"]]:
                inv = a.startswith("~") ^ fl[m]
                ak = (pred_key(a.lstrip("~")), inv)
                if ak[0] and ak not in seen_alias:
                    seen_alias.add(ak)
                    aliases.append(("~" if inv else "") + a.lstrip("~"))
        out = {"kind": lead["kind"], "label": lead["label"], "aliases": sorted(aliases), "pairs": pairs, "pair_votes": pair_votes,
               "docs": set().union(*(p["docs"] for p in ps)), "ev": lead["ev"], "definition": lead["definition"],
               "domain": d, "range": r, "readings": len(ms),
               "cardinality": "one" if sum(1 for p in ps if p["cardinality"] == "one") >= max(need, len(ms) // 2 + 1) else "many",
               "bound": pr(bound_m)["bound"] if bound_m else None,
               "bound_inv": (pr(bound_m)["bound_inv"] ^ fl[bound_m]) if bound_m else False}
        if lead["kind"] == "data":
            dts: Counter = Counter()
            for p in ps:
                dts += p["dtypes"]
            dt = sorted(dts, key=lambda x: (-dts[x], x))[0] if dts else "string"
            agreed = [k_ for k_, n in pair_votes.items() if n >= min(need, len(ms))]  # values a majority of readings saw
            vals = [v for _, v in agreed]
            distinct = sorted(set(vals))
            out["enum_values"] = []
            if dt in ("string", "enum") and vals and len(distinct) <= 8 and len(vals) >= 2 * len(distinct):
                dt, out["enum_values"] = "enum", distinct
            elif dt == "enum":
                dt = "string"
            out["datatype"] = dt
            out["is_key"] = sum(1 for p in ps if p.get("is_key")) >= max(need, len(ms) // 2 + 1)
        props.append(out)

    # A table column read as a literal in some readings and as an entity in others gives two properties for one
    # relation ("plan" as text beside "subscribes to" a plan). The literal one is folded into the relation.
    from .extraction import name_key

    absorbed: set[int] = set()
    for i, dp in enumerate(props):
        if dp["kind"] != "data" or dp["datatype"] not in ("string", "enum") or dp["bound"]:
            continue
        named = {(s_, name_key(str(v))) for s_, v in dp["pairs"]}
        best = None
        for op_ in props:
            if op_["kind"] != "object" or not related(dp["domain"], op_["domain"]):
                continue
            inter = len(named & set(op_["pairs"]))
            if inter >= 2 and 2 * inter >= len(named) and (best is None or inter > best[0]):
                best = (inter, op_)
        if best:
            have = {pred_key(a.lstrip("~")) for a in [best[1]["label"], *best[1]["aliases"]]}
            best[1]["aliases"] = sorted(best[1]["aliases"] + [a for a in [dp["label"], *dp["aliases"]]
                                                               if not a.startswith("~") and pred_key(a) not in have])
            report["properties_dropped"].append({"labels": [dp["label"]], "readings": dp["readings"], "why": f"same pairs as relation {best[1]['label']!r}"})
            absorbed.add(i)
    props = [p for i, p in enumerate(props) if i not in absorbed]

    surface: dict[str, Counter] = defaultdict(Counter)
    for d_ in views:
        for e, c in d_.surface.items():
            surface[e].update(c)
    report["classes"] = {w: c["readings"] for w, c in sorted(cl.items())}
    report["properties"] = [{"label": p["label"], "domain": p["domain"], "range": p["range"] or p.get("datatype"), "readings": p["readings"]}
                            for p in props]
    return {"cl": cl, "parent": parent, "props": props, "surface": surface, "report": report}
