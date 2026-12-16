"""DialogRE (Yu et al., ACL 2020): relation extraction from multi-party dialogue, 36 relation types.

Licence: "intended for non-commercial research purpose only" (license.txt in the dataset repository). The data
is downloaded for evaluation and never redistributed here.

Protocol. The standard setting gives the argument pairs of each dialogue and asks for the relations that hold
for each pair (micro F1 over the 36 relations, "unanswerable" pairs count only through false positives).
Two settings are scored with that same metric:
- standard: the pipeline is told which arguments matter (targeted extraction), as every published system is;
- end_to_end: the pipeline reads the dialogue with the schema only, and its triples are projected on the pairs.
"""
from __future__ import annotations

import json
from typing import Any

from .common import Doc, Pred, Schema, close_inverses, fetch, names_match, prf_counts, stable_sample

URL = "https://raw.githubusercontent.com/nlpdata/dialogre/master/data_v2/en/data/{split}.json"
LICENSE = "non-commercial research only"
P, O, G, T = "person", "organization", "place", "thing"

# id: (label, definition, domain, range, literal object allowed, inverse_of, symmetric)
REL: dict[str, tuple[str, str, str, str, bool, str | None, bool]] = {
    "per:positive_impression": ("has positive impression of", "The person likes, admires or praises the other person, place, organization or thing.", P, T, True, None, False),
    "per:negative_impression": ("has negative impression of", "The person dislikes, criticises or is annoyed by the other person, place or thing.", P, T, True, None, False),
    "per:acquaintance": ("acquaintance of", "The two people know each other without being friends or family.", P, P, False, None, True),
    "per:alumni": ("schoolmate of", "The two people went to the same school or college.", P, P, False, None, True),
    "per:boss": ("boss is", "The second person is the boss or manager of the first person.", P, P, False, "per:subordinate", False),
    "per:subordinate": ("subordinate is", "The second person works under the first person.", P, P, False, "per:boss", False),
    "per:client": ("client is", "The second person is a client or customer of the first person.", P, P, False, None, False),
    "per:dates": ("went on a date with", "The two people went on a date (without being a couple).", P, P, False, None, True),
    "per:friends": ("friend of", "The two people are friends.", P, P, False, None, True),
    "per:girl/boyfriend": ("girlfriend or boyfriend of", "The two people are or were a romantic couple, not married.", P, P, False, None, True),
    "per:neighbor": ("neighbor of", "The two people live next to each other.", P, P, False, None, True),
    "per:roommate": ("roommate of", "The two people share or shared a flat or room.", P, P, False, None, True),
    "per:children": ("child is", "The second person is a son or daughter of the first person.", P, P, False, "per:parents", False),
    "per:other_family": ("other family member of", "The two people are relatives other than parent, child, sibling or spouse (cousin, aunt, grandparent, in-law).", P, P, False, None, True),
    "per:parents": ("parent is", "The second person is the mother or father of the first person.", P, P, False, "per:children", False),
    "per:siblings": ("sibling of", "The two people are brothers or sisters.", P, P, False, None, True),
    "per:spouse": ("spouse of", "The two people are or were married to each other.", P, P, False, None, True),
    "per:place_of_residence": ("lives in", "The person lives or lived in the place.", P, G, False, "gpe:residents_of_place", False),
    "per:visited_place": ("visited", "The person has been to or is at the place.", P, G, False, "gpe:visitors_of_place", False),
    "gpe:residents_of_place": ("has resident", "The person lives or lived in the place (place first).", G, P, False, "per:place_of_residence", False),
    "gpe:visitors_of_place": ("has visitor", "The person has been to the place (place first).", G, P, False, "per:visited_place", False),
    "per:origin": ("origin", "The nationality, ethnicity or place the person comes from.", P, T, True, None, False),
    "per:employee_or_member_of": ("employee or member of", "The person works for or belongs to the organization.", P, O, False, "org:employees_or_members", False),
    "org:employees_or_members": ("has employee or member", "The person works for or belongs to the organization (organization first).", O, P, False, "per:employee_or_member_of", False),
    "per:schools_attended": ("attended school", "The person studies or studied at the school or university.", P, O, False, "org:students", False),
    "org:students": ("has student", "The person studies or studied at the school (school first).", O, P, False, "per:schools_attended", False),
    "per:works": ("created work", "A work the person made, wrote, performed in or produced (a song, book, film, play, show).", P, T, True, None, False),
    "per:age": ("age", "The age of the person.", P, T, True, None, False),
    "per:date_of_birth": ("date of birth", "The birthday or birth date of the person.", P, T, True, None, False),
    "per:major": ("major", "The subject the person studies or studied at college.", P, T, True, None, False),
    "per:place_of_work": ("place of work", "The place or business where the person works (a cafe, a hospital, a museum).", P, T, True, None, False),
    "per:title": ("title", "A job title, profession, role or form of address the person holds or is called by (doctor, waitress, Mr., boss, actor).", P, T, True, None, False),
    "per:alternate_names": ("also called", "Another name, nickname, pet name or the real name of the same person. A speaker label such as 'Speaker 2' and the name that speaker goes by are alternate names of each other.", P, T, True, None, True),
    "per:pet": ("pet is", "The second argument is a pet animal of the person.", P, T, True, None, False),
    "gpe:births_in_place": ("birthplace of", "The person was born in the place (place first).", G, P, False, "per:place_of_birth", False),
    "per:place_of_birth": ("born in", "The person was born in the place.", P, G, False, "gpe:births_in_place", False),
}


def schema() -> Schema:
    classes = [{"id": T, "label": "thing", "definition": "Anything that can be an argument: a name, a title, a value, an object."},
               {"id": P, "label": "person", "definition": "A person, including a speaker of the dialogue.", "parent": T},
               {"id": O, "label": "organization", "definition": "A company, school, team or other organization.", "parent": T},
               {"id": G, "label": "place", "definition": "A city, country, region or other geopolitical place.", "parent": T}]
    rels = [{"id": k, "label": v[0], "definition": v[1], "domain": v[2], "range": v[3], "literal": v[4], "inverse_of": v[5], "symmetric": v[6]}
            for k, v in REL.items()]
    return Schema(classes, rels, T)


def load(split: str, n: int | None = None, seed: int = 13, focus: bool = True) -> tuple[list[Doc], dict[str, list[dict[str, Any]]]]:
    data = json.loads(fetch(f"dialogre/v2_{split}.json", URL.format(split=split)).read_text(encoding="utf-8"))
    items = [(f"dialogre-{split}-{i}", d) for i, d in enumerate(data)]
    docs, gold = [], {}
    for did, (turns, inst) in stable_sample(items, n, seed, lambda x: x[0]):
        tt = [{"speaker": t.split(":", 1)[0].strip(), "text": t.split(":", 1)[1].strip()} if ":" in t[:40] else {"speaker": "Unknown", "text": t}
              for t in turns]
        args = sorted({a for i in inst for a in (i["x"], i["y"])})
        docs.append(Doc(did, "transcript", turns=tt, focus=args if focus else [], focus_pairs=[[i["x"], i["y"]] for i in inst] if focus else []))
        gold[did] = [{"x": i["x"], "y": i["y"], "r": sorted(set(i["r"]) - {"unanswerable"})} for i in inst]
    return docs, gold


def _identity_closure(ps: list[Pred]) -> list[Pred]:
    """An "also called" fact says two names are one person, so every other fact about one name holds for the
    other (what entity resolution does with an alias). Names are merged only through those facts."""
    from .common import nk

    root: dict[str, str] = {}

    def find(x: str) -> str:
        while root.setdefault(x, x) != x:
            x = root[x]
        return x

    for p in ps:
        if p.p == "per:alternate_names":
            for a in p.s:
                for b in p.o:
                    if nk(a) and nk(b):
                        root[find(nk(a))] = find(nk(b))
    group: dict[str, set[str]] = {}
    for k in list(root):
        group.setdefault(find(k), set()).add(k)

    def widen(names: list[str]) -> list[str]:
        out = set(names)
        for n in names:
            if nk(n) in root:
                out |= group[find(nk(n))]
        return sorted(out)

    return [Pred(widen(p.s), p.p, widen(p.o), p.status, p.confidence, p.state, p.quote, p.context) for p in ps]


def score(preds: dict[str, list[Pred]], gold: dict[str, list[dict[str, Any]]], min_conf: float = 0.0) -> dict[str, Any]:
    """Standard DialogRE scoring over the given argument pairs."""
    sch = schema()
    counts, per_rel, errors = [], {}, []
    for did, pairs in gold.items():
        ps = [p for p in close_inverses(preds.get(did, []), sch) if p.status == "asserted" and p.confidence >= min_conf]
        ps = _identity_closure(ps)
        tp = npred = ngold = 0
        for g in pairs:
            got = {p.p for p in ps if names_match(p.s, [g["x"]]) and names_match(p.o, [g["y"]])}
            want = set(g["r"])
            tp, npred, ngold = tp + len(got & want), npred + len(got), ngold + len(want)
            for r in got | want:
                c = per_rel.setdefault(r, [0, 0, 0])
                c[0] += r in got and r in want
                c[1] += r in got
                c[2] += r in want
            if got != want and len(errors) < 60:
                errors.append({"doc": did, "x": g["x"], "y": g["y"], "gold": sorted(want), "pred": sorted(got)})
        counts.append((tp, npred, ngold))
    out = prf_counts(counts)
    from ..metrics import prf

    out["per_relation"] = {r: prf(*c) for r, c in sorted(per_rel.items())}
    out["errors_sample"] = errors
    return out
