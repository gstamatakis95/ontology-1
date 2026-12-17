"""TBox model and the typed, invertible operations that are folded into an ontology version.

The ontology is never mutated directly. Every change is an op dict appended to the
log; `fold(ops)` rebuilds any version. Ops authored by an agent may not modify an
element that a human has locked.
"""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

from .text import norm_label

DATATYPES = ("string", "number", "integer", "date", "money", "enum", "boolean")
MAJOR_OPS = {"merge", "split", "deprecate", "set_domain_range"}
MINOR_OPS = {"add_class", "add_property", "set_parent", "set_cardinality", "set_disjoint", "set_key"}
# ops an agent may not apply to a locked element (keyed by the field naming that element)
GUARDED = {"rename": "target", "set_definition": "target", "set_parent": "target", "merge": "source",
           "split": "source", "deprecate": "target", "set_domain_range": "target",
           "set_cardinality": "target", "remove_alias": "target", "unlock": "target", "set_validity": "target"}


class OpError(ValueError):
    def __init__(self, code: str, msg: str):
        super().__init__(f"{code}: {msg}")
        self.code = code


@dataclass
class ClassDef:
    id: str
    label: str
    definition: str = ""
    aliases: list[str] = field(default_factory=list)
    parent: str | None = None
    status: str = "accepted"  # accepted | deprecated
    origin: str = "agent"  # agent | human | seed
    locked: bool = False
    disjoint_with: list[str] = field(default_factory=list)
    key: str | None = None  # data property id whose value identifies an instance
    examples: list[str] = field(default_factory=list)
    merged_into: str | None = None
    valid_from: str | None = None  # when the concept starts to apply in the world (None = always has)
    valid_to: str | None = None  # when it stops applying (None = still does)


@dataclass
class PropertyDef:
    id: str
    kind: str  # object | data
    label: str
    domain: str
    range: str  # class id for object properties, datatype for data properties
    definition: str = ""
    aliases: list[str] = field(default_factory=list)
    cardinality: str = "many"  # one | many
    inverse: str | None = None
    enum_values: list[str] = field(default_factory=list)
    unit: str | None = None
    status: str = "accepted"
    origin: str = "agent"
    locked: bool = False
    merged_into: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None


class Ontology:
    def __init__(self) -> None:
        self.classes: dict[str, ClassDef] = {}
        self.properties: dict[str, PropertyDef] = {}
        self.version: tuple[int, int, int] = (0, 0, 0)
        self.seq: int = 0

    # ---- structure helpers -------------------------------------------------
    def copy(self) -> "Ontology":
        return copy.deepcopy(self)

    @property
    def version_str(self) -> str:
        return ".".join(map(str, self.version))

    def active_classes(self) -> list[ClassDef]:
        return sorted((c for c in self.classes.values() if c.status == "accepted"), key=lambda c: c.label)

    def active_properties(self, kind: str | None = None) -> list[PropertyDef]:
        return sorted((p for p in self.properties.values()
                       if p.status == "accepted" and (kind is None or p.kind == kind)), key=lambda p: p.label)

    def get(self, eid: str) -> ClassDef | PropertyDef | None:
        return self.classes.get(eid) or self.properties.get(eid)

    def resolve(self, cid: str | None) -> str | None:
        """Follow merge redirects to the surviving element id."""
        seen = set()
        while cid and cid not in seen:
            seen.add(cid)
            el = self.get(cid)
            if el is None or not el.merged_into:
                return cid
            cid = el.merged_into
        return cid

    def ancestors(self, cid: str) -> list[str]:
        out, seen = [], {cid}
        cur = self.classes.get(cid)
        while cur and cur.parent and cur.parent not in seen:
            out.append(cur.parent)
            seen.add(cur.parent)
            cur = self.classes.get(cur.parent)
        return out

    def children(self, cid: str) -> list[str]:
        return [c.id for c in self.active_classes() if c.parent == cid]

    def descendants(self, cid: str) -> list[str]:
        out, stack = [], [cid]
        while stack:
            for ch in self.children(stack.pop()):
                if ch not in out:
                    out.append(ch)
                    stack.append(ch)
        return out

    def is_a(self, cid: str | None, ancestor: str | None) -> bool:
        return bool(cid and ancestor) and (cid == ancestor or ancestor in self.ancestors(cid))

    def depth(self, cid: str) -> int:
        return len(self.ancestors(cid))

    def lca(self, cids: Iterable[str]) -> str | None:
        cids = [c for c in cids if c in self.classes]
        if not cids:
            return None
        chains = [[c] + self.ancestors(c) for c in cids]
        for cand in chains[0]:
            if all(cand in ch for ch in chains[1:]):
                return cand
        return None

    def find_class(self, label: str) -> ClassDef | None:
        n = norm_label(label)
        for c in self.active_classes():
            if norm_label(c.label) == n:
                return c
        for c in self.active_classes():
            if any(norm_label(a) == n for a in c.aliases):
                return c
        return None

    def find_property(self, label: str, kind: str | None = None) -> PropertyDef | None:
        n = norm_label(label)
        for p in self.active_properties(kind):
            if norm_label(p.label) == n:
                return p
        for p in self.active_properties(kind):
            if any(norm_label(a) == n for a in p.aliases):
                return p
        return None

    def to_dict(self) -> dict[str, Any]:
        return {"version": self.version_str, "seq": self.seq,
                "classes": [asdict(c) for c in sorted(self.classes.values(), key=lambda c: c.label)],
                "properties": [asdict(p) for p in sorted(self.properties.values(), key=lambda p: p.label)]}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Ontology":
        o = cls()
        o.version = tuple(int(x) for x in d.get("version", "0.0.0").split("."))  # type: ignore[assignment]
        o.seq = d.get("seq", 0)
        for c in d.get("classes", []):
            o.classes[c["id"]] = ClassDef(**c)
        for p in d.get("properties", []):
            o.properties[p["id"]] = PropertyDef(**p)
        return o


# ---- operations ---------------------------------------------------------------

def touched(op: dict[str, Any]) -> list[str]:
    """Element ids an op reads or writes; used for conflict and lock checks."""
    keys = ("target", "source", "a", "b", "id", "parent", "domain")
    ids = [op[k] for k in keys if isinstance(op.get(k), str)]
    if op.get("op") in ("add_property", "set_domain_range") and op.get("kind", "object") == "object":
        if isinstance(op.get("range"), str):
            ids.append(op["range"])
    return ids


def bump_level(ops: Iterable[dict[str, Any]]) -> str:
    kinds = {o["op"] for o in ops}
    if kinds & MAJOR_OPS:
        return "major"
    if kinds & MINOR_OPS:
        return "minor"
    return "patch"


def bump(version: tuple[int, int, int], level: str) -> tuple[int, int, int]:
    ma, mi, pa = version
    return {"major": (ma + 1, 0, 0), "minor": (ma, mi + 1, 0), "patch": (ma, mi, pa + 1)}[level]


def _need(o: Ontology, eid: str | None, kind: str = "any", active: bool = True):
    el = o.classes.get(eid or "") if kind in ("class", "any") else None
    if el is None and kind in ("property", "any"):
        el = o.properties.get(eid or "")
    if el is None:
        raise OpError("missing", f"unknown {kind} {eid!r}")
    if active and el.status != "accepted":
        raise OpError("inactive", f"{eid} is {el.status}")
    return el


def _dup_label(o: Ontology, label: str, kind: str, skip: str | None = None) -> None:
    n = norm_label(label)
    pool = o.active_classes() if kind == "class" else o.active_properties()
    for el in pool:
        if el.id != skip and norm_label(el.label) == n:
            raise OpError("duplicate", f"label {label!r} already used by {el.id}")


def apply_op(o: Ontology, op: dict[str, Any], author: str = "agent") -> dict[str, Any]:
    """Apply one op in place and return its inverse (a `_restore` op).

    `author` is 'agent', 'human' or 'seed'. Agents cannot modify locked elements.
    """
    kind = op["op"]
    if author == "agent" and kind in GUARDED:
        el = o.get(op.get(GUARDED[kind], ""))
        if el is not None and el.locked:
            raise OpError("locked", f"{el.id} ({el.label}) is locked by a human")
    snap_ids = [i for i in touched(op) if o.get(i) is not None]
    if kind in ("merge", "split", "deprecate"):
        src = op.get("source") or op.get("target")
        snap_ids += [c.id for c in o.classes.values() if c.parent == src or src in c.disjoint_with]
        snap_ids += [p.id for p in o.properties.values() if src in (p.domain, p.range, p.inverse)]
    before = {i: copy.deepcopy(o.get(i)) for i in dict.fromkeys(snap_ids)}
    added: list[str] = []
    human = author == "human"

    if kind == "add_class":
        if op["id"] in o.classes or op["id"] in o.properties:
            raise OpError("duplicate", f"id {op['id']} exists")
        _dup_label(o, op["label"], "class")
        if op.get("parent"):
            _need(o, op["parent"], "class")
        o.classes[op["id"]] = ClassDef(id=op["id"], label=op["label"], definition=op.get("definition", ""),
                                       aliases=list(op.get("aliases", [])), parent=op.get("parent"),
                                       origin=author, locked=human, examples=list(op.get("examples", [])),
                                       valid_from=op.get("valid_from"), valid_to=op.get("valid_to"))
        added.append(op["id"])
    elif kind == "add_property":
        if op["id"] in o.classes or op["id"] in o.properties:
            raise OpError("duplicate", f"id {op['id']} exists")
        pk = op.get("kind", "object")
        _need(o, op["domain"], "class")
        if pk == "object":
            _need(o, op["range"], "class")
        elif op["range"] not in DATATYPES:
            raise OpError("datatype", f"unknown datatype {op['range']!r}")
        for p in o.active_properties():
            if norm_label(p.label) == norm_label(op["label"]) and p.domain == op["domain"] and p.kind == pk:
                raise OpError("duplicate", f"property {op['label']!r} already on {op['domain']}")
        o.properties[op["id"]] = PropertyDef(
            id=op["id"], kind=pk, label=op["label"], domain=op["domain"], range=op["range"],
            definition=op.get("definition", ""), aliases=list(op.get("aliases", [])),
            cardinality=op.get("cardinality", "many"), inverse=op.get("inverse"),
            enum_values=list(op.get("enum_values", [])), unit=op.get("unit"), origin=author, locked=human,
            valid_from=op.get("valid_from"), valid_to=op.get("valid_to"))
        added.append(op["id"])
    elif kind == "rename":
        el = _need(o, op["target"])
        if isinstance(el, ClassDef):
            _dup_label(o, op["label"], "class", skip=el.id)
        if norm_label(el.label) != norm_label(op["label"]) and el.label not in el.aliases:
            el.aliases.append(el.label)
        el.label = op["label"]
        el.aliases = [a for a in el.aliases if norm_label(a) != norm_label(el.label)]
    elif kind == "set_definition":
        _need(o, op["target"]).definition = op["definition"]
    elif kind == "add_alias":
        el = _need(o, op["target"])
        if all(norm_label(a) != norm_label(op["alias"]) for a in el.aliases + [el.label]):
            el.aliases.append(op["alias"])
    elif kind == "remove_alias":
        el = _need(o, op["target"])
        el.aliases = [a for a in el.aliases if norm_label(a) != norm_label(op["alias"])]
    elif kind == "set_parent":
        el = _need(o, op["target"], "class")
        if op.get("parent"):
            _need(o, op["parent"], "class")
            if op["parent"] == el.id or el.id in o.ancestors(op["parent"]):
                raise OpError("cycle", f"{op['parent']} is {el.id} or one of its descendants")
        el.parent = op.get("parent")
    elif kind == "merge":
        src, dst = _need(o, op["source"]), _need(o, op["target"])
        if type(src) is not type(dst) or src.id == dst.id:
            raise OpError("invalid", "merge needs two distinct elements of the same kind")
        for a in [src.label] + src.aliases:
            if all(norm_label(a) != norm_label(x) for x in dst.aliases + [dst.label]):
                dst.aliases.append(a)
        src.status, src.merged_into = "deprecated", dst.id
        if isinstance(src, ClassDef):
            if src.id in o.ancestors(dst.id):  # merging an ancestor into its descendant
                dst.parent = src.parent
            for c in o.classes.values():
                if c.parent == src.id and c.id != dst.id:
                    c.parent = dst.id
                c.disjoint_with = [dst.id if d == src.id else d for d in c.disjoint_with if not (d == src.id and c.id == dst.id)]
            for p in o.properties.values():
                if p.domain == src.id:
                    p.domain = dst.id
                if p.kind == "object" and p.range == src.id:
                    p.range = dst.id
        else:
            for p in o.properties.values():
                if p.inverse == src.id:
                    p.inverse = dst.id
    elif kind == "split":
        src = _need(o, op["source"], "class")
        parts = op["into"]
        if len(parts) < 2:
            raise OpError("invalid", "split needs at least two parts")
        keep = bool(op.get("keep_source"))
        for part in parts:
            if part["id"] in o.classes:
                raise OpError("duplicate", f"id {part['id']} exists")
            _dup_label(o, part["label"], "class")
            o.classes[part["id"]] = ClassDef(id=part["id"], label=part["label"], definition=part.get("definition", ""),
                                             parent=src.id if keep else src.parent, origin=author, locked=human)
            added.append(part["id"])
        if not keep:
            src.status = "deprecated"
            for c in o.classes.values():
                if c.parent == src.id:
                    c.parent = parts[0]["id"]
            fallback = src.parent
            for p in o.properties.values():
                if p.status != "accepted":
                    continue
                if p.domain == src.id or (p.kind == "object" and p.range == src.id):
                    if fallback is None:
                        raise OpError("invalid", f"property {p.label} references root class {src.label}; "
                                                 "use keep_source or re-point it first")
                    p.domain = fallback if p.domain == src.id else p.domain
                    p.range = fallback if (p.kind == "object" and p.range == src.id) else p.range
    elif kind == "deprecate":
        el = _need(o, op["target"])
        if isinstance(el, ClassDef):
            users = [p.label for p in o.active_properties()
                     if p.domain == el.id or (p.kind == "object" and p.range == el.id)]
            if users:
                raise OpError("in_use", f"class {el.label} is used by properties {users}")
            for c in o.classes.values():
                if c.parent == el.id:
                    c.parent = el.parent
        el.status = "deprecated"
        if op.get("effective"):  # retired in the world from this date; without it the element is a mistake taken back
            el.valid_to = op["effective"]
    elif kind == "set_validity":
        el = _need(o, op["target"], active=False)
        vf, vt = op.get("valid_from", el.valid_from), op.get("valid_to", el.valid_to)
        if vf and vt and vf > vt:
            raise OpError("invalid", "valid_from is after valid_to")
        el.valid_from, el.valid_to = vf or None, vt or None
    elif kind == "set_domain_range":
        p = _need(o, op["target"], "property")
        if op.get("domain"):
            _need(o, op["domain"], "class")
            p.domain = op["domain"]
        if op.get("range"):
            if p.kind == "object":
                _need(o, op["range"], "class")
            elif op["range"] not in DATATYPES:
                raise OpError("datatype", f"unknown datatype {op['range']!r}")
            p.range = op["range"]
        if "enum_values" in op:
            p.enum_values = list(op["enum_values"])
    elif kind == "set_cardinality":
        if op["cardinality"] not in ("one", "many"):
            raise OpError("invalid", "cardinality must be one or many")
        _need(o, op["target"], "property").cardinality = op["cardinality"]
    elif kind == "set_disjoint":
        a, b = _need(o, op["a"], "class"), _need(o, op["b"], "class")
        if op.get("value", True):
            if o.is_a(a.id, b.id) or o.is_a(b.id, a.id):
                raise OpError("invalid", "a class cannot be disjoint with its own ancestor")
            a.disjoint_with = sorted(set(a.disjoint_with) | {b.id})
            b.disjoint_with = sorted(set(b.disjoint_with) | {a.id})
        else:
            a.disjoint_with = [x for x in a.disjoint_with if x != b.id]
            b.disjoint_with = [x for x in b.disjoint_with if x != a.id]
    elif kind == "set_key":
        c = _need(o, op["target"], "class")
        if op.get("property"):
            p = _need(o, op["property"], "property")
            if p.kind != "data":
                raise OpError("invalid", "a key must be a data property")
        c.key = op.get("property")
    elif kind == "lock":
        _need(o, op["target"], active=False).locked = True
    elif kind == "unlock":
        _need(o, op["target"], active=False).locked = False
    elif kind == "_restore":
        for eid in op.get("remove", []):
            o.classes.pop(eid, None)
            o.properties.pop(eid, None)
        for d in op.get("elements", []):
            if "kind" in d:
                o.properties[d["id"]] = PropertyDef(**d)
            else:
                o.classes[d["id"]] = ClassDef(**d)
        return {"op": "_noop"}
    elif kind == "_noop":
        return {"op": "_noop"}
    else:
        raise OpError("unknown_op", kind)

    if human and kind not in ("lock", "unlock"):
        for i in touched(op):
            el = o.get(i)
            if el is not None and i in (op.get("target"), op.get("id"), op.get("source")):
                el.locked = True
        for i in added:
            o.get(i).locked = True  # type: ignore[union-attr]
    return {"op": "_restore", "elements": [asdict(v) for v in before.values() if v is not None], "remove": added}


def fold(ops: Iterable[tuple[dict[str, Any], str]]) -> Ontology:
    """Rebuild an ontology from (op, author) pairs. Version bumps are applied by the store."""
    o = Ontology()
    for op, author in ops:
        apply_op(o, op, author)
    return o


def diff(a: Ontology, b: Ontology) -> dict[str, list[dict[str, Any]]]:
    """Element-level diff between two versions."""
    out: dict[str, list[dict[str, Any]]] = {"added": [], "removed": [], "changed": []}
    da = {**{k: asdict(v) for k, v in a.classes.items()}, **{k: asdict(v) for k, v in a.properties.items()}}
    db = {**{k: asdict(v) for k, v in b.classes.items()}, **{k: asdict(v) for k, v in b.properties.items()}}
    for k, v in db.items():
        if k not in da:
            out["added"].append(v)
        elif da[k] != v:
            fields = {f: {"from": da[k][f], "to": v[f]} for f in v if da[k].get(f) != v[f]}
            out["removed" if v["status"] == "deprecated" and da[k]["status"] == "accepted" else "changed"].append(
                {"id": k, "label": v["label"], "fields": fields})
    return out
