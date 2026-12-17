"""Files dropped on the workbench: accepted at once, read and extracted in the background.

Nothing waits for a person. The upload is answered as soon as the bytes are stored; one worker then reads the file,
stores it as a source revision, lets discovery look for new classes and properties in it, and extracts facts from it.
What it produces is live immediately and carries the UNREVIEWED tag like everything else the agents write.

The state of an upload is a row in `runs` (kind `upload`), written through the store like every other row, so it has
history on both time axes and reaches Elasticsearch with the change stream. The stage of the work is in `stats.stage`:

    queued -> reading -> schema -> facts -> done        (or failed, with a reason a person can act on)
"""
from __future__ import annotations

import hashlib
import logging
import os
import queue
import re
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from . import files as F
from . import ingest as I
from . import store as S
from .service import Service
from .store import now

log = logging.getLogger("ontosvc.uploads")
ACTIVE = ("queued", "running")


def clean_name(name: str) -> str:
    name = re.split(r"[\\/]", name.strip())[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    return name[-200:] or "file"


class Uploads:
    def __init__(self, svc: Service, spool: str | Path | None = None):
        self.svc, self.st = svc, svc.store
        self.max_bytes = svc.settings.upload_max_mb * 1024 * 1024
        self.spool = Path(spool or svc.settings.upload_dir or Path(os.environ.get("ONTOSVC_STATE_DIR", ".ontosvc")) / "uploads")
        self._q: queue.Queue[str] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.gather_s = 0.3  # files dropped together are read as one batch: one discovery run, one extraction run

    # ---- accepting -------------------------------------------------------------------------------------------
    def accept(self, name: str, data: bytes, by: str = "", modified: str | None = None) -> dict[str, Any]:
        """Store the bytes and queue the work. Returns the upload as the UI shows it."""
        name = clean_name(name)
        if F.kind_of(name) is None:
            raise ValueError(f"{name}: this kind of file is not read. Drop {', '.join(s[1:] for s in F.SUPPORTED)}.")
        if not data:
            raise ValueError(f"{name} is empty.")
        if len(data) > self.max_bytes:
            raise OverflowError(f"{name} is larger than {self.svc.settings.upload_max_mb} MB.")
        params = {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "by": by or "someone",
                  "ref": f"upload:{name}", "modified": modified}
        with self.st.acting("human", params["by"], f"dropped {name}"):
            rid = self.st.insert(S.runs, kind="upload", status="queued", params=params, stats={"stage": "queued"}, started_at=now())
        self.spool.mkdir(parents=True, exist_ok=True)
        (self.spool / rid).write_bytes(data)
        self._enqueue(rid)
        return self.get(rid)

    def _enqueue(self, rid: str) -> None:
        self._q.put(rid)
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="ontosvc-uploads", daemon=True)
                self._thread.start()

    def recover(self) -> int:
        """After a restart: pick up what was accepted but not finished."""
        n = 0
        for r in self.st.rows(S.runs, S.runs.c.kind == "upload", S.runs.c.status.in_(ACTIVE), order=S.runs.c.started_at):
            if (self.spool / r["id"]).exists() or (r["stats"] or {}).get("doc_id"):
                self._enqueue(r["id"])
                n += 1
            else:
                self._finish(r["id"], "failed", error="The service restarted before this file was read. Drop it again.")
        return n

    def idle(self) -> bool:
        return self._q.unfinished_tasks == 0

    def wait(self, timeout: float = 60.0) -> bool:
        end = time.monotonic() + timeout
        while not self.idle() and time.monotonic() < end:
            time.sleep(0.02)
        return self.idle()

    # ---- the worker ------------------------------------------------------------------------------------------
    def _loop(self) -> None:
        while True:
            ids = [self._q.get()]
            time.sleep(self.gather_s)
            while len(ids) < 50:
                try:
                    ids.append(self._q.get_nowait())
                except queue.Empty:
                    break
            try:
                self.process(ids)
            except Exception as e:  # noqa: BLE001  the worker must outlive any one batch
                log.exception("upload batch failed")
                for rid in ids:
                    r = self.st.get(S.runs, rid)
                    if r and r["status"] in ACTIVE:
                        self._finish(rid, "failed", error=f"Something went wrong while reading this file ({type(e).__name__}: {e}).")
            finally:
                for _ in ids:
                    self._q.task_done()

    def _set(self, rid: str, status: str | None = None, **stats: Any) -> None:
        r = self.st.get(S.runs, rid)
        if r is None:
            return
        vals: dict[str, Any] = {"stats": {**(r["stats"] or {}), **stats}}
        if status:
            vals["status"] = status
        self.st.update(S.runs, S.runs.c.id == rid, **vals)

    def _finish(self, rid: str, status: str, error: str | None = None, **stats: Any) -> None:
        r = self.st.get(S.runs, rid)
        if r is None:
            return
        self.st.update(S.runs, S.runs.c.id == rid, status=status, error=error, finished_at=now(),
                       stats={**(r["stats"] or {}), **stats, "stage": status})
        (self.spool / rid).unlink(missing_ok=True)

    def _counts(self, doc_id: str) -> dict[str, int]:
        facts = {e["target_id"] for e in self.st.rows(S.evidence, S.evidence.c.doc_id == doc_id, S.evidence.c.target_kind == "assertion")}
        ents = {m["entity_id"] for m in self.st.rows(S.mentions, S.mentions.c.doc_id == doc_id)}
        return {"facts": len(facts), "entities": len(ents)}

    def _read(self, rid: str) -> str | None:
        """Parse one file and store it as a source. Returns the document to extract from, or None when there is nothing to do."""
        run = self.st.get(S.runs, rid)
        assert run is not None
        p, known = run["params"] or {}, (run["stats"] or {}).get("doc_id")
        path = self.spool / rid
        self._set(rid, "running", stage="reading")
        if known and not path.exists():  # read before a restart; only the extraction is left
            return known
        raw = F.parse_bytes(p["name"], path.read_bytes(), ref=p["ref"])
        date, source = raw.meta.get("date"), "document"
        if not date and p.get("modified"):
            date, source = str(p["modified"])[:10], "file"
        if not date:
            date, source = now()[:10], "upload"
        raw.meta = {**raw.meta, "date": str(date)[:10], "date_source": source,
                    "upload": {"name": p["name"], "size": p["size"], "sha256": p["sha256"], "by": p["by"], "at": run["started_at"], "kind": F.kind_of(p["name"])}}
        prev = self.st.rows(S.documents, S.documents.c.source_ref == raw.source_ref, order=S.documents.c.revision.desc(), limit=1)
        with self.st.acting("human", p["by"], f"dropped {p['name']}"):
            doc_id = I.ingest(self.st, raw, self.svc.redactor)
        doc = self.st.get(S.documents, doc_id)
        assert doc is not None
        info = {"doc_id": doc_id, "title": doc["title"], "source_type": doc["source_type"], "revision": doc["revision"],
                "chars": len(doc["body"]), "pages": raw.meta.get("pages") or raw.meta.get("slides")}
        path.unlink(missing_ok=True)
        if prev and prev[0]["id"] == doc_id and doc["status"] == "extracted":
            self._finish(rid, "done", duplicate=True, **info, **self._counts(doc_id))
            return None
        self._set(rid, **info)
        return doc_id

    def process(self, ids: list[str]) -> None:
        ready: list[tuple[str, str]] = []
        for rid in ids:
            try:
                doc_id = self._read(rid)
                if doc_id:
                    ready.append((rid, doc_id))
            except F.Unreadable as e:
                self._finish(rid, "failed", error=str(e))
            except Exception as e:  # noqa: BLE001  one bad file must not stop the others in the batch
                log.exception("could not read upload %s", rid)
                self._finish(rid, "failed", error=f"This file could not be read ({type(e).__name__}: {str(e)[:200]}).")
        if not ready:
            return
        docs = list(dict.fromkeys(d for _, d in ready))
        # Sources that were stored earlier but never read (no ontology at the time, or a run that failed) ride along.
        waiting = [d for d in self.svc._latest_docs(None, only_new=True) if d not in docs]
        cold = not self.st.ontology().active_classes()
        note = None
        if self.svc.settings.upload_discovery:
            for rid, _ in ready:
                self._set(rid, stage="schema")
            # With no ontology yet, a single file rarely repeats itself enough to propose one: look at everything unread.
            d = self.svc.run("discovery", doc_ids=docs + waiting if cold else docs, origin="upload")
            for rid, _ in ready:
                self._set(rid, discovery_run=d["id"])
            if d["status"] != "done":
                note = "The ontology could not be updated from this file; facts were extracted with the ontology as it was."
                log.warning("discovery after upload failed: %s", (d["error"] or "").split("\n")[0])
        if not self.st.ontology().active_classes():
            for rid, _ in ready:
                self._finish(rid, "done", pending=True, facts=0, entities=0, note=(
                    "Stored, not read yet. There is no ontology, and the files so far do not repeat themselves enough to propose one. "
                    "It is read as soon as more files arrive or you add classes."))
            return
        for rid, _ in ready:
            self._set(rid, stage="facts")
        pop = self.svc.run("population", doc_ids=docs + waiting, origin="upload")
        if pop["status"] != "done":
            first = (pop["error"] or "extraction failed").split("\n")[0]
            for rid, _ in ready:
                self._finish(rid, "failed", error=f"The file was stored, but extraction failed: {first}", population_run=pop["id"])
            return
        for rid, doc_id in ready:
            self._finish(rid, "done", population_run=pop["id"], **self._counts(doc_id), **({"note": note} if note else {}))

    # ---- reads -----------------------------------------------------------------------------------------------
    def view(self, r: dict[str, Any]) -> dict[str, Any]:
        p, s = r["params"] or {}, r["stats"] or {}
        stage = s.get("stage") or r["status"]
        if r["status"] == "running" and stage == "facts" and s.get("doc_id"):
            d = self.st.get(S.documents, s["doc_id"])
            if d and d["status"] == "extracted":
                stage = "linking"  # its facts are in; the batch is finishing (other files, duplicates, summaries)
        if s.get("pending") and s.get("doc_id"):  # stored while there was no ontology; a later batch may have read it since
            d = self.st.get(S.documents, s["doc_id"])
            if d and d["status"] in ("extracted", "superseded"):
                s = {**s, "pending": False, "note": None, **self._counts(s["doc_id"])}
        return {"id": r["id"], "name": p.get("name"), "size": p.get("size"), "kind": F.kind_of(p.get("name") or ""), "by": p.get("by"),
                "at": r["started_at"], "finished_at": r["finished_at"], "status": r["status"], "stage": stage,
                "doc_id": s.get("doc_id"), "title": s.get("title"), "source_type": s.get("source_type"), "revision": s.get("revision"),
                "pages": s.get("pages"), "chars": s.get("chars"), "facts": s.get("facts"), "entities": s.get("entities"),
                "duplicate": bool(s.get("duplicate")), "pending": bool(s.get("pending")), "note": s.get("note"), "error": (r["error"] or "").split("\n")[0] or None}

    def get(self, rid: str) -> dict[str, Any]:
        r = self.st.get(S.runs, rid)
        if r is None or r["kind"] != "upload":
            raise KeyError(rid)
        return self.view(r)

    def list(self, ids: list[str] | None = None, limit: int = 30) -> dict[str, Any]:
        where = [S.runs.c.kind == "upload"] + ([S.runs.c.id.in_(ids)] if ids else [])
        rows = self.st.rows(S.runs, *where, order=S.runs.c.started_at.desc(), limit=limit)
        return {"items": [self.view(r) for r in rows], "accepts": [s[1:] for s in F.SUPPORTED], "max_mb": self.svc.settings.upload_max_mb,
                "backend": self.svc.backend.name}


def build_router(svc: Service, dep: list[Any]) -> tuple[APIRouter, Uploads]:
    up = Uploads(svc)
    r = APIRouter(prefix="/ui/uploads", dependencies=dep, tags=["workbench"])

    @r.post("", status_code=202)
    async def add(request: Request, name: str = Query(description="File name with its extension; the extension decides how the file is read."),
                  modified: str | None = Query(default=None, description="Last-modified day of the file (YYYY-MM-DD); dates the source when the file itself carries no date.")) -> dict[str, Any]:
        """Hand over one file: the request body is the file itself. Answers at once; reading and extraction go on in the background."""
        size = request.headers.get("content-length", "")
        if size.isdigit() and int(size) > up.max_bytes:
            raise HTTPException(413, f"{clean_name(name)} is larger than {svc.settings.upload_max_mb} MB.")
        data = await request.body()
        by = unquote(request.headers.get("x-ontosvc-actor", ""))
        if modified and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", modified):
            modified = None
        try:
            return await run_in_threadpool(up.accept, name, data, by, modified)
        except OverflowError as e:
            raise HTTPException(413, str(e)) from e
        except ValueError as e:
            raise HTTPException(415 if "kind of file" in str(e) else 400, str(e)) from e

    @r.get("")
    def recent(ids: str = "", limit: int = 30) -> dict[str, Any]:
        return up.list([i for i in ids.split(",") if i] or None, min(limit, 200))

    @r.get("/{upload_id}")
    def one(upload_id: str) -> dict[str, Any]:
        try:
            return up.get(upload_id)
        except KeyError as e:
            raise HTTPException(404, "no such upload") from e

    try:
        up.recover()
    except Exception:  # noqa: BLE001  never keep the API from starting
        log.exception("could not recover unfinished uploads")
    return r, up
