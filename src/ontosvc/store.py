"""Persistence. Postgres in production, SQLite for tests and the eval harness.

The TBox is event-sourced: `oplog` is append-only and the ontology at any version is
the fold of its ops. ABox rows are current-state tables, with every mutation also
written to the same log (layer='abox') for audit and replay.
"""
from __future__ import annotations

import datetime as dt
import threading
from typing import Any, Iterable

import sqlalchemy as sa

from .ontology import Ontology, OpError, apply_op, bump, bump_level
from .text import new_id, norm_name

md = sa.MetaData()
J = sa.JSON


def _t(name: str, *cols: sa.Column) -> sa.Table:
    return sa.Table(name, md, *cols)


def _id() -> sa.Column:
    return sa.Column("id", sa.String(40), primary_key=True)


documents = _t("documents", _id(), sa.Column("tenant", sa.String(40), default="default"),
               sa.Column("source_type", sa.String(20)), sa.Column("source_ref", sa.String(400), index=True),
               sa.Column("title", sa.String(400)), sa.Column("revision", sa.Integer, default=1),
               sa.Column("body", sa.Text), sa.Column("meta", J), sa.Column("status", sa.String(20), default="chunked"),
               sa.Column("created_at", sa.String(40)), sa.UniqueConstraint("source_ref", "revision"))
segments = _t("segments", _id(), sa.Column("doc_id", sa.String(40), index=True), sa.Column("idx", sa.Integer),
              sa.Column("start", sa.Integer), sa.Column("end", sa.Integer), sa.Column("kind", sa.String(20)),
              sa.Column("speaker", sa.String(200)), sa.Column("role", sa.String(40)),
              sa.Column("heading", sa.String(400)), sa.Column("t_start", sa.String(40)), sa.Column("meta", J))
chunks = _t("chunks", _id(), sa.Column("doc_id", sa.String(40), index=True), sa.Column("idx", sa.Integer),
            sa.Column("start", sa.Integer), sa.Column("end", sa.Integer), sa.Column("text", sa.Text))
pii_map = _t("pii_map", _id(), sa.Column("doc_id", sa.String(40), index=True), sa.Column("token", sa.String(80)),
             sa.Column("original", sa.Text), sa.Column("kind", sa.String(40)))
oplog = _t("oplog", sa.Column("seq", sa.Integer, primary_key=True, autoincrement=True),
           sa.Column("layer", sa.String(8), index=True), sa.Column("changeset_id", sa.String(40), index=True),
           sa.Column("op", J), sa.Column("inverse", J), sa.Column("author_kind", sa.String(10)),
           sa.Column("author", sa.String(200)), sa.Column("version", sa.String(30)), sa.Column("created_at", sa.String(40)))
change_sets = _t("change_sets", _id(), sa.Column("status", sa.String(20), index=True), sa.Column("kind", sa.String(20)),
                 sa.Column("author", sa.String(200)), sa.Column("base_version", sa.String(30)),
                 sa.Column("version_after", sa.String(30)), sa.Column("rationale", sa.Text),
                 sa.Column("run_id", sa.String(40)), sa.Column("stats", J),
                 sa.Column("created_at", sa.String(40)), sa.Column("decided_at", sa.String(40)))
change_ops = _t("change_ops", _id(), sa.Column("changeset_id", sa.String(40), index=True), sa.Column("idx", sa.Integer),
                sa.Column("op", J), sa.Column("status", sa.String(20)), sa.Column("confidence", sa.Float),
                sa.Column("support", sa.Integer), sa.Column("evidence", J), sa.Column("reason", sa.String(60)),
                sa.Column("note", sa.Text))
entities = _t("entities", _id(), sa.Column("class_id", sa.String(40), index=True), sa.Column("name", sa.String(400)),
              sa.Column("norm", sa.String(400), index=True), sa.Column("aliases", J),
              sa.Column("status", sa.String(20), default="active"), sa.Column("merged_into", sa.String(40)),
              sa.Column("origin", sa.String(10)), sa.Column("locked", sa.Boolean, default=False),
              sa.Column("ontology_version", sa.String(30)), sa.Column("created_at", sa.String(40)))
mentions = _t("mentions", _id(), sa.Column("doc_id", sa.String(40), index=True), sa.Column("start", sa.Integer),
              sa.Column("end", sa.Integer), sa.Column("text", sa.String(400)),
              sa.Column("entity_id", sa.String(40), index=True), sa.Column("class_id", sa.String(40)))
assertions = _t("assertions", _id(), sa.Column("subject_id", sa.String(40), index=True),
                sa.Column("property_id", sa.String(40), index=True), sa.Column("object_id", sa.String(40), index=True),
                sa.Column("value", J), sa.Column("value_norm", sa.String(400)),
                sa.Column("assertion_status", sa.String(20), default="asserted"),
                sa.Column("confidence", sa.Float), sa.Column("status", sa.String(20), index=True),
                sa.Column("speaker", sa.String(200)), sa.Column("valid_from", sa.String(40)),
                sa.Column("valid_to", sa.String(40)), sa.Column("ontology_version", sa.String(30)),
                sa.Column("origin", sa.String(10)), sa.Column("locked", sa.Boolean, default=False),
                sa.Column("features", J), sa.Column("run_id", sa.String(40)), sa.Column("created_at", sa.String(40)))
evidence = _t("evidence", _id(), sa.Column("target_kind", sa.String(12)), sa.Column("target_id", sa.String(40), index=True),
              sa.Column("doc_id", sa.String(40), index=True), sa.Column("revision", sa.Integer),
              sa.Column("start", sa.Integer), sa.Column("end", sa.Integer), sa.Column("quote", sa.Text),
              sa.Column("speaker", sa.String(200)), sa.Column("context", sa.Text))
review_items = _t("review_items", _id(), sa.Column("kind", sa.String(20), index=True),
                  sa.Column("target_id", sa.String(40), index=True), sa.Column("payload", J),
                  sa.Column("status", sa.String(12), index=True), sa.Column("priority", sa.Float),
                  sa.Column("confidence", sa.Float), sa.Column("reason", sa.String(60)),
                  sa.Column("decided_by", sa.String(200)), sa.Column("created_at", sa.String(40)),
                  sa.Column("decided_at", sa.String(40)))
rules = _t("rules", _id(), sa.Column("kind", sa.String(30), index=True), sa.Column("payload", J),
           sa.Column("active", sa.Boolean, default=True), sa.Column("created_by", sa.String(200)),
           sa.Column("source", sa.String(60)), sa.Column("created_at", sa.String(40)))
runs = _t("runs", _id(), sa.Column("kind", sa.String(20)), sa.Column("status", sa.String(12)),
          sa.Column("params", J), sa.Column("stats", J), sa.Column("error", sa.Text),
          sa.Column("started_at", sa.String(40)), sa.Column("finished_at", sa.String(40)))
competency_questions = _t("competency_questions", _id(), sa.Column("text", sa.Text), sa.Column("sparql", sa.Text),
                          sa.Column("expected", J), sa.Column("status", sa.String(12), default="active"))
unmapped = _t("unmapped", _id(), sa.Column("doc_id", sa.String(40)), sa.Column("kind", sa.String(12)),
              sa.Column("label", sa.String(200), index=True), sa.Column("context", sa.Text))
# Review status of anything a person can look at: facts, entities, classes, properties. One row per reviewed target;
# a target with no row is UNREVIEWED when an agent made it and REVIEWED when a person did.
review_tags = _t("review_tags", sa.Column("target_id", sa.String(40), primary_key=True), sa.Column("target_kind", sa.String(12)),
                 sa.Column("tag", sa.String(12), index=True), sa.Column("by", sa.String(200)), sa.Column("at", sa.String(40)))
TAGS = ("UNREVIEWED", "REVIEWED", "ACCEPTED", "REJECTED")
kv = _t("kv", sa.Column("key", sa.String(100), primary_key=True), sa.Column("value", J))


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


class Store:
    def __init__(self, url: str = "sqlite://"):
        kw: dict[str, Any] = {}
        if url.startswith("sqlite"):
            kw = {"connect_args": {"check_same_thread": False}}
            if url in ("sqlite://", "sqlite:///:memory:"):
                kw["poolclass"] = sa.pool.StaticPool
        self.engine = sa.create_engine(url, **kw)
        md.create_all(self.engine)
        with self.engine.begin() as cx:  # databases created before evidence carried its cited context
            if "context" not in {c["name"] for c in sa.inspect(cx).get_columns("evidence")}:
                cx.execute(sa.text("ALTER TABLE evidence ADD COLUMN context TEXT"))
        self._lock = threading.RLock()
        self._onto_cache: tuple[int, Ontology] | None = None

    # ---- generic helpers ---------------------------------------------------
    def insert(self, table: sa.Table, **row: Any) -> str:
        if "id" in table.c and "id" not in row:
            row["id"] = new_id(table.name[:3])
        if "created_at" in table.c and "created_at" not in row:
            row["created_at"] = now()
        with self.engine.begin() as c:
            c.execute(table.insert().values(**row))
        return row.get("id", "")

    def insert_many(self, table: sa.Table, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        for r in rows:
            r.setdefault("id", new_id(table.name[:3]))
            if "created_at" in table.c:
                r.setdefault("created_at", now())
        keys = set().union(*rows)
        rows = [{k: r.get(k) for k in keys} for r in rows]
        with self.engine.begin() as c:
            c.execute(table.insert(), rows)

    def rows(self, table: sa.Table, *where: Any, order: Any = None, limit: int | None = None) -> list[dict[str, Any]]:
        q = sa.select(table)
        for w in where:
            q = q.where(w)
        if order is not None:
            q = q.order_by(*(order if isinstance(order, (list, tuple)) else [order]))
        if limit:
            q = q.limit(limit)
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    def get(self, table: sa.Table, id_: str) -> dict[str, Any] | None:
        r = self.rows(table, table.c.id == id_)
        return r[0] if r else None

    def update(self, table: sa.Table, where: Any, **vals: Any) -> int:
        with self.engine.begin() as c:
            return c.execute(table.update().where(where).values(**vals)).rowcount

    def count(self, table: sa.Table, *where: Any) -> int:
        q = sa.select(sa.func.count()).select_from(table)
        for w in where:
            q = q.where(w)
        with self.engine.connect() as c:
            return int(c.execute(q).scalar() or 0)

    def kv_get(self, key: str, default: Any = None) -> Any:
        r = self.rows(kv, kv.c.key == key)
        return r[0]["value"] if r else default

    def kv_set(self, key: str, value: Any) -> None:
        with self.engine.begin() as c:
            if c.execute(kv.update().where(kv.c.key == key).values(value=value)).rowcount == 0:
                c.execute(kv.insert().values(key=key, value=value))

    # ---- ontology (TBox) ---------------------------------------------------
    def ontology(self, version: str | None = None) -> Ontology:
        """Fold the op log into an ontology. `version=None` means the latest accepted state."""
        with self._lock:
            if version is None:
                maxseq = self.max_seq()
                if self._onto_cache and self._onto_cache[0] == maxseq:
                    return self._onto_cache[1].copy()
            log = self.rows(oplog, oplog.c.layer == "tbox", order=oplog.c.seq)
            o = Ontology()
            found = version is None or version == "0.0.0"
            for i, r in enumerate(log):
                apply_op(o, r["op"], r["author_kind"])
                o.version = tuple(int(x) for x in r["version"].split("."))  # type: ignore[assignment]
                o.seq = r["seq"]
                if version is not None and r["version"] == version and (
                        i + 1 == len(log) or log[i + 1]["version"] != version):
                    found = True
                    break
            if version == "0.0.0":
                return Ontology()
            if not found:
                raise KeyError(f"unknown ontology version {version}")
            if version is None:
                self._onto_cache = (o.seq, o.copy())
            return o

    def max_seq(self) -> int:
        with self.engine.connect() as c:
            return int(c.execute(sa.select(sa.func.max(oplog.c.seq)).where(oplog.c.layer == "tbox")).scalar() or 0)

    def versions(self) -> list[dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for r in self.rows(oplog, oplog.c.layer == "tbox", order=oplog.c.seq):
            out.setdefault(r["version"], {"version": r["version"], "changeset_id": r["changeset_id"],
                                          "created_at": r["created_at"], "ops": 0})["ops"] += 1
        return list(out.values())

    def apply_ops(self, ops: Iterable[dict[str, Any]], author_kind: str, author: str,
                  changeset_id: str | None) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]], str]:
        """Apply ops to main in order. Returns (applied, failed with reason, new version)."""
        with self._lock:
            o = self.ontology()
            applied, failed, rows_ = [], [], []
            for item in ops:
                op, kind = item if isinstance(item, tuple) else (item, author_kind)  # per-op author kind allowed
                try:
                    inv = apply_op(o, op, kind)
                except OpError as e:
                    failed.append((op, str(e)))
                    continue
                applied.append(op)
                rows_.append({"layer": "tbox", "changeset_id": changeset_id, "op": op, "inverse": inv,
                              "author_kind": kind, "author": author})
            if not applied:
                return [], failed, o.version_str
            version = ".".join(map(str, bump(o.version, bump_level(applied))))
            ts = now()
            with self.engine.begin() as c:
                for r in rows_:
                    c.execute(oplog.insert().values(**r, version=version, created_at=ts))
            self._onto_cache = None
            return applied, failed, version

    def log_abox(self, op: dict[str, Any], author_kind: str, author: str, changeset_id: str | None = None) -> None:
        self.insert(oplog, layer="abox", changeset_id=changeset_id, op=op, inverse=None,
                    author_kind=author_kind, author=author, version=self.kv_get("abox_version_hint", ""))

    # ---- rules ---------------------------------------------------------------
    # ---- review status tags ----------------------------------------------------------------
    def set_tag(self, kind: str, target_id: str, tag: str, by: str) -> None:
        """UNREVIEWED: nobody looked. ACCEPTED: a person confirmed it unchanged. REVIEWED: a person changed or
        created it. REJECTED: a person rejected it (kept for audit, out of the live view)."""
        if tag not in TAGS:
            raise ValueError(f"unknown review tag {tag!r}")
        if not self.update(review_tags, review_tags.c.target_id == target_id, tag=tag, by=by, at=now(), target_kind=kind):
            with self.engine.begin() as c:
                c.execute(review_tags.insert().values(target_id=target_id, target_kind=kind, tag=tag, by=by, at=now()))

    def tags(self, kind: str | None = None) -> dict[str, str]:
        return {r["target_id"]: r["tag"] for r in self.rows(review_tags, *([review_tags.c.target_kind == kind] if kind else []))}

    @staticmethod
    def tag_of(row: dict[str, Any], tags: dict[str, str]) -> str:
        """Review tag of a fact, entity, class or property given as a dict with id, origin and status."""
        if row["id"] in tags:
            return tags[row["id"]]
        if row.get("status") == "rejected":
            return "REJECTED"
        return "REVIEWED" if row.get("origin") == "human" else "UNREVIEWED"

    def add_rule(self, kind: str, payload: dict[str, Any], created_by: str = "human", source: str = "") -> str:
        for r in self.rows(rules, rules.c.kind == kind, rules.c.active == True):  # noqa: E712
            if r["payload"] == payload:
                return r["id"]
        return self.insert(rules, kind=kind, payload=payload, active=True, created_by=created_by, source=source)

    def active_rules(self, kind: str | None = None) -> list[dict[str, Any]]:
        w = [rules.c.active == True]  # noqa: E712
        if kind:
            w.append(rules.c.kind == kind)
        return self.rows(rules, *w, order=rules.c.created_at)

    # ---- ABox helpers --------------------------------------------------------
    def add_entity(self, class_id: str, name: str, origin: str = "agent", aliases: list[str] | None = None,
                   version: str = "", author: str = "pipeline") -> str:
        eid = self.insert(entities, class_id=class_id, name=name, norm=norm_name(name), aliases=aliases or [],
                          status="active", origin=origin, locked=origin == "human", ontology_version=version)
        self.log_abox({"op": "add_entity", "id": eid, "class": class_id, "name": name}, origin, author)
        return eid

    def entity(self, eid: str) -> dict[str, Any] | None:
        """Entity row, following merge redirects."""
        seen: set[str] = set()
        while eid and eid not in seen:
            seen.add(eid)
            e = self.get(entities, eid)
            if e is None or e["status"] != "merged" or not e["merged_into"]:
                return e
            eid = e["merged_into"]
        return None

    def active_entities(self) -> list[dict[str, Any]]:
        return self.rows(entities, entities.c.status == "active", order=entities.c.created_at)

    def merge_entities(self, src: str, dst: str, author_kind: str = "agent", author: str = "pipeline") -> None:
        s, d = self.get(entities, src), self.get(entities, dst)
        if not s or not d or src == dst:
            return
        aliases = list(dict.fromkeys(d["aliases"] + [s["name"]] + s["aliases"]))
        aliases = [a for a in aliases if norm_name(a) != d["norm"]]
        self.update(entities, entities.c.id == dst, aliases=aliases, locked=d["locked"] or author_kind == "human")
        self.update(entities, entities.c.id == src, status="merged", merged_into=dst)
        self.update(mentions, mentions.c.entity_id == src, entity_id=dst)
        self.update(assertions, assertions.c.subject_id == src, subject_id=dst)
        self.update(assertions, assertions.c.object_id == src, object_id=dst)
        self.log_abox({"op": "merge_entities", "source": src, "target": dst}, author_kind, author)

    def add_evidence(self, target_kind: str, target_id: str, ev: dict[str, Any]) -> None:
        self.insert(evidence, target_kind=target_kind, target_id=target_id, doc_id=ev["doc_id"],
                    revision=ev.get("revision", 1), start=ev["start"], end=ev["end"], quote=ev["quote"],
                    speaker=ev.get("speaker"), context=ev.get("context") or None)

    def evidence_for(self, target_id: str) -> list[dict[str, Any]]:
        return self.rows(evidence, evidence.c.target_id == target_id, order=evidence.c.start)
