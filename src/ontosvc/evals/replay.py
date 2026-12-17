"""A demo corpus whose knowledge has a past.

The temporal demo reads 80 dated calls in a few seconds, so every fact was learned "today" and a question such as
"what did we believe in March?" has nothing to look back on. Here the same calls are read with the clock set to the
morning after each call took place, so the transaction axis spans the same months as the calls. The five oldest
calls still turn up last (old recordings found late), which is what makes past belief differ from present belief.
"""
from __future__ import annotations

import contextlib
import datetime as dt
from typing import Any, Iterator

from .. import store as S
from . import temporal as TE


@contextlib.contextmanager
def clock(tx: dt.datetime) -> Iterator[None]:
    """Every version written inside carries this transaction time. For seeding demos and tests only: transaction
    time is otherwise the moment of the write, and callers must keep the times they give in increasing order."""
    tok = S._actor.set({"author_kind": "system", "author": "replay", "reason": None, "tx": S.bt.micros(tx)})
    try:
        yield
    finally:
        S._actor.reset(tok)


def read_dated(svc: Any, late: int = 5) -> dict[str, Any]:
    """Read the temporal world call by call, each one learned at 09:00 UTC the day after it took place."""
    docs = sorted(TE.build_world()["docs"], key=lambda d: (d["date"], d["ref"]))
    at = dt.datetime.fromisoformat(docs[0]["date"] + "T09:00:00+00:00") - dt.timedelta(days=5)
    with clock(at):
        run = TE.Run(svc.backend, svc)  # the seed schema is on record before the first call
    for d in docs[late:] + docs[:late]:
        at = max(dt.datetime.fromisoformat(d["date"] + "T09:00:00+00:00") + dt.timedelta(days=1), at + dt.timedelta(hours=1))
        with clock(at):
            run.read(d)
    ax = svc.store.temporal.axes()
    return {"calls": len(docs), "versions": ax["versions"], "learned_from": ax["tx"]["min"], "learned_to": ax["tx"]["max"]}
