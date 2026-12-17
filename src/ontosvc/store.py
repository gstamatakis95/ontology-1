"""Persistence. Postgres in production, SQLite for tests and the eval harness.

Everything is bitemporal. `versions` is the system of record: one row per version of every row of
every table, with a valid interval (true in the world) and a transaction interval (believed by us).
A write never destroys anything: it closes the open version (sets `tx_to`) and appends a new one.
The other tables are the *current-belief projection* (the versions with `tx_to` null), kept in the
same database transaction, so existing code reads and writes them as before. `versions` is shaped as
an outbox: change-data-capture of that one table is enough to rebuild every read model elsewhere.

The TBox is also event-sourced: `oplog` is append-only and the ontology at any version is the fold of
its ops. Each op additionally writes a version of every class or property it changed.

Reads go through a *view*: `with view(valid_at, tx_at)` makes every read of this store answer as of
that point of the two-axis plane, and refuses writes.
"""
from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import hashlib
import json
import os
import tempfile
import threading
from collections import OrderedDict
from dataclasses import asdict
from typing import Any, Iterable, Iterator

import sqlalchemy as sa

from . import bitemporal as bt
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
              sa.Column("ontology_version", sa.String(30)), sa.Column("created_at", sa.String(40)),
              sa.Column("valid_from", sa.String(40)), sa.Column("valid_to", sa.String(40)))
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
                sa.Column("features", J), sa.Column("run_id", sa.String(40)), sa.Column("created_at", sa.String(40)),
                sa.Column("merged_into", sa.String(40)))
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
# The bitemporal log. (kind, id) names a thing, vid names one version of it. A row is inserted once and
# changed at most once, when tx_to is set. kind is the table name, or 'class' / 'property' for schema elements.
versions = _t("versions", sa.Column("vid", sa.String(40), primary_key=True), sa.Column("kind", sa.String(40)),
              sa.Column("id", sa.String(100)), sa.Column("valid_from", sa.String(40)), sa.Column("valid_to", sa.String(40)),
              sa.Column("tx_from", sa.String(40), nullable=False, index=True), sa.Column("tx_to", sa.String(40), index=True),
              sa.Column("data", J), sa.Column("author_kind", sa.String(10)), sa.Column("author", sa.String(200)),
              sa.Column("reason", sa.String(200)), sa.Column("prev_vid", sa.String(40)),
              sa.Index("ix_versions_kind_id", "kind", "id"))
# Large immutable text, stored once by content hash. A version names it by hash, so the words of a deleted source
# stay readable as of the time before the deletion (until a purge removes the blob).
blobs = _t("blobs", sa.Column("sha", sa.String(64), primary_key=True), sa.Column("text", sa.Text))
UNVERSIONED = {"versions", "oplog", "blobs"}  # the two logs themselves, and content-addressed text
# Columns left out of a version: large immutable text is replaced by its hash, secrets and presence pings are dropped.
HASHED = {"documents": ("body",), "chunks": ("text",)}
DROPPED = {"pii_map": ("original",), "team_members": ("token_hash", "last_seen", "last_route")}
# Kinds whose valid interval filters a time-travel read. Everything carries valid time; only statements about
# the world are hidden when they did not hold at the viewed moment.
WORLD_KINDS = {"assertions", "entities"}
LIVE_STATES = ("committed", "superseded")


class ReadOnlyView(RuntimeError):
    """A write was attempted while looking at the past."""


_view: contextvars.ContextVar[bt.Point | None] = contextvars.ContextVar("ontosvc_view", default=None)
_actor: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("ontosvc_actor", default=None)
_memo: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("ontosvc_view_memo", default=None)


def current_view() -> bt.Point | None:
    """The (valid_at, tx_at) point the current request is looking at, or None for 'now, latest belief'."""
    return _view.get()


@contextlib.contextmanager
def view(valid_at: str | None = None, tx_at: str | None = None, history: Any = None) -> Iterator[bt.Point | None]:
    """Look at a point of the plane. `history` is an alternative reader of the version log (the Elasticsearch one,
    search/history.py); with it, the state at the point is read from there and the write database is left alone."""
    p = bt.Point.of(valid_at, tx_at)
    p = None if (p.valid_at is None and p.tx_at is None) else p
    tok, tok2 = _view.set(p), _memo.set({"history": history} if p is not None else None)
    try:
        yield p
    finally:
        _view.reset(tok)
        _memo.reset(tok2)


def view_memo() -> dict[str, Any] | None:
    """Per-view scratch space (None outside a view): what was worked out once for this look at the past."""
    return _memo.get()


def view_history() -> Any:
    """The alternative log reader of the current view when it can answer, else None (the versions table is read)."""
    m = _memo.get()
    if m is None:
        return None
    if "reader" not in m:
        h = m.get("history")
        m["reader"] = h if h is not None and h.ready() else None
    return m["reader"]


def holds(row: dict[str, Any], at: str | None = None) -> bool:
    """Is this row's valid interval open at `at` (default: the viewed valid time, else now)?"""
    v = _view.get()
    at = at or (v.valid_at if v and v.valid_at else None)
    if at is None:
        if row.get("valid_to") is None:
            return True
        at = bt.today()
        return bt.contains(None, row.get("valid_to"), at)  # a start in the future still counts as the latest statement
    return bt.contains(row.get("valid_from"), row.get("valid_to"), at)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def _us(ts: str) -> int:
    t = dt.datetime.fromisoformat(ts)
    return int(t.timestamp() * 1_000_000)


class Store:
    def __init__(self, url: str = "sqlite://"):
        kw: dict[str, Any] = {}
        if url.startswith("sqlite"):
            kw = {"connect_args": {"check_same_thread": False}}
            if url in ("sqlite://", "sqlite:///:memory:"):
                kw["poolclass"] = sa.pool.StaticPool
        self.raw_engine = sa.create_engine(url, **kw)
        md.create_all(self.raw_engine)
        with self.raw_engine.begin() as cx:  # databases created before a column existed
            insp = sa.inspect(cx)
            for table, col in (("evidence", "context TEXT"), ("entities", "valid_from VARCHAR(40)"), ("entities", "valid_to VARCHAR(40)"),
                               ("assertions", "merged_into VARCHAR(40)")):
                if col.split()[0] not in {c["name"] for c in insp.get_columns(table)}:
                    cx.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN {col}"))
        self._lock = threading.RLock()
        self._onto_cache: tuple[int, Ontology] | None = None
        self._doc_dates: dict[str, str | None] = {}
        self._snaps: OrderedDict[Any, tuple[sa.Engine, set[str]]] = OrderedDict()
        self._snap_dir: tempfile.TemporaryDirectory[str] | None = None
        self._snap_n = 0
        with self.raw_engine.connect() as c:
            last = c.execute(sa.select(sa.func.max(versions.c.tx_from))).scalar()
        self._last_us = _us(last) if last else 0
        self.temporal = bt.Temporal(self)
        if not last:
            self.backfill()

    # ---- the two axes ----------------------------------------------------------------------
    @property
    def engine(self) -> sa.Engine:
        """The database to read from: the live one, or a snapshot when a view is active."""
        p = _view.get()
        return self.raw_engine if p is None else self._snapshot(p, None)

    def _w(self) -> sa.Engine:
        if _view.get() is not None:
            raise ReadOnlyView("this request looks at a past or hypothetical point in time; writes are refused")
        return self.raw_engine

    def _tick(self) -> str:
        """A new transaction time: strictly later than every one before it in this store."""
        a = _actor.get()
        if a and a.get("tx"):
            return a["tx"]
        with self._lock:
            self._last_us = max(int(dt.datetime.now(dt.timezone.utc).timestamp() * 1_000_000), self._last_us + 1)
            return bt.micros(dt.datetime.fromtimestamp(self._last_us / 1_000_000, dt.timezone.utc))

    @contextlib.contextmanager
    def acting(self, author_kind: str, author: str, reason: str | None = None, atomic: bool = False) -> Iterator[None]:
        """Stamp who and why on every version written inside. `atomic` gives them all one transaction time,
        so no point of the transaction axis shows a half-done operation."""
        cur = _actor.get() or {}
        new = {"author_kind": author_kind, "author": author, "reason": reason or cur.get("reason"), "tx": cur.get("tx")}
        if atomic and not new["tx"]:
            new["tx"] = self._tick()
        tok = _actor.set(new)
        try:
            yield
        finally:
            _actor.reset(tok)

    @staticmethod
    def versioned(table: sa.Table) -> bool:
        return table.name not in UNVERSIONED

    @staticmethod
    def key_of(table: sa.Table) -> str:
        return "id" if "id" in table.c else list(table.primary_key.columns)[0].name

    @staticmethod
    def clean(table: sa.Table, row: dict[str, Any], blobs_out: dict[str, str] | None = None) -> dict[str, Any]:
        """The state of a row as a version stores it."""
        d = {k: v for k, v in row.items() if k not in DROPPED.get(table.name, ())}
        for col in HASHED.get(table.name, ()):
            v = d.pop(col, None)
            d[col + "_sha"] = hashlib.sha256(v.encode()).hexdigest() if isinstance(v, str) else None
            if blobs_out is not None and isinstance(v, str):
                blobs_out[d[col + "_sha"]] = v
        return d

    def _valid_of(self, c: sa.Connection, table: sa.Table, row: dict[str, Any], tx: str) -> tuple[str | None, str | None]:
        """Valid interval of a row. Tables that state it carry valid_from / valid_to; the rest derive it:
        a source and what is cut from it are valid from the day the source was said or written, a run for as
        long as it ran, and anything else from the moment it was made."""
        n = table.name
        if "valid_from" in table.c:
            return row.get("valid_from") or None, row.get("valid_to") or None
        if n == "documents":
            return (row.get("meta") or {}).get("date") or row.get("created_at") or tx, None
        if "doc_id" in table.c and row.get("doc_id"):
            did = row["doc_id"]
            if did not in self._doc_dates:
                m = c.execute(sa.select(documents.c.meta, documents.c.created_at).where(documents.c.id == did)).first()
                self._doc_dates[did] = ((m[0] or {}).get("date") or m[1]) if m else None
            return self._doc_dates[did] or tx, None
        if n == "runs":
            return row.get("started_at") or tx, row.get("finished_at") or None
        return row.get("at") or row.get("created_at") or tx, None

    def _emit(self, c: sa.Connection, kind: str, items: list[tuple[str, dict[str, Any] | None, str | None, str | None]],
              fresh: bool = False, tx: str | None = None, actor: dict[str, Any] | None = None, effective: str | None = None) -> None:
        """Append versions. items are (id, state or None for a removal, valid_from, valid_to).

        A plain change is a *correction*: the open version is closed at the transaction time and the new state
        takes over its valid interval (we now believe something else about the same stretch of the world).
        With `effective` the change is a *change in the world*: the open version is closed and replaced by two,
        the old state up to `effective` and the new state from it, both believed from now on. A thing can
        therefore have several open versions; their valid intervals never overlap."""
        if not items:
            return
        tx = tx or self._tick()
        a = actor or _actor.get() or {}
        opens: dict[str, list[Any]] = {}
        if not fresh:
            ids = [i for i, *_ in items]
            for k in range(0, len(ids), 400):
                for r in c.execute(sa.select(versions).where(versions.c.kind == kind, versions.c.id.in_(ids[k:k + 400]),
                                                             versions.c.tx_to.is_(None))):
                    opens.setdefault(r.id, []).append(r)
        close, add = [], []

        def new(id_: str, data: dict[str, Any], vf: str | None, vt: str | None, prev: Any) -> None:
            add.append({"vid": new_id("v"), "kind": kind, "id": id_, "valid_from": vf, "valid_to": vt, "tx_from": tx, "tx_to": None,
                        "data": data, "author_kind": a.get("author_kind") or data.get("origin") or "system",
                        "author": a.get("author") or "pipeline", "reason": (a.get("reason") or "")[:200] or None,
                        "prev_vid": prev.vid if prev is not None else None})

        at = effective or bt.today()
        for id_, data, vf, vt in items:
            mine = opens.get(id_, [])
            if data is None:
                close += [o.vid for o in mine]
                continue
            o = next((x for x in mine if bt.contains(x.valid_from, x.valid_to, at)), None)
            if o is None and mine:
                o = max(mine, key=lambda x: bt.lo(x.valid_from))
            if o is not None and o.data == data and ((o.valid_from, o.valid_to) == (vf, vt) or effective):
                continue
            if effective and o is not None and bt.lo(o.valid_from) < effective < bt.hi(o.valid_to):
                close.append(o.vid)
                new(id_, {**o.data, **({"valid_to": effective} if "valid_to" in o.data else {})}, o.valid_from, effective, o)
                new(id_, data, effective, o.valid_to, o)
                continue
            if o is not None and o.tx_from == tx:  # same transaction: one version, latest state
                c.execute(versions.update().where(versions.c.vid == o.vid).values(data=data, valid_from=vf, valid_to=vt))
                continue
            if o is not None:
                close.append(o.vid)
            new(id_, data, vf, vt, o)
        for k in range(0, len(close), 400):
            c.execute(versions.update().where(versions.c.vid.in_(close[k:k + 400])).values(tx_to=tx))
        if add:
            c.execute(versions.insert(), add)

    def _record(self, c: sa.Connection, table: sa.Table, after: list[dict[str, Any]], gone: Iterable[str] = (),
                fresh: bool = False, effective: str | None = None) -> None:
        tx, key = self._tick(), self.key_of(table)
        text: dict[str, str] = {}
        items = [(str(r[key]), self.clean(table, r, text), *self._valid_of(c, table, r, tx)) for r in after]
        if text:
            have = {r[0] for r in c.execute(sa.select(blobs.c.sha).where(blobs.c.sha.in_(list(text))))}
            new = [{"sha": k, "text": v} for k, v in text.items() if k not in have]
            if new:
                c.execute(blobs.insert(), new)
        items += [(str(g), None, None, None) for g in gone]
        self._emit(c, table.name, items, fresh=fresh, tx=tx, effective=effective)

    def backfill(self) -> int:
        """Give a database from before the version log its first versions: each existing row becomes a version
        believed since the row was created, and the op log is replayed into class and property versions."""
        n = 0
        with self.raw_engine.begin() as c:
            if c.execute(sa.select(sa.func.count()).select_from(versions)).scalar():
                return 0
            for table in md.sorted_tables:
                if not self.versioned(table):
                    continue
                key = self.key_of(table)
                for r in [dict(x._mapping) for x in c.execute(sa.select(table))]:
                    tx = r.get("created_at") or r.get("at") or r.get("started_at") or self._tick()
                    text: dict[str, str] = {}
                    self.clean(table, r, text)
                    for k, v in text.items():
                        if not c.execute(sa.select(blobs.c.sha).where(blobs.c.sha == k)).first():
                            c.execute(blobs.insert().values(sha=k, text=v))
                    self._emit(c, table.name, [(str(r[key]), self.clean(table, r), *self._valid_of(c, table, r, tx))], fresh=True, tx=tx,
                               actor={"author_kind": r.get("origin") or "system", "author": "backfill", "reason": "backfill"})
                    n += 1
            o = Ontology()
            for r in [dict(x._mapping) for x in c.execute(sa.select(oplog).where(oplog.c.layer == "tbox").order_by(oplog.c.seq))]:
                before = o.copy()
                apply_op(o, r["op"], r["author_kind"])
                self._emit_schema(c, before, o, r["created_at"], {"author_kind": r["author_kind"], "author": r["author"], "reason": r["op"].get("op")},
                                  effective=r["op"].get("effective"))
                n += 1
        return n

    def _emit_schema(self, c: sa.Connection, before: Ontology, after: Ontology, tx: str, actor: dict[str, Any] | None = None,
                     effective: str | None = None) -> None:
        for kind, b, a in (("class", before.classes, after.classes), ("property", before.properties, after.properties)):
            items = [(i, asdict(el), el.valid_from, el.valid_to) for i, el in a.items() if i not in b or b[i] != el]
            items += [(i, None, None, None) for i in b if i not in a]
            self._emit(c, kind, items, tx=tx, actor=actor, effective=effective)

    def _snapshot(self, p: bt.Point, table: sa.Table | None) -> sa.Engine:
        """An in-memory database holding the tables as they were at point p. Tables are filled on first use;
        a point in the past never changes, so its snapshot is kept."""
        h = view_history()
        if h is not None:  # the log is read from Elasticsearch: the snapshot lives as long as the log has not moved under it
            m = view_memo() or {}
            if "stamp" not in m:
                m["stamp"] = h.stamp(p.tx_at)
            key: Any = (p.valid_at, p.tx_at, "es", json.dumps(m["stamp"]))
        else:
            key = (p.valid_at, p.tx_at) if p.tx_at else (p.valid_at, None, self._last_us)
        log = h or self.temporal
        with self._lock:
            if key not in self._snaps:
                # a file, not :memory:, so that every request thread gets its own connection to the snapshot
                if self._snap_dir is None:
                    self._snap_dir = tempfile.TemporaryDirectory(prefix="ontosvc-snap-")
                self._snap_n += 1
                path = os.path.join(self._snap_dir.name, f"{self._snap_n}.db")
                eng = sa.create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
                with eng.connect() as c:
                    c.exec_driver_sql("PRAGMA journal_mode=WAL")
                md.create_all(eng)
                self._snaps[key] = (eng, set())
                while len(self._snaps) > 8:
                    old, _ = self._snaps.popitem(last=False)[1]
                    old.dispose()
                    for ext in ("", "-wal", "-shm"):
                        with contextlib.suppress(OSError):
                            os.remove(str(old.url.database) + ext)
            self._snaps.move_to_end(key)
            eng, loaded = self._snaps[key]
            for t in ([table] if table is not None else md.sorted_tables):
                if t.name in loaded or t.name in ("versions", "blobs"):
                    continue
                if h is not None and table is None and not self.versioned(t) and t.name != "oplog":
                    # Not in the log that Elasticsearch holds (the learner's tables): only the database has it. It is
                    # read when a reader asks for that table by name, so a past read that never does stays off Postgres.
                    t.create(eng, checkfirst=True)
                    continue
                loaded.add(t.name)
                t.create(eng, checkfirst=True)  # a table a module defined after this snapshot was opened
                if not self.versioned(t):
                    if h is not None and t.name == "oplog":
                        rows_ = h.log_rows(p.tx_at)
                    else:
                        w = [t.c.created_at <= p.tx_at] if p.tx_at else []
                        rows_ = [dict(r) for r in self.raw_rows(t, *w)]
                else:
                    world = t.name in WORLD_KINDS and p.valid_at is not None
                    vs = log.snapshot(t.name, p.valid_at, p.tx_at, valid_filter=world)
                    if not world:  # a thing with several valid-time slices shows the one that holds now, else its latest
                        at, pick = bt.today(), {}
                        for v in sorted(vs, key=lambda v: bt.lo(v["valid_from"])):
                            if v["id"] not in pick or bt.contains(v["valid_from"], v["valid_to"], at) or \
                                    not bt.contains(pick[v["id"]]["valid_from"], pick[v["id"]]["valid_to"], at):
                                pick[v["id"]] = v
                        vs = list(pick.values())
                    rows_ = [dict(v["data"]) for v in vs]
                    heavy = HASHED.get(t.name, ())
                    if heavy and rows_:
                        shas = list({r.get(col + "_sha") for r in rows_ for col in heavy} - {None})
                        text = {}
                        for k in range(0, len(shas), 400):
                            text.update(h.blob_text(shas[k:k + 400]) if h is not None else
                                        {b["sha"]: b["text"] for b in self.raw_rows(blobs, blobs.c.sha.in_(shas[k:k + 400]))})
                        for r in rows_:
                            for col in heavy:
                                r[col] = text.get(r.get(col + "_sha"))
                    if world and t.name == "assertions":
                        for r in rows_:  # it was the live value at that moment, whatever replaced it later
                            if r.get("status") == "superseded":
                                r["status"] = "committed"
                cols = set(t.c.keys())
                rows_ = [{k: r.get(k) for k in cols} for r in rows_]
                if rows_:
                    with eng.begin() as c:
                        for k in range(0, len(rows_), 500):
                            c.execute(t.insert(), rows_[k:k + 500])
            return eng

    def raw_rows(self, table: sa.Table, *where: Any) -> list[dict[str, Any]]:
        q = sa.select(table)
        for w in where:
            q = q.where(w)
        with self.raw_engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    def _r(self, table: sa.Table) -> sa.Engine:
        p = _view.get()
        return self.raw_engine if p is None else self._snapshot(p, table)

    # ---- generic helpers ---------------------------------------------------
    def insert(self, table: sa.Table, **row: Any) -> str:
        if "id" in table.c and "id" not in row:
            row["id"] = new_id(table.name[:3])
        if "created_at" in table.c and "created_at" not in row:
            row["created_at"] = now()
        key = self.key_of(table)
        with self._w().begin() as c:
            c.execute(table.insert().values(**row))
            if self.versioned(table) and key in row:
                full = c.execute(sa.select(table).where(table.c[key] == row[key])).first()
                self._record(c, table, [dict(full._mapping)], fresh=True)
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
        with self._w().begin() as c:
            c.execute(table.insert(), rows)
            if self.versioned(table):
                ids, full = [r["id"] for r in rows], []
                for k in range(0, len(ids), 400):
                    full += [dict(x._mapping) for x in c.execute(sa.select(table).where(table.c.id.in_(ids[k:k + 400])))]
                self._record(c, table, full, fresh=True)

    def rows(self, table: sa.Table, *where: Any, order: Any = None, limit: int | None = None) -> list[dict[str, Any]]:
        q = sa.select(table)
        for w in where:
            q = q.where(w)
        if order is not None:
            q = q.order_by(*(order if isinstance(order, (list, tuple)) else [order]))
        if limit:
            q = q.limit(limit)
        with self._r(table).connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    def get(self, table: sa.Table, id_: str) -> dict[str, Any] | None:
        r = self.rows(table, table.c.id == id_)
        return r[0] if r else None

    def update(self, table: sa.Table, where: Any, _effective: str | None = None, **vals: Any) -> int:
        """Change rows. Nothing is lost: the state before the change stays in `versions` with its tx_to set.

        `_effective` (a day, not in the future) says the change happened in the world on that day, as opposed to
        correcting what we had wrong: history then shows the old state until that day and the new one from it."""
        if _effective:
            _effective = bt.norm_time(_effective)
            if _effective > bt.today():  # type: ignore[operator]
                raise ValueError("an effective date in the future is not supported for rows; state it as a fact with valid_from")
            if "valid_from" in table.c and "valid_from" not in vals:
                vals["valid_from"] = _effective
        with self._w().begin() as c:
            if not self.versioned(table):
                return c.execute(table.update().where(where).values(**vals)).rowcount
            key = self.key_of(table)
            ids = [r[0] for r in c.execute(sa.select(table.c[key]).where(where))]
            if not ids:
                return 0
            n = 0
            for k in range(0, len(ids), 400):
                part = table.c[key].in_(ids[k:k + 400])
                n += c.execute(table.update().where(part).values(**vals)).rowcount
                self._record(c, table, [dict(x._mapping) for x in c.execute(sa.select(table).where(part))], effective=_effective)
            return n

    def delete(self, table: sa.Table, where: Any) -> int:
        """Remove rows from current belief. Their versions stay, closed on the transaction axis."""
        with self._w().begin() as c:
            key = self.key_of(table)
            ids = [r[0] for r in c.execute(sa.select(table.c[key]).where(where))]
            for k in range(0, len(ids), 400):
                c.execute(table.delete().where(table.c[key].in_(ids[k:k + 400])))
            if self.versioned(table):
                self._record(c, table, [], gone=ids)
            return len(ids)

    def count(self, table: sa.Table, *where: Any) -> int:
        q = sa.select(sa.func.count()).select_from(table)
        for w in where:
            q = q.where(w)
        with self._r(table).connect() as c:
            return int(c.execute(q).scalar() or 0)

    def kv_get(self, key: str, default: Any = None) -> Any:
        r = self.rows(kv, kv.c.key == key)
        return r[0]["value"] if r else default

    def kv_set(self, key: str, value: Any) -> None:
        if self.update(kv, kv.c.key == key, value=value) == 0:
            self.insert(kv, key=key, value=value)

    # ---- ontology (TBox) ---------------------------------------------------
    def ontology(self, version: str | None = None) -> Ontology:
        """Fold the op log into an ontology. `version=None` means the latest accepted state. Under a view the
        log is read up to the viewed transaction time, and an element that was not valid at the viewed valid
        time counts as retired."""
        p = _view.get()
        with self._lock:
            if version is None and p is None:
                maxseq = self.max_seq()
                if self._onto_cache and self._onto_cache[0] == maxseq:
                    return self._onto_cache[1].copy()
            log = self.rows(oplog, oplog.c.layer == "tbox", order=oplog.c.seq)
            o = Ontology()
            found = version is None or version == "0.0.0"
            vnow, skipped = (p.valid_at if p is not None and p.valid_at else bt.today()), False
            for i, r in enumerate(log):
                eff = r["op"].get("effective")
                if eff and eff > vnow:
                    skipped = True  # a change in the world that had not happened yet at the viewed valid time
                else:
                    try:
                        apply_op(o, r["op"], r["author_kind"])
                    except OpError:
                        if not skipped:
                            raise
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
            if version is None and p is None and not skipped:
                self._onto_cache = (o.seq, o.copy())
            if p is not None and p.valid_at:
                for el in [*o.classes.values(), *o.properties.values()]:
                    if not bt.contains(el.valid_from, el.valid_to, p.valid_at):
                        el.status = "deprecated"
                    elif el.status == "deprecated" and el.valid_to and not el.merged_into:
                        el.status = "accepted"  # retired later in the world; at this moment it still applied
            return o

    def max_seq(self) -> int:
        with self._r(oplog).connect() as c:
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
            before = o.copy()
            applied, failed, rows_ = [], [], []
            steps: list[tuple[Ontology, Ontology, str | None]] = []
            for item in ops:
                op, kind = item if isinstance(item, tuple) else (item, author_kind)  # per-op author kind allowed
                if op.get("effective"):
                    op = {**op, "effective": bt.norm_time(op["effective"])}
                    steps.append((before, o.copy(), None))
                    before = o.copy()
                try:
                    inv = apply_op(o, op, kind)
                except OpError as e:
                    failed.append((op, str(e)))
                    continue
                applied.append(op)
                if op.get("effective"):
                    steps.append((before, o.copy(), op["effective"]))
                    before = o.copy()
                rows_.append({"layer": "tbox", "changeset_id": changeset_id, "op": op, "inverse": inv,
                              "author_kind": kind, "author": author})
            if not applied:
                return [], failed, o.version_str
            version = ".".join(map(str, bump(o.version, bump_level(applied))))
            ts = self._tick()
            with self._w().begin() as c:
                for r in rows_:
                    c.execute(oplog.insert().values(**r, version=version, created_at=ts))
                who = {"author_kind": author_kind, "author": author, "reason": ", ".join(dict.fromkeys(a["op"] for a in applied))}
                for b4, aft, eff in [*steps, (before, o, None)]:
                    self._emit_schema(c, b4, aft, ts, who, effective=eff)
            self._onto_cache = None
            return applied, failed, version

    def log_abox(self, op: dict[str, Any], author_kind: str, author: str, changeset_id: str | None = None) -> None:
        with self._w().begin() as c:
            c.execute(oplog.insert().values(layer="abox", changeset_id=changeset_id, op=op, inverse=None, author_kind=author_kind,
                                            author=author, version="", created_at=self._tick()))

    # ---- review status tags ----------------------------------------------------------------
    def set_tag(self, kind: str, target_id: str, tag: str, by: str) -> None:
        """UNREVIEWED: nobody looked. ACCEPTED: a person confirmed it unchanged. REVIEWED: a person changed or
        created it. REJECTED: a person rejected it (kept for audit, out of the live view)."""
        if tag not in TAGS:
            raise ValueError(f"unknown review tag {tag!r}")
        with self.acting("human", by, f"review: {tag}"):
            if not self.update(review_tags, review_tags.c.target_id == target_id, tag=tag, by=by, at=now(), target_kind=kind):
                self.insert(review_tags, target_id=target_id, target_kind=kind, tag=tag, by=by, at=now())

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
                   version: str = "", author: str = "pipeline", valid_from: str | None = None, valid_to: str | None = None) -> str:
        with self.acting(origin, author, "add entity"):
            eid = self.insert(entities, class_id=class_id, name=name, norm=norm_name(name), aliases=aliases or [],
                              status="active", origin=origin, locked=origin == "human", ontology_version=version,
                              valid_from=valid_from, valid_to=valid_to)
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
        with self.acting(author_kind, author, f"merge entity {src} into {dst}", atomic=True):
            self._merge_entities(src, dst, author_kind, author)

    def _merge_entities(self, src: str, dst: str, author_kind: str, author: str) -> None:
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
        from .dedupe import merge_duplicates

        merge_duplicates(self, entity_ids=[dst], reason=f"entity merge {src} into {dst}")

    def add_evidence(self, target_kind: str, target_id: str, ev: dict[str, Any]) -> None:
        self.insert(evidence, target_kind=target_kind, target_id=target_id, doc_id=ev["doc_id"],
                    revision=ev.get("revision", 1), start=ev["start"], end=ev["end"], quote=ev["quote"],
                    speaker=ev.get("speaker"), context=ev.get("context") or None)

    def evidence_for(self, target_id: str) -> list[dict[str, Any]]:
        return self.rows(evidence, evidence.c.target_id == target_id, order=evidence.c.start)

    # ---- valid time ----------------------------------------------------------------------------
    def close_valid(self, table: sa.Table, id_: str, valid_to: str, reason: str = "", by_id: str | None = None) -> bool:
        """End the valid interval of a row at `valid_to` (the world moved on; the row stays believed for the
        interval it had). For a fact this is how a newer statement replaces an older one."""
        row = self.get(table, id_)
        if row is None or (row.get("valid_from") and valid_to < row["valid_from"]):
            return False
        vals: dict[str, Any] = {"valid_to": valid_to}
        if table is assertions and row["status"] == "committed" and valid_to <= bt.today():
            vals["status"] = "superseded"
        a = _actor.get() or {}
        with self.acting(a.get("author_kind") or "agent", a.get("author") or "pipeline", reason or "valid interval closed"):
            self.update(table, table.c[self.key_of(table)] == id_, **vals)
        if table is assertions:
            self.log_abox({"op": "supersede", "id": id_, "valid_to": valid_to, "by": by_id, "reason": reason},
                          a.get("author_kind") or "agent", a.get("author") or "pipeline")
        return True
