"""Change data capture: Debezium reads the Postgres write-ahead log, this module turns the events into index writes.

    Postgres WAL -> Debezium Postgres connector (Kafka Connect) -> one Kafka topic -> Syncer -> Elasticsearch

The event is used only as a signal of *what* changed. The documents are rebuilt from the current rows (project.py),
so applying an event twice, late or out of order gives the same result, and a replay from any offset is safe.

History: when the write model keeps a `versions` table (one row per belief with valid and transaction time), its
rows are indexed as they are. When it does not, the transaction-time history of facts and entities is derived here
from the stream itself: every committed row state becomes a version, opened at its commit time and closed by the next.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

import httpx
import sqlalchemy as sa

from .. import store as S
from .core import Search
from .project import VERSIONED, Projector, now_us

TOPIC = "onto.cdc"
SLOT = "onto_cdc"
PUBLICATION = "onto_pub"
CONNECTOR = "onto-postgres"
#: tables the read models depend on; anything else never reaches the stream
CAPTURED = ("assertions", "entities", "evidence", "mentions", "review_tags", "review_items", "documents", "chunks", "oplog",
            "entity_summaries", "fact_links", "cdc_marks")
#: small tables where the old row is needed when one is deleted or re-pointed
FULL_IDENTITY = ("evidence", "mentions", "review_tags", "review_items")
_UNAVAILABLE = "__debezium_unavailable_value"
_JSON_COLS = ("aliases", "value", "features", "payload", "meta", "op", "inverse", "data")

# `epoch` names this database's run of marker numbers. A restored or recreated database starts a new run, and markers
# of an old run still in the topic are then never mistaken for the new ones.
marks = sa.Table("cdc_marks", sa.MetaData(), sa.Column("id", sa.Integer, primary_key=True), sa.Column("seq", sa.BigInteger),
                 sa.Column("at", sa.String(40)), sa.Column("epoch", sa.String(40)))


def is_postgres(store: Any) -> bool:
    return store.engine.dialect.name == "postgresql"


def bump_marker(store: Any) -> tuple[str, int]:
    """Write a numbered marker row; returns (epoch, number). It travels through the same stream as the data, so once the
    projector has seen marker n, every change committed before it has been applied. A reader that just wrote waits for its own marker."""
    with store.engine.begin() as c:
        row = c.execute(sa.text("INSERT INTO cdc_marks (id, seq, at, epoch) VALUES (1, 1, :at, :epoch) ON CONFLICT (id) DO UPDATE "
                                "SET seq = cdc_marks.seq + 1, at = :at RETURNING epoch, seq"), {"at": S.now(), "epoch": uuid.uuid4().hex[:12]}).one()
        return str(row[0]), int(row[1])


def wal_lsn(store: Any) -> int:
    """Postgres' current write-ahead-log position as a number (0 on another database)."""
    if not is_postgres(store):
        return 0
    with store.engine.connect() as c:
        hi, lo = str(c.execute(sa.text("SELECT pg_current_wal_lsn()")).scalar()).split("/")
        return (int(hi, 16) << 32) + int(lo, 16)


def captured_tables(store: Any) -> list[str]:
    have = set(sa.inspect(store.engine).get_table_names())
    if "versions" in have:  # the versions table already carries every change of every versioned kind
        return [t for t in ("versions", "blobs", "mentions", "review_items", "chunks", "oplog", "entity_summaries", "fact_links", "cdc_marks") if t in have]
    return [t for t in CAPTURED if t in have]


def prepare_postgres(store: Any) -> dict[str, Any]:
    """Idempotent: the marker table, old-row images where a delete needs them, and a check that logical decoding is on."""
    if not is_postgres(store):
        raise RuntimeError("change data capture needs PostgreSQL; this database is " + store.engine.dialect.name)
    marks.create(store.engine, checkfirst=True)
    with store.engine.begin() as c:
        wal = c.execute(sa.text("SHOW wal_level")).scalar()
        have = set(sa.inspect(c).get_table_names())
        for t in FULL_IDENTITY:
            if t in have:
                c.execute(sa.text(f'ALTER TABLE "{t}" REPLICA IDENTITY FULL'))
    if wal != "logical":
        raise RuntimeError(f"Postgres runs with wal_level={wal}; start it with wal_level=logical (see docker-compose.yml)")
    bump_marker(store)
    return {"wal_level": wal, "tables": captured_tables(store)}


def connector_config(store: Any, db_host: str | None = None, db_port: int | None = None) -> dict[str, str]:
    u = store.engine.url
    return {
        "connector.class": "io.debezium.connector.postgresql.PostgresConnector",
        "plugin.name": "pgoutput",
        "database.hostname": db_host or os.environ.get("ONTOSVC_CDC_DB_HOST") or u.host or "localhost",
        "database.port": str(db_port or os.environ.get("ONTOSVC_CDC_DB_PORT") or u.port or 5432),
        "database.user": os.environ.get("ONTOSVC_CDC_DB_USER") or u.username or "",
        "database.password": os.environ.get("ONTOSVC_CDC_DB_PASSWORD") or u.password or "",
        "database.dbname": u.database or "",
        "topic.prefix": "onto",
        "slot.name": SLOT,
        "publication.name": PUBLICATION,
        "publication.autocreate.mode": "filtered",
        "table.include.list": ",".join(f"public.{t}" for t in captured_tables(store)),
        # The read models are built by `ontosvc search reindex`; the connector only streams what changes afterwards.
        "snapshot.mode": "no_data",
        "tombstones.on.delete": "false",
        "decimal.handling.mode": "string",
        "poll.interval.ms": "50",
        # One topic, one partition: events arrive in commit order, which the freshness marker and the derived history rely on.
        "transforms": "route",
        "transforms.route.type": "org.apache.kafka.connect.transforms.RegexRouter",
        "transforms.route.regex": ".*",
        "transforms.route.replacement": TOPIC,
        "topic.creation.default.partitions": "1",
        "topic.creation.default.replication.factor": os.environ.get("ONTOSVC_CDC_REPLICATION", "1"),
        "key.converter": "org.apache.kafka.connect.json.JsonConverter", "key.converter.schemas.enable": "false",
        "value.converter": "org.apache.kafka.connect.json.JsonConverter", "value.converter.schemas.enable": "false",
    }


def register_connector(connect_url: str, config: dict[str, str], wait: float = 60) -> dict[str, Any]:
    """Create or update the connector, then wait until its task runs."""
    with httpx.Client(base_url=connect_url.rstrip("/"), timeout=30, trust_env=False) as h:
        r = h.put(f"/connectors/{CONNECTOR}/config", json=config)
        if r.status_code >= 400:
            raise RuntimeError(f"Kafka Connect refused the connector: {r.status_code} {r.text[:500]}")
        # A restart makes the connector re-read the table list and bring the publication in line with it
        # (needed after an upgrade added tables). It resumes from the slot, so nothing is skipped.
        time.sleep(1)
        h.post(f"/connectors/{CONNECTOR}/restart", params={"includeTasks": "true", "onlyFailed": "false"})
        end = time.time() + wait
        while True:
            st = h.get(f"/connectors/{CONNECTOR}/status")
            body = st.json() if st.status_code == 200 else {}
            tasks = body.get("tasks") or []
            if tasks and all(t["state"] == "RUNNING" for t in tasks):
                return body
            if any(t["state"] == "FAILED" for t in tasks):
                raise RuntimeError("the connector task failed: " + (tasks[0].get("trace") or "")[:800])
            if time.time() > end:
                raise RuntimeError(f"the connector did not start within {wait:.0f}s: {body}")
            time.sleep(1)


def connector_status(connect_url: str) -> dict[str, Any]:
    try:
        with httpx.Client(base_url=connect_url.rstrip("/"), timeout=10, trust_env=False) as h:
            r = h.get(f"/connectors/{CONNECTOR}/status")
            return r.json() if r.status_code == 200 else {"state": "missing"}
    except httpx.HTTPError as e:
        return {"state": "unreachable", "error": str(e)}


def _decode(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """A row as Debezium sends it: JSON columns arrive as strings, unchanged large values as a placeholder."""
    if not row:
        return None
    out = {}
    for k, v in row.items():
        if v == _UNAVAILABLE:
            continue
        if k in _JSON_COLS and isinstance(v, str) and v[:1] in '[{"':
            try:
                v = json.loads(v)
            except ValueError:
                pass
        out[k] = v
    return out


def _commit_time(src: dict[str, Any], ts_ms: Any) -> str:
    us = src.get("ts_us") or ((src.get("ts_ms") or ts_ms or 0) * 1000)
    return datetime.fromtimestamp(us / 1e6, timezone.utc).isoformat(timespec="microseconds")


class Syncer:
    """Applies a batch of Debezium change events to the read models."""

    def __init__(self, search: Search):
        if not search.enabled:
            raise RuntimeError("set ONTOSVC_ES_URL: the change stream has nowhere to write")
        self.search = search
        self.es = search.es
        self.p: Projector = search.projector
        self.native_versions = self.p.has_versions_table()
        self.totals: dict[str, int] = defaultdict(int)

    def handle(self, events: Iterable[dict[str, Any]]) -> dict[str, Any]:
        t0 = time.time()
        version = now_us()
        affected: dict[str, set[str]] = defaultdict(set)
        vdocs: dict[str, dict[str, Any]] = {}       # version documents to write, by vid
        derived: list[tuple[str, str, str, dict[str, Any] | None, int]] = []  # (table, id, commit time, row or None, lsn)
        gone_docs: set[str] = set()
        seq = lsn = n = 0
        epoch = last_ts = None
        purged = False
        floor = int(self.es.checkpoint().get("history_floor_lsn") or 0)
        for ev in events:
            if not ev or "source" not in ev:
                continue  # heartbeats, schema-change notices
            n += 1
            src, op = ev["source"], ev.get("op")
            table = src.get("table") or ""
            after, before = _decode(ev.get("after")), _decode(ev.get("before"))
            lsn = max(lsn, int(src.get("lsn") or 0))
            last_ts = src.get("ts_ms") or ev.get("ts_ms") or last_ts
            if table == "cdc_marks":
                if after:
                    epoch, seq = after.get("epoch") or "", int(after.get("seq") or 0)  # the stream is ordered: the last marker is the newest
                continue
            if table == "versions":
                if not after:
                    continue  # history is never deleted; a prune of old rows in Postgres must not remove it here
                if "data" not in after:
                    # A version is updated once, to close it. Postgres then leaves a large unchanged `data` out of the
                    # log record, so the row is read instead; the document is never rebuilt from half an event.
                    full = self.p.by_ids(S.versions, [after["vid"]], "vid")
                    if not full:
                        continue
                    after = {**full[0], **after}
                data = after.get("data") if isinstance(after.get("data"), dict) else {}
                kind, id_ = after["kind"], after["id"]
                vdocs[after["vid"]] = self.p.version_doc(kind, id_, after["vid"], data, after.get("valid_from"), after.get("valid_to"),
                                                         after.get("tx_from"), after.get("tx_to"), author=after.get("author"),
                                                         author_kind=after.get("author_kind"), reason=after.get("reason"),
                                                         prev_vid=after.get("prev_vid"), lsn=int(src.get("lsn") or 0))
                row = {**data, ("target_id" if kind == "review_tags" else "id"): id_}
                table, after, before = kind, row, None
            row = after or before or {}
            for kind, ids in self.p.affected(table, row, before if after else None).items():
                affected[kind] |= ids
            if op == "d" and table == "documents" and row.get("id"):
                gone_docs.add(row["id"])
            if op == "d" and table == "blobs":
                purged = True  # source text was erased: no read model of a past point may keep a copy
            if not self.native_versions and table in VERSIONED:
                pk = row.get("target_id") if table == "review_tags" else row.get("id")
                if pk and int(src.get("lsn") or 0) > floor:  # older than the rows the history was last rebuilt from: already in it
                    derived.append((table, pk, _commit_time(src, ev.get("ts_ms")), after if op != "d" else None, int(src.get("lsn") or 0)))
        if affected.get("facts"):  # an edited fact may have pointed at other entities before: their counts change too
            old = self.es.mget("facts", sorted(affected["facts"]), ["ends", "doc_ids"])
            affected["entities"] |= {e for d in old.values() for e in d.get("ends") or []}
            affected["documents"] |= {x for d in old.values() for x in d.get("doc_ids") or []}
        for doc_id in gone_docs:  # a deleted source takes its passages with it; its facts follow as their own rows change
            self.es.delete_by("chunks", {"term": {"doc_id": doc_id}})
        stats = self.search.apply(affected, version)
        if purged:
            self.search.asof.drop_all()
        if derived:
            vdocs.update(self._derive(derived))
        if vdocs:
            stats["versions"] = self.es.bulk("versions", list(vdocs.values()), version=version)
        touched = [k for k in stats]
        if n:
            self.es.refresh(touched)
            mark = {"epoch": epoch, "seq": seq} if epoch is not None else {}
            self.es.set_checkpoint(lsn=lsn, event_ts_ms=last_ts, applied_at=S.now(), batch_events=n, **mark)
        for k, s in stats.items():
            self.totals[k] += s["indexed"] + s["deleted"]
        self.totals["events"] += n
        return {"events": n, "seq": seq, "written": stats, "took_ms": round((time.time() - t0) * 1000, 1)}

    def _derive(self, changes: list[tuple[str, str, str, dict[str, Any] | None, int]]) -> dict[str, dict[str, Any]]:
        """Transaction-time history from the stream: close the open version of each changed row, open the new one."""
        keys = sorted({f"{t}:{i}" for t, i, *_ in changes})
        latest: dict[str, dict[str, Any]] = {}  # the newest version of each row, open or closed
        for i in range(0, len(keys), 500):
            r = self.es.search("versions", {"size": 500, "query": {"terms": {"key": keys[i:i + 500]}}, "collapse": {"field": "key"},
                                            "sort": [{"lsn": {"order": "desc", "missing": "_last"}}, {"tx_from": "desc"}]})
            latest.update({h["_source"]["key"]: h["_source"] for h in r["hits"]["hits"]})
        open_ = {k: d for k, d in latest.items() if d.get("current")}
        seen = {k: max(int(d.get("lsn") or 0), int(d.get("closed_lsn") or 0)) for k, d in latest.items()}
        out: dict[str, dict[str, Any]] = {}
        for table, id_, at, row, lsn in changes:
            key = f"{table}:{id_}"
            if lsn <= seen.get(key, -1):
                continue  # a replayed event: this state is already recorded
            seen[key] = lsn
            prev = open_.pop(key, None)
            if prev is not None:
                closed = {**prev, "tx_to": at, "current": False, "closed_lsn": lsn, "tx": {**prev["tx"], "lt": at} if at > prev["tx"]["gte"] else prev["tx"]}
                out[closed["vid"]] = closed
            if row is not None:
                doc = self.p.version_doc(table, id_, f"{key}:{lsn}", row, row.get("valid_from"), row.get("valid_to"), at, None, lsn=lsn,
                                         prev_vid=prev["vid"] if prev else None)
                out[doc["vid"]] = doc
                open_[key] = doc
        return out


def ensure_topic(bootstrap: str, topic: str = TOPIC, wait: float = 30.0) -> bool:
    """Create the change topic (one partition: the order of events is the order of commits) if it is not there yet.
    Debezium creates it only with the first change, and a consumer that subscribes before that is never assigned it."""
    from confluent_kafka import KafkaException
    from confluent_kafka.admin import AdminClient, NewTopic

    admin = AdminClient({"bootstrap.servers": bootstrap})
    if topic in admin.list_topics(timeout=wait).topics:
        return False
    try:
        admin.create_topics([NewTopic(topic, num_partitions=1, replication_factor=int(os.environ.get("ONTOSVC_CDC_REPLICATION", "1")))])[topic].result(wait)
    except KafkaException as e:
        if "TOPIC_ALREADY_EXISTS" not in str(e):
            raise
        return False
    return True


def run(search: Search, bootstrap: str, topic: str = TOPIC, group: str = "onto-projector", batch: int = 500, linger: float = 0.05,
        max_batches: int | None = None, idle_exit: float | None = None, log: Any = print, stop: Any = None, start_at: str = "earliest",
        ready: Any = None) -> dict[str, int]:
    """Consume the change topic and apply it, batch by batch. Offsets are committed after the batch is in Elasticsearch,
    so a crash replays the last batch, which is harmless."""
    from confluent_kafka import Consumer  # optional dependency: pip install "ontosvc[cdc]"

    ensure_topic(bootstrap, topic)
    syncer = Syncer(search)
    c = Consumer({"bootstrap.servers": bootstrap, "group.id": group, "enable.auto.commit": False, "auto.offset.reset": start_at})
    c.subscribe([topic], on_assign=lambda *_: ready.set() if ready is not None else None)
    done, idle_since = 0, time.time()
    try:
        while (max_batches is None or done < max_batches) and not (stop is not None and stop.is_set()):
            msgs = c.consume(batch, timeout=0.25)
            if msgs:
                end = time.time() + linger
                while len(msgs) < batch and time.time() < end:  # gather the rest of a burst into one bulk write
                    msgs += c.consume(batch - len(msgs), timeout=0.02)
            events = []
            for m in msgs:
                if m.error():
                    log(f"kafka: {m.error()}")
                elif m.value():
                    events.append(json.loads(m.value()))
            if not events:
                if idle_exit is not None and time.time() - idle_since > idle_exit:
                    break
                continue
            for attempt in range(6):
                try:
                    res = syncer.handle(events)
                    break
                except Exception as e:  # Elasticsearch or Postgres briefly away: keep the batch, try again
                    if attempt == 5:
                        raise
                    log(f"apply failed ({e}); retrying in {2 ** attempt}s")
                    time.sleep(2 ** attempt)
            c.commit(asynchronous=False)
            done += 1
            idle_since = time.time()
            log(f"applied {res['events']} events in {res['took_ms']} ms: " +
                ", ".join(f"{k} +{v['indexed']} -{v['deleted']}" for k, v in res["written"].items()))
    finally:
        c.close()
    return dict(syncer.totals)
