"""Active learning for review: which unchecked fact is most worth a person's minute, and what the service
learns from every accept, reject and edit.

Three pieces, all without a model call:

  Learner      a Bayesian logistic model of "would a reviewer keep this fact". It starts as the out-of-the-box
               confidence and moves with every verdict. Besides the pipeline signals it has one effect per
               property, per wording of a property and per class, shrunk towards zero, so three rejections of
               one wording lower every other fact with that wording and leave the rest alone. The Laplace
               approximation gives the model's own doubt about each prediction.
  acquisition  the review order. Each unchecked fact is scored by the chance it is wrong times what hangs on it,
               by how much one verdict on it would teach the model about the other unchecked facts (expected
               reduction of their predictive variance), and by trouble that is already known. The first page is
               picked greedily, each pick treated as answered, so a page is not fifteen copies of one question.
  Active       the part that touches the store: reads verdicts, records what the service believed just before
               each one, refits, writes the new confidence on unchecked agent facts, and answers the UI.

Nothing here blocks anything. Facts are live from the start; a verdict only changes what is shown first and how
sure the service says it is about the rest.
"""
from __future__ import annotations

import hashlib
import math
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

import numpy as np

from .population import Calibrator

DENSE = ("bias", "stated", "verified", "support", "signature", "pronoun", "type_inferred", "table", "hedged", "violation", "clash", "picked")
# Prior precision of each weight. The stated confidence starts with weight one and the rest at zero, so before
# anyone has reviewed anything the model repeats the out-of-the-box confidence exactly.
PRECISION = {"bias": 8.0, "stated": 8.0, "dense": 4.0, "prop": 0.3, "pred": 0.3, "cls": 6.0, "picked": 0.5}
MODERATE = 0.0  # 1 pulls a prediction towards one half by the model's own doubt (the probit approximation); 0 shows the plain estimate
HERMITE_X, HERMITE_W = np.polynomial.hermite.hermgauss(12)


@dataclass
class Weights:
    """How the three parts of the review score are mixed (they sum to one)."""
    fix: float = 0.70
    learn: float = 0.20
    risk: float = 0.10
    impact_floor: float = 0.5  # a wrong fact on a quiet entity still counts this much of one on the busiest
    learn_scale: float = 3.0  # logit variance removed from the rest of the queue at which the learn part reaches 63%
    spot_every: int = 5  # every n-th place in the queue goes to a fact drawn at random, 0 for none (see acquisition)


def _sigmoid(z: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def prior_of(features: dict[str, Any]) -> float:
    """The out-of-the-box confidence: what the pipeline says before anyone has reviewed anything."""
    return float(min(0.99, max(0.01, Calibrator.prior(features or {}))))


def groups_of(row: dict[str, Any]) -> list[str]:
    f = row.get("features") or {}
    prop = row.get("property_id") or "?"
    out = [f"prop:{prop}", f"pred:{prop}|{f.get('predicate') or ''}"]
    if row.get("class_id"):
        out.append(f"cls:{row['class_id']}")
    return out


def dense_of(row: dict[str, Any]) -> list[float]:
    f = row.get("features") or {}
    p0 = prior_of(f)
    return [1.0, math.log(p0 / (1 - p0)), 1.0 if f.get("verified", True) else 0.0, math.log(max(1, f.get("support", 1))),
            1.0 if f.get("mapped_by") == "signature" else 0.0, 1.0 if f.get("pronoun") else 0.0,
            1.0 if f.get("type_inferred") else 0.0, 1.0 if f.get("table") else 0.0,
            0.0 if (row.get("assertion_status") or "asserted") == "asserted" else 1.0,
            1.0 if f.get("violations") else 0.0, 1.0 if row.get("clash") else 0.0, 0.0]


def lottery(ids: Iterable[str]) -> list[str]:
    """Every fact in one fixed random order (by a hash of its id). Spot checks work through it from the front."""
    return sorted(ids, key=lambda i: hashlib.sha256(str(i).encode()).hexdigest())


def spot_sample(all_ids: Iterable[str], labelled: set[str]) -> set[str]:
    """The reviewed facts that form a fair random sample of everything: the front of the lottery order as far as
    every fact in it has a verdict. Whether a fact is in it depends on its id alone, not on why it was reviewed."""
    out: set[str] = set()
    for i in lottery(all_ids):
        if i not in labelled:
            break
        out.add(i)
    return out


@dataclass
class Learner:
    """Bayesian logistic regression with a Gaussian prior, fitted by Newton steps, with the Laplace covariance."""
    vocab: dict[str, int] = field(default_factory=dict)
    w: np.ndarray = field(default_factory=lambda: np.zeros(0))
    cov: np.ndarray = field(default_factory=lambda: np.zeros((0, 0)))
    n: int = 0

    @staticmethod
    def vocabulary(rows: Iterable[dict[str, Any]]) -> dict[str, int]:
        names = sorted({g for r in rows for g in groups_of(r)})
        return {g: len(DENSE) + i for i, g in enumerate(names)}

    def design(self, rows: list[dict[str, Any]]) -> np.ndarray:
        X = np.zeros((len(rows), len(DENSE) + len(self.vocab)))
        for i, r in enumerate(rows):
            X[i, :len(DENSE)] = dense_of(r)
            for g in groups_of(r):
                j = self.vocab.get(g)
                if j is not None:
                    X[i, j] = 1.0
        return X

    def _prior(self) -> tuple[np.ndarray, np.ndarray]:
        d = len(DENSE) + len(self.vocab)
        m, lam = np.zeros(d), np.full(d, PRECISION["dense"])
        m[1] = 1.0
        lam[0], lam[1], lam[DENSE.index("picked")] = PRECISION["bias"], PRECISION["stated"], PRECISION["picked"]
        for g, j in self.vocab.items():
            lam[j] = PRECISION[g.split(":", 1)[0]]
        return m, lam

    @classmethod
    def fit(cls, labelled: list[tuple[dict[str, Any], bool]], pool: Iterable[dict[str, Any]] = (), spot: set[str] | None = None) -> "Learner":
        """`labelled` are (fact, kept by the reviewer); `pool` are facts whose groups the model should know about
        even though nobody has judged one yet (it stays maximally unsure about those). `spot` are the ids of the
        labelled facts that are a fair random sample (spot_sample). The others were looked at because something
        made them suspicious, so as a group they are wrong more often than the facts nobody picked; they get an
        offset of their own ("picked"), which predictions for unchecked facts do not carry. Without it the
        baseline sinks with every wrong fact the queue finds."""
        me = cls(vocab=cls.vocabulary([*(r for r, _ in labelled), *pool]), n=len(labelled))
        m, lam = me._prior()
        w = m.copy()
        H = np.diag(lam)
        if labelled:
            X = me.design([r for r, _ in labelled])
            X[:, DENSE.index("picked")] = [0.0 if spot is not None and r["id"] in spot else 1.0 for r, _ in labelled]
            y = np.array([1.0 if ok else 0.0 for _, ok in labelled])
            for _ in range(40):
                p = _sigmoid(X @ w)
                H = (X * (p * (1 - p))[:, None]).T @ X + np.diag(lam)
                step = np.linalg.solve(H, X.T @ (p - y) + lam * (w - m))
                w = w - step
                if float(np.abs(step).max()) < 1e-7:
                    break
            p = _sigmoid(X @ w)
            H = (X * (p * (1 - p))[:, None]).T @ X + np.diag(lam)
        me.w, me.cov = w, np.linalg.inv(H)
        return me

    def predict(self, rows: list[dict[str, Any]], X: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """(probability a reviewer keeps it, mean logit, variance of the logit)."""
        if not rows:
            z = np.zeros(0)
            return z, z, z
        X = self.design(rows) if X is None else X
        mu = X @ self.w
        var = np.einsum("ij,jk,ik->i", X, self.cov, X)
        return _sigmoid(mu / np.sqrt(1 + MODERATE * math.pi * var / 8)), mu, var

    def weight(self, name: str) -> tuple[float, float]:
        """Mean and standard deviation of one group effect (0, prior sd when the group is unknown)."""
        j = self.vocab.get(name)
        if j is None:
            return 0.0, 1 / math.sqrt(PRECISION[name.split(":", 1)[0]])
        return float(self.w[j]), float(math.sqrt(max(0.0, self.cov[j, j])))


def information(mu: np.ndarray, var: np.ndarray) -> np.ndarray:
    """Mutual information, in bits, between a fact's verdict and the model (how much the model itself is unsure,
    as opposed to the fact simply being a coin toss). Gauss-Hermite quadrature over the logit."""
    def h(p: np.ndarray) -> np.ndarray:
        p = np.clip(p, 1e-9, 1 - 1e-9)
        return -(p * np.log2(p) + (1 - p) * np.log2(1 - p))

    z = mu[:, None] + np.sqrt(2 * np.maximum(var, 0))[:, None] * HERMITE_X[None, :]
    p = _sigmoid(z)
    wts = HERMITE_W / math.sqrt(math.pi)
    return np.maximum(0.0, h(p @ wts) - h(p) @ wts)


def acquisition(model: Learner, rows: list[dict[str, Any]], wts: Weights | None = None, greedy: int = 40) -> list[dict[str, Any]]:
    """Order unchecked facts for review. Each row needs `impact` and `risk` in 0..1 (as the team queue computes
    them) next to what the learner reads. Returns one dict per row, best first:
    id, score 0..100, p (chance a reviewer keeps it), sd (the model's doubt, on the logit), parts, teaches."""
    wts = wts or Weights()
    if not rows:
        return []
    X = model.design(rows)
    p, mu, var = model.predict(rows, X)
    noise = 1.0 / np.clip(p * (1 - p), 1e-4, None)  # what one verdict is worth on the logit scale
    impact = np.array([float(r.get("impact") or 0.0) for r in rows])
    risk = np.clip(np.array([float(r.get("risk") or 0.0) for r in rows]), 0, 1)
    fix = (1 - p) * (wts.impact_floor + (1 - wts.impact_floor) * impact)

    def learn_of(cov: np.ndarray, alive: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        G = X @ cov  # row j: covariance of logit j with every weight
        v = np.einsum("ij,ij->i", G, X)
        M = (G[alive].T @ G[alive])  # sum over the facts still unchecked
        removed = ((X @ M) * X).sum(axis=1) - v ** 2  # variance removed from the others by one verdict here
        return np.maximum(0.0, removed) / (v + noise), v, G

    alive = np.ones(len(rows), dtype=bool)
    gain, v, G = learn_of(model.cov, alive)
    learn = 1 - np.exp(-gain / wts.learn_scale)
    score = wts.fix * fix + wts.learn * learn + wts.risk * risk
    # how many other unchecked facts one verdict here is expected to move by a visible amount (0.25 on the logit)
    shift = np.abs(G @ X.T) / np.sqrt(v + noise)[None, :]  # [j, i]: expected |move| of j after a verdict on i
    np.fill_diagonal(shift, 0.0)
    teaches = (shift * math.sqrt(2 / math.pi) >= 0.25).sum(axis=0)

    order: list[int] = []
    cov = model.cov.copy()
    cur_learn = learn.copy()
    shown = score.copy()  # what a pick scored when it was picked: later picks are worth less once earlier ones are answered
    # Spot checks. A queue that only shows what it expects to be wrong never finds out how right the rest is, and
    # its confidence drifts low. Every n-th place therefore goes to an unchecked fact drawn at random (by a hash of
    # its id, so the draw is the same on every page load until that fact is reviewed).
    pos = {r["id"]: i for i, r in enumerate(rows)}
    draw = [pos[i] for i in lottery(pos)]
    spots: set[int] = set()
    for step in range(min(greedy, len(rows))):
        s = wts.fix * fix + wts.learn * cur_learn + wts.risk * risk
        s[~alive] = -1.0
        i = int(np.argmax(s))
        if wts.spot_every and step % wts.spot_every == wts.spot_every - 1:
            i = next(j for j in draw if alive[j])
            spots.add(i)
            s[i] = shown[order[-1]] if order else s[i]
        order.append(i)
        shown[i] = s[i]
        alive[i] = False
        if not alive.any():
            break
        g = cov @ X[i]
        cov = cov - np.outer(g, g) / (float(X[i] @ g) + noise[i])  # as if this one had been answered
        gain_i, _, _ = learn_of(cov, alive)
        cur_learn = 1 - np.exp(-gain_i / wts.learn_scale)
    left = wts.fix * fix + wts.learn * cur_learn + wts.risk * risk
    shown[alive] = left[alive]
    rest = [i for i in np.argsort(-shown, kind="stable") if alive[i]]
    out = []
    for rank, i in enumerate([*order, *rest]):
        out.append({"id": rows[i]["id"], "rank": rank, "score": int(round(100 * float(shown[i]))), "p": float(p[i]), "sd": float(math.sqrt(max(0.0, v[i]))),
                    "teaches": int(teaches[i]), "spot": i in spots,
                    "parts": {"fix": round(float(fix[i]), 3), "learn": round(float(learn[i]), 3), "risk": round(float(risk[i]), 3),
                              "wrong": round(float(1 - p[i]), 3), "impact": round(float(impact[i]), 3)}})
    return out


# ---- scoring a set of predictions against what reviewers decided ------------------------------------------
def brier(p: Iterable[float], y: Iterable[bool]) -> float | None:
    pairs = list(zip(p, y))
    return round(sum((a - (1.0 if b else 0.0)) ** 2 for a, b in pairs) / len(pairs), 4) if pairs else None


def ece(p: Iterable[float], y: Iterable[bool], bins: int = 10) -> float | None:
    pairs = list(zip(p, y))
    if not pairs:
        return None
    acc: dict[int, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for a, b in pairs:
        k = min(bins - 1, int(a * bins))
        acc[k][0] += 1
        acc[k][1] += a
        acc[k][2] += 1.0 if b else 0.0
    return round(sum(abs(s / n - k / n) * n for n, s, k in acc.values()) / len(pairs), 4)


def auroc(p: Iterable[float], y: Iterable[bool]) -> float | None:
    """Chance that a kept fact is scored above a rejected one (ties count half)."""
    pairs = sorted(zip(p, y))
    pos = sum(1 for _, b in pairs if b)
    neg = len(pairs) - pos
    if not pos or not neg:
        return None
    rank_sum, i = 0.0, 0
    while i < len(pairs):
        j = i
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            j += 1
        rank_sum += sum(1 for k in range(i, j) if pairs[k][1]) * (i + j + 1) / 2
        i = j
    return round((rank_sum - pos * (pos + 1) / 2) / (pos * neg), 4)


_LOCK = threading.RLock()
__all__ = ["Learner", "Weights", "acquisition", "information", "prior_of", "groups_of", "brier", "ece", "auroc", "Counter"]


# ---- the part that lives in the service ---------------------------------------------------------------------
import datetime as _dt  # noqa: E402

import sqlalchemy as sa  # noqa: E402

from . import store as S  # noqa: E402

events = S._t("learn_events", S._id(), sa.Column("fact_id", sa.String(40), index=True), sa.Column("label", sa.Boolean),
              sa.Column("verdict", sa.String(10)), sa.Column("p0", sa.Float), sa.Column("p", sa.Float), sa.Column("n_before", sa.Integer),
              sa.Column("property_id", sa.String(40)), sa.Column("reviewer", sa.String(200)), sa.Column("audit", sa.Boolean),
              sa.Column("decided_at", sa.String(40)), sa.Column("created_at", sa.String(40)))
state = S._t("learn_state", sa.Column("key", sa.String(40), primary_key=True), sa.Column("value", S.J), sa.Column("created_at", sa.String(40)))
# What the learner believed before each verdict is a log of its own, and a refit can be redone from the verdicts:
# neither needs a version per change.
S.UNVERSIONED.update({"learn_events", "learn_state"})
LIVE = ("committed", "pending")
MIN_MOVE = 0.02  # a confidence is rewritten only when it moves by at least this much
CHUNK = 5  # verdicts taken in before the model is refitted, when many arrive at once
AUTHOR = "active-learning"


def clashing(live: list[dict[str, Any]], o: Any) -> set[str]:
    """Facts that cannot all be true: two values for a property that takes one, or the same statement both
    asserted and denied (the same test as the conflicts screen)."""
    same: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    one: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for a in live:
        if a["status"] not in LIVE or not S.holds(a):
            continue
        p = o.properties.get(a["property_id"])
        val = a["object_id"] or a["value_norm"] or str(a["value"])
        if a["assertion_status"] in ("asserted", "negated"):
            same[(a["subject_id"], a["property_id"], val)].append(a)
        if p is not None and p.cardinality == "one" and a["assertion_status"] == "asserted":
            one[(a["subject_id"], a["property_id"])].append(a)
    out: set[str] = set()
    for g in one.values():
        if len({x["object_id"] or x["value_norm"] or str(x["value"]) for x in g}) > 1:
            out.update(x["id"] for x in g)
    for g in same.values():
        if len({x["assertion_status"] for x in g}) > 1:
            out.update(x["id"] for x in g)
    return out


def pick_examples(payloads: list[dict[str, Any]], n: int = 12) -> list[dict[str, Any]]:
    """Which human corrections go into the extraction prompt as examples. The newest n would all be about
    whatever was reviewed last; this takes them round-robin over properties, the most-corrected property first,
    newest first within a property, so a prompt of fixed size covers as many kinds of mistake as it can."""
    by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in payloads:
        by[str(p.get("property") or p.get("label") or "")].append(p)
    lanes = [list(reversed(v)) for _, v in sorted(by.items(), key=lambda kv: (-len(kv[1]), kv[0]))]
    out: list[dict[str, Any]] = []
    while len(out) < n and any(lanes):
        for lane in lanes:
            if lane and len(out) < n:
                out.append(lane.pop(0))
    return out


class Active:
    """Keeps the learner in step with the review log and answers the queue and the Learning screen."""

    def __init__(self, svc: Any, weights: Weights | None = None):
        self.svc, self.st = svc, svc.store
        self.weights = weights or Weights()
        S.md.create_all(self.st.raw_engine)
        self._sig: Any = None
        self.model: Learner = Learner.fit([])
        self._labels: dict[str, tuple[dict[str, Any], bool]] = {}
        self._pool: list[dict[str, Any]] = []
        self._groups: dict[str, list[int]] = {}

    # ---- reading the store ---------------------------------------------------------------------
    def _signature(self) -> tuple:
        st = self.st
        with st.raw_engine.connect() as c:
            t = c.execute(sa.select(sa.func.count(), sa.func.max(S.review_tags.c.at)).where(S.review_tags.c.target_kind == "fact")).first()
            a = c.execute(sa.select(sa.func.count()).select_from(S.assertions)).scalar()
            r = c.execute(sa.select(sa.func.count()).select_from(S.runs)).scalar()
            e = c.execute(sa.select(sa.func.count()).select_from(S.entities)).scalar()
        return (t[0], t[1], a, r, e, self.st.max_seq())

    def _rows(self) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], Any]:
        st = self.st
        o = st.ontology()
        ents = {e["id"]: e for e in st.rows(S.entities)}
        facts = [a for a in st.rows(S.assertions) if a["origin"] == "agent"]
        clash = clashing(st.rows(S.assertions, S.assertions.c.status.in_(LIVE)), o)

        def cls(eid: str | None) -> str | None:
            seen: set[str] = set()
            while eid and eid in ents and eid not in seen:
                seen.add(eid)
                e = ents[eid]
                if e["status"] != "merged" or not e["merged_into"]:
                    return e["class_id"]
                eid = e["merged_into"]
            return None

        rows = {a["id"]: {"id": a["id"], "features": a["features"] or {}, "property_id": a["property_id"], "assertion_status": a["assertion_status"],
                          "class_id": cls(a["subject_id"]), "clash": a["id"] in clash, "_a": a} for a in facts}
        tags = {t["target_id"]: t for t in st.rows(S.review_tags, S.review_tags.c.target_kind == "fact")}
        return rows, tags, o

    @staticmethod
    def _unchecked(row: dict[str, Any], tags: dict[str, dict[str, Any]]) -> bool:
        a = row["_a"]
        t = tags.get(a["id"])
        return a["status"] in LIVE and not a["locked"] and (t is None or t["tag"] == "UNREVIEWED")

    # ---- taking in verdicts ----------------------------------------------------------------------
    def sync(self, force: bool = False) -> dict[str, Any] | None:
        """Take in the verdicts given since the last call: record what the service believed about each just before
        it was given, refit, and rewrite the confidence of the unchecked agent facts the refit moved. Cheap when
        nothing happened. Skipped while a request looks at the past."""
        if S.current_view() is not None:
            return None
        with _LOCK:
            sig = self._signature()
            if sig == self._sig and not force:
                return None
            st = self.st
            rows, tags, o = self._rows()
            seen = {e["fact_id"] for e in st.rows(events)}
            edited = {r["op"].get("corrects") for r in st.rows(S.oplog, S.oplog.c.layer == "abox") if r["op"].get("op") == "assert" and r["op"].get("corrects")}
            audited = {i["target_id"] for i in st.rows(S.review_items, S.review_items.c.kind == "audit")}
            verdict = {i: t["tag"] == "ACCEPTED" for i, t in tags.items() if i in rows and t["tag"] in ("ACCEPTED", "REJECTED")}
            known = {i: (rows[i], ok) for i, ok in verdict.items() if i in seen}
            fresh = sorted((i for i in verdict if i not in seen), key=lambda i: (tags[i]["at"] or "", i))
            pool_all = list(rows.values())
            for k in range(0, len(fresh), CHUNK):
                part = fresh[k:k + CHUNK]
                model = Learner.fit(list(known.values()), pool_all, spot_sample(rows, set(known)))
                p, _, _ = model.predict([rows[i] for i in part])
                st.insert_many(events, [{"fact_id": i, "label": verdict[i], "verdict": "accepted" if verdict[i] else "edited" if i in edited else "rejected",
                                         "p0": prior_of(rows[i]["features"]), "p": float(p[j]), "n_before": len(known), "property_id": rows[i]["property_id"],
                                         "reviewer": tags[i]["by"], "audit": i in audited, "decided_at": tags[i]["at"]} for j, i in enumerate(part)])
                known.update({i: (rows[i], verdict[i]) for i in part})
            self.spot = spot_sample(rows, set(known))
            self.model = Learner.fit(list(known.values()), pool_all, self.spot)
            self._labels = known
            pool = [r for r in pool_all if self._unchecked(r, tags)]
            self._pool = pool
            self._groups = defaultdict(lambda: [0, 0])
            for r, ok in known.values():
                for g in groups_of(r):
                    self._groups[g][0 if ok else 1] += 1
            p, _, _ = self.model.predict(pool)
            moved = []
            with st.acting("agent", AUTHOR, "confidence re-scored from review verdicts"):
                for r, pi in zip(pool, p):
                    old = r["_a"]["confidence"]
                    new = round(float(pi), 4)
                    if old is None or abs(new - old) >= MIN_MOVE:
                        st.update(S.assertions, S.assertions.c.id == r["id"], confidence=new)
                        moved.append({"id": r["id"], "from": old, "to": new})
                        r["_a"]["confidence"] = new
            delta = None
            if fresh or moved:
                last = fresh[-1] if fresh else None
                delta = {"at": S.now(), "verdicts": len(fresh), "labels": len(known), "moved": len(moved),
                         "down": sum(1 for m in moved if m["from"] is not None and m["to"] < m["from"]),
                         "up": sum(1 for m in moved if m["from"] is not None and m["to"] > m["from"]),
                         "because": last, "top": sorted(moved, key=lambda m: -abs(m["to"] - (m["from"] or m["to"])))[:8]}
                snaps = self._get("snapshots", [])
                snaps.append({"n": len(known), "at": delta["at"], "pool": len(pool), "wrong_left": round(float((1 - p).sum()), 2) if len(pool) else 0.0,
                              "moved": len(moved)})
                self._set("snapshots", snaps[-400:])
                if fresh:
                    self._set("last", delta)
            self._sig = self._signature()
            return delta

    def _get(self, key: str, default: Any = None) -> Any:
        r = self.st.raw_rows(state, state.c.key == key)
        return r[0]["value"] if r else default

    def _set(self, key: str, value: Any) -> None:
        if not self.st.update(state, state.c.key == key, value=value):
            self.st.insert(state, key=key, value=value)

    # ---- the review order -------------------------------------------------------------------------
    def _why(self, row: dict[str, Any], sc: dict[str, Any], labels: dict[str, str]) -> list[str]:
        f, why = row["features"], []
        prop = row["property_id"]
        for g, text in ((f"pred:{prop}|{f.get('predicate') or ''}", "with this wording"), (f"prop:{prop}", f"of {labels.get(prop, 'this property')}")):
            kept, wrong = self._groups.get(g, (0, 0))
            if wrong >= 2 and wrong > kept:
                why.append(f"people rejected {wrong} of {kept + wrong} checked facts {text}")
                break
        p0 = prior_of(f)
        if p0 - sc["p"] >= 0.1:
            why.append(f"confidence lowered from {p0:.2f} to {sc['p']:.2f} by reviews")
        elif sc["p"] < 0.75:
            why.append(f"low confidence ({sc['p']:.2f})")
        if sc["teaches"] >= 3:
            why.append(f"your answer re-scores about {sc['teaches']} similar facts")
        return why

    def rerank(self, items: list[dict[str, Any]], o: Any) -> dict[str, Any]:
        """Re-score the fact items of the team queue in place (and properties people keep rejecting)."""
        facts = [i for i in items if i["kind"] == "fact"]
        rows = [{"id": i["id"], "features": i["_a"].get("features") or {}, "property_id": i["_a"]["property_id"],
                 "assertion_status": i["_a"]["assertion_status"], "class_id": i["_row"]["class_id"], "clash": i["_row"]["clash"],
                 "impact": i["parts"]["impact"], "risk": i["parts"]["risk"]} for i in facts]
        by_id = {r["id"]: r for r in rows}
        labels = {p.id: p.label for p in o.properties.values()}
        scored = {s["id"]: s for s in acquisition(self.model, rows, self.weights)}
        for i in facts:
            sc = scored[i["id"]]
            keep = [r for r in i["reasons"] if not r.startswith("low confidence") and r != "not reviewed yet"]
            i["score"] = sc["score"]
            i["parts"] = {**sc["parts"], "uncertainty": sc["parts"]["wrong"]}
            i["spot"] = sc["spot"]
            i["learn"] = {"p": round(sc["p"], 3), "p0": round(prior_of(by_id[i["id"]]["features"]), 3), "teaches": sc["teaches"], "sd": round(sc["sd"], 2)}
            i["reasons"] = [*self._why(by_id[i["id"]], sc, labels), *keep] or ["not reviewed yet"]
        for i in items:
            if i["kind"] == "property":
                kept, wrong = self._groups.get(f"prop:{i['id']}", (0, 0))
                if wrong >= 3 and wrong >= 2 * kept:
                    parts = i["parts"]
                    parts["risk"] = round(min(1.0, parts["risk"] + 0.6), 2)
                    i["score"] = round(100 * (0.45 * parts["uncertainty"] + 0.25 * parts["impact"] + 0.30 * parts["risk"]))
                    i["reasons"] = [f"people rejected {wrong} of {kept + wrong} checked facts that use it", *i["reasons"]]
        last = self._get("last")
        return {"labels": len(self._labels), "last": last}

    # ---- the Learning screen -------------------------------------------------------------------------
    def overview(self) -> dict[str, Any]:
        """Everything the Learning screen shows: how many verdicts, what they changed, and whether the service's
        confidence is getting better at predicting the next verdict."""
        from .explore import Explorer

        self.sync()
        with _LOCK:
            st, model, pool = self.st, self.model, list(self._pool)
            ev = sorted(st.raw_rows(events), key=lambda e: (e["n_before"], e["decided_at"] or "", e["id"]))
            ex = Explorer(self.svc)
            ctx = ex._ctx()
            o = ctx["o"]
            p_now = [float(x) for x in model.predict(pool)[0]] if pool else []
            p_box = [prior_of(r["features"]) for r in pool]
            y = [bool(e["label"]) for e in ev]
            pm, pb = [e["p"] for e in ev], [e["p0"] for e in ev]

            def skill(idx: list[int]) -> dict[str, Any]:
                yy, a, b = [y[i] for i in idx], [pm[i] for i in idx], [pb[i] for i in idx]
                n = len(idx)
                return {"n": n, "brier": brier(a, yy), "brier_box": brier(b, yy), "ece": ece(a, yy, 5), "ece_box": ece(b, yy, 5),
                        "foreseen": sum(1 for q, t in zip(a, yy) if (q >= 0.5) == t), "foreseen_box": sum(1 for q, t in zip(b, yy) if (q >= 0.5) == t),
                        "wrong": sum(1 for t in yy if not t)}

            window = 20
            trend = []
            for k in range(1, len(ev) + 1):
                idx = list(range(max(0, k - window), k))
                yy = [y[i] for i in idx]
                trend.append({"n": k, "learned": brier([pm[i] for i in idx], yy), "box": brier([pb[i] for i in idx], yy),
                              "hit": round(sum(1 for t in yy if not t) / len(yy), 3)})
            edges = [0.0, 0.5, 0.7, 0.8, 0.9, 1.0001]

            def reliability(ps: list[float]) -> list[dict[str, Any]]:
                out = []
                for lo, hi in zip(edges, edges[1:]):
                    idx = [i for i, q in enumerate(ps) if lo <= q < hi]
                    out.append({"lo": lo, "hi": min(1.0, hi), "n": len(idx), "said": round(sum(ps[i] for i in idx) / len(idx), 3) if idx else None,
                                "kept": round(sum(1 for i in idx if y[i]) / len(idx), 3) if idx else None})
                return out

            # what was learned, group by group
            members: dict[str, list[int]] = defaultdict(list)
            for k, r in enumerate(pool):
                for g in groups_of(r):
                    members[g].append(k)
            cls_of_prop = {p.id: p for p in o.properties.values()}
            patterns = []
            for g, (kept, wrong) in self._groups.items():
                kind, key = g.split(":", 1)
                idx = members.get(g, [])
                if kind == "cls" or kept + wrong < 2:
                    continue
                prop = cls_of_prop.get(key.split("|", 1)[0])
                if prop is None:
                    continue
                if kind == "pred":
                    pk, pw = self._groups.get(f"prop:{prop.id}", (0, 0))
                    if (pk, pw) == (kept, wrong) and len(members.get(f"prop:{prop.id}", [])) == len(idx):
                        continue  # the property has one wording: the property line says it all
                before = sum(p_box[k] for k in idx) / len(idx) if idx else None
                after = sum(p_now[k] for k in idx) / len(idx) if idx else None
                w, sd = model.weight(g)
                if abs(w) < 0.35 and (before is None or abs((after or 0) - before) < 0.05):
                    continue
                dom = o.classes.get(prop.domain)
                patterns.append({"key": g, "kind": "wording" if kind == "pred" else "property", "property_id": prop.id, "property": prop.label,
                                 "domain": dom.label if dom else None, "wording": key.split("|", 1)[1] if kind == "pred" else None,
                                 "kept": kept, "wrong": wrong, "unchecked": len(idx), "before": round(before, 3) if before is not None else None,
                                 "after": round(after, 3) if after is not None else None, "effect": round(w, 2), "doubt": round(sd, 2),
                                 "ids": [pool[k]["id"] for k in idx][:200]})
            patterns.sort(key=lambda x: (-(abs((x["after"] or 0) - (x["before"] or 0)) * x["unchecked"]), -abs(x["effect"])))
            last = self._get("last")
            if last:
                last = dict(last)
                rows = {a["id"]: a for a in st.rows(S.assertions, S.assertions.c.id.in_([m["id"] for m in last["top"]] + ([last["because"]] if last.get("because") else [])))}

                def brief(i: str) -> dict[str, Any] | None:
                    if i not in rows:
                        return None
                    f = ex._fact(rows[i], ctx, [])
                    return {"id": i, "subject": (f.get("subject") or {}).get("name"), "property": f["property"]["label"],
                            "object": (f.get("object") or {}).get("name") if f.get("object") else f.get("value"), "review": f.get("review")}

                last["top"] = [{**m, "fact": brief(m["id"])} for m in last["top"] if brief(m["id"])]
                last["because"] = brief(last["because"]) if last.get("because") else None
            rules = Counter(r["kind"] for r in st.active_rules() if r.get("source") == "review")
            spot = [self._labels[i][1] for i in getattr(self, "spot", set()) if i in self._labels]
            n_all = len(ev)
            return {
                "labels": len(self._labels), "kept": sum(1 for _, ok in self._labels.values() if ok), "wrong": sum(1 for _, ok in self._labels.values() if not ok),
                "edited": sum(1 for e in ev if e["verdict"] == "edited"), "unchecked": len(pool),
                "wrong_left": round(sum(1 - q for q in p_now), 1), "wrong_left_box": round(sum(1 - q for q in p_box), 1),
                "spot": {"n": len(spot), "kept": sum(1 for s in spot if s)},
                "skill": {"all": skill(list(range(n_all))), "recent": skill(list(range(max(0, n_all - 30), n_all)))},
                "trend": trend, "window": window, "reliability": {"learned": reliability(pm), "box": reliability(pb)},
                "patterns": patterns[:12], "last": last, "snapshots": self._get("snapshots", []),
                "taught": {"blocked_facts": rules.get("block_fact", 0), "examples": rules.get("fact_example", 0) + rules.get("type_example", 0),
                           "wordings": rules.get("predicate_status", 0), "names": rules.get("forbid_entity", 0) + rules.get("cannot_link", 0) + rules.get("must_link", 0)},
                "weights": vars(self.weights),
            }


def install(app: Any, svc: Any, dep: list[Any]) -> Active:
    """Attach the learner to the service (the team queue finds it there) and mount the Learning routes."""
    from fastapi import APIRouter

    svc.active = Active(svc)
    r = APIRouter(prefix="/ui/learn", dependencies=dep, tags=["learning"])

    @r.get("")
    def learning() -> dict[str, Any]:
        return svc.active.overview()

    app.include_router(r)
    return svc.active


def seed_demo(svc: Any, verdicts: dict[str, bool], n: int = 15, people: tuple[str, ...] = ("Tomás Ortiz", "Priya Nair")) -> int:
    """For `ontosvc demo`: let two of the demo team work through the first n facts of the queue, three at a time,
    answering as the known answers of the synthetic corpus say. The Learning screen then opens with a history."""
    from .team import Team

    if not hasattr(svc, "active"):
        svc.active = Active(svc)
    team, done = Team(svc), 0
    while done < n:
        page = [i for i in team.work_queue(people[0], kind="fact", limit=8)["items"] if not i.get("assignee") and i["id"] in verdicts][:3]
        if not page:
            break
        for i in page:
            svc.review.tag("fact", i["id"], "ACCEPTED" if verdicts[i["id"]] else "REJECTED", people[(done // 3) % len(people)])
            done += 1
    svc.active.sync()
    return done
