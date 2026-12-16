"""Runner for the public benchmarks: `ontosvc bench run <name> --split dev|test`.

Splits. "dev" is the tuning split of each benchmark and may be run as often as needed. "test" is the reported
split: it is run once per frozen configuration, and the result file records the code version it ran on.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from .common import dump

OUT = Path("eval_results/bench")
FULL = Path("runs/bench-full")


def _git() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def _backend(name: str) -> Any:
    if name == "claude":
        from ...backends.claude import ClaudeBackend

        return ClaudeBackend()
    from ...backends.heuristic import HeuristicBackend

    return HeuristicBackend()


def run(name: str, split: str = "dev", n: int | None = None, backend: str = "claude", setting: str = "", seed: int = 13,
        out: Path = OUT, log: Callable[[str], None] = print, tag: str = "") -> dict[str, Any]:
    from . import registry

    spec = registry.BENCHMARKS[name]
    be = _backend(backend)
    t0 = time.time()
    res = spec["run"](be, split=split, n=n if n is not None else spec["default_n"][split], seed=seed, setting=setting or spec["settings"][0], log=log)
    res.update({"benchmark": name, "split": split, "setting": setting or spec["settings"][0], "backend": be.name, "seed": seed,
                "code": _git(), "seconds": round(time.time() - t0, 1), "usage": be.usage.model_dump(),
                "failures": getattr(be, "failures", [])[:20], "license": spec["license"],
                "config": {"models": getattr(getattr(be, "cfg", None), "models", None), "effort": getattr(getattr(be, "cfg", None), "effort", None),
                           "gleanings": getattr(getattr(be, "cfg", None), "gleanings", None)}})
    fname = f"{name}-{res['setting']}-{split}{('-' + tag) if tag else ''}-{backend}.json"
    path = out / fname
    # Scores go to the results directory. Predictions quote the benchmark text, which is not ours to redistribute,
    # so the full record stays in a local directory that is not committed (the audit reads it from there).
    dump(FULL / fname, res)
    dump(path, {k: v for k, v in res.items() if k not in ("predictions", "induced")})
    log(f"{name}/{res['setting']}/{split}: {res.get('headline')}  cost ${be.usage.cost_usd:.2f}  -> {path}")
    return res
