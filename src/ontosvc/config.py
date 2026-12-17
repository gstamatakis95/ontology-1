"""Settings from the environment. Nothing here holds a secret: model credentials are resolved by the SDK."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any


@dataclass
class Settings:
    database_url: str = "sqlite:///ontosvc.db"
    backend: str = "heuristic"  # heuristic | claude
    api_token: str | None = None  # optional bearer token for the HTTP API
    commit_threshold: float = 0.75  # below this a fact is flagged for a look (incremental) or held (gated)
    review_mode: str = "incremental"  # incremental: apply at once, people correct afterwards | gated: hold for review
    es_url: str | None = None  # Elasticsearch for reads and search; unset means in-process reads from the database
    upload_max_mb: int = 50  # the largest file the workbench accepts by drag and drop
    upload_dir: str = ""  # where a dropped file waits until it is read; default <ONTOSVC_STATE_DIR>/uploads
    upload_discovery: bool = True  # look for new classes and properties in a dropped file before extracting from it

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(database_url=os.environ.get("ONTOSVC_DATABASE_URL", "sqlite:///ontosvc.db"),
                   backend=os.environ.get("ONTOSVC_BACKEND", "heuristic"),
                   api_token=os.environ.get("ONTOSVC_API_TOKEN") or None,
                   commit_threshold=float(os.environ.get("ONTOSVC_COMMIT_THRESHOLD", "0.75")),
                   review_mode=os.environ.get("ONTOSVC_REVIEW_MODE", "incremental"),
                   es_url=os.environ.get("ONTOSVC_ES_URL") or None,
                   upload_max_mb=int(os.environ.get("ONTOSVC_UPLOAD_MAX_MB", "50")),
                   upload_dir=os.environ.get("ONTOSVC_UPLOAD_DIR", ""),
                   upload_discovery=os.environ.get("ONTOSVC_UPLOAD_DISCOVERY", "1").lower() not in ("0", "false", "no", "off"))


def make_backend(name: str = "heuristic", **kw: Any) -> Any:
    if name == "heuristic":
        from .backends.heuristic import HeuristicBackend

        return HeuristicBackend()
    if name == "claude":
        from .backends.claude import ClaudeBackend, ClaudeConfig

        cfg = ClaudeConfig.from_env()
        for k, v in kw.items():
            setattr(cfg, k, v)
        return ClaudeBackend(cfg)
    raise ValueError(f"unknown backend {name!r} (heuristic, claude)")
