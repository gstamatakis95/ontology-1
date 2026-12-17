"""Claude backend: the same narrow steps as the heuristic backend, answered by Claude models.

Credentials are never passed in code. The client is built with no arguments, so the SDK resolves, in
order: ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, an `ant auth login` profile, or Workload Identity
Federation for a service account (ANTHROPIC_FEDERATION_RULE_ID, ANTHROPIC_ORGANIZATION_ID,
ANTHROPIC_SERVICE_ACCOUNT_ID and ANTHROPIC_IDENTITY_TOKEN_FILE). Google Vertex AI uses Application
Default Credentials (a GCP service account) and Amazon Bedrock uses the AWS credential chain (an IAM
role), so neither needs an API key.

Spend is capped: every call is refused before it is sent if its worst case (prompt plus max_tokens of
output) would take the ledger past the budget. The ledger is a file, so the cap holds across runs.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..text import norm_text
from .base import BudgetExceeded, ConceptCard, Extraction, Mention, RawFact, SchemaView, TypeHint, Usage

PROMPT_VERSION = "ccl-prompts-3"  # bump only for steps whose prompt text is not part of the cache key

# USD per million tokens (input, output), first-party list prices as of 2026-11. Bedrock and Vertex set
# their own prices: override with ONTOSVC_PRICES='{"model": [in, out]}' when running there.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0), "claude-opus-5-5": (4.0, 20.0),
    "claude-fable-5-2": (8.0, 40.0),
}
DEFAULT_MODELS = {"extract": "claude-haiku-5-5", "verify": "claude-haiku-5-5", "cluster": "claude-haiku-5-5",
                  "define": "claude-haiku-5-5", "same_concept": "claude-opus-5-5", "choose_parent": "claude-opus-5-5",
                  "curate": "claude-opus-5-5", "canon_types": "claude-opus-5-5", "canon_preds": "claude-opus-5-5", "taxonomy": "claude-opus-5-5", "judge": "claude-fable-5-2",
                  "contradict": "claude-haiku-5-5", "summarize": "claude-haiku-5-5"}
DEFAULT_EFFORT = {"extract": "medium", "verify": "low", "cluster": "low", "define": "low", "same_concept": "medium",
                  "choose_parent": "medium", "curate": "medium", "canon_types": "high", "canon_preds": "high", "taxonomy": "high", "judge": "high",
                  "contradict": "low", "summarize": "low"}
# Thinking is always on for these models and its tokens count against max_tokens, so short answers still need
# headroom: a response cut off at the limit is billed and then discarded.
MAX_TOKENS = {"extract": 16000, "verify": 2000, "cluster": 4000, "define": 2000, "same_concept": 3000,
              "choose_parent": 3000, "curate": 6000, "canon_types": 16000, "canon_preds": 16000, "taxonomy": 16000, "judge": 6000,
              "contradict": 2000, "summarize": 6000}
SERVER_FALLBACK_MODELS = ("claude-opus-5-5", "claude-fable-5-2")
_SLOTS = threading.BoundedSemaphore(int(os.environ.get("ONTOSVC_LLM_MAX_CONCURRENCY", "8")))


@dataclass
class ClaudeConfig:
    provider: str = "anthropic"  # anthropic | vertex | bedrock
    models: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_MODELS))
    effort: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_EFFORT))
    budget_usd: float = 10.0
    state_dir: str = ".ontosvc"
    cache_salt: str = ""  # a different salt forces fresh samples (used to measure seed stability honestly)
    cache_salt_steps: tuple[str, ...] = ()  # when set, the salt applies to these steps only (variance diagnosis)
    sample_salts: dict[str, str] = field(default_factory=dict)  # per-step salt on top of cache_salt (independent samples of one step)
    gleanings: int = 1  # extra extraction passes that ask only for what the previous pass missed
    views: int = 3  # independent readings of the corpus that discovery merges by majority vote
    workers: int = 8  # parallel requests when the pipeline prefetches a batch of extractions
    valid_time: bool = True  # ask the extractor when each fact holds (valid_from / valid_to, with the words that say so)
    region: str | None = None
    project_id: str | None = None
    prices: dict[str, tuple[float, float]] = field(default_factory=lambda: dict(PRICES))

    @classmethod
    def from_env(cls) -> "ClaudeConfig":
        c = cls(provider=os.environ.get("ONTOSVC_LLM_PROVIDER", "anthropic"),
                budget_usd=float(os.environ.get("ONTOSVC_BUDGET_USD", "10")),
                state_dir=os.environ.get("ONTOSVC_STATE_DIR", ".ontosvc"),
                workers=int(os.environ.get("ONTOSVC_LLM_WORKERS", "8")), gleanings=int(os.environ.get("ONTOSVC_GLEANINGS", "1")),
                views=int(os.environ.get("ONTOSVC_DISCOVERY_VIEWS", "3")),
                valid_time=os.environ.get("ONTOSVC_EXTRACT_VALID_TIME", "1").lower() not in ("0", "false", "no", "off"),
                region=os.environ.get("ONTOSVC_LLM_REGION"), project_id=os.environ.get("ONTOSVC_GCP_PROJECT"))
        for step in DEFAULT_MODELS:  # platform model ids differ on Vertex and Bedrock: set them per step
            if v := os.environ.get(f"ONTOSVC_MODEL_{step.upper()}"):
                c.models[step] = v
            if v := os.environ.get(f"ONTOSVC_EFFORT_{step.upper()}"):
                c.effort[step] = v
        if v := os.environ.get("ONTOSVC_PRICES"):
            c.prices.update({k: tuple(x) for k, x in json.loads(v).items()})
        return c


def make_client(cfg: ClaudeConfig) -> Any:
    import anthropic

    if cfg.provider == "anthropic":
        return anthropic.Anthropic(max_retries=8)  # API key, auth token, profile or workload identity federation
    if cfg.provider == "vertex":
        kw = {k: v for k, v in (("region", cfg.region), ("project_id", cfg.project_id)) if v}
        return anthropic.AnthropicVertex(**kw)  # Application Default Credentials: a GCP service account
    if cfg.provider == "bedrock":
        return anthropic.AnthropicBedrockMantle(**({"aws_region": cfg.region} if cfg.region else {}))  # IAM role
    raise ValueError(f"unknown provider {cfg.provider}")


class Ledger:
    """Cumulative spend on disk, shared by every run that points at the same state directory."""

    def __init__(self, path: Path):
        self.path, self.lock = path, threading.Lock()
        self.data = json.loads(path.read_text()) if path.exists() else {"spent_usd": 0.0, "calls": 0, "by_model": {}}

    @property
    def spent(self) -> float:
        return float(self.data["spent_usd"])

    def add(self, model: str, cost: float) -> None:
        """Read, add and write under a file lock, so several processes can share one ledger."""
        import fcntl

        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path.with_suffix(".lock"), "w") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                if self.path.exists():
                    self.data = json.loads(self.path.read_text())
                self.data["spent_usd"] = round(self.spent + cost, 6)
                self.data["calls"] += 1
                self.data["by_model"][model] = round(self.data["by_model"].get(model, 0.0) + cost, 6)
                self.path.write_text(json.dumps(self.data, indent=1))


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_S, _N, _B = {"type": "string"}, {"type": "number"}, {"type": "boolean"}
SCHEMAS: dict[str, dict[str, Any]] = {
    "extract": _obj({
        "mentions": {"type": "array", "items": _obj({"text": _S, "type": _S})},
        "facts": {"type": "array", "items": _obj({
            "subject": _S, "subject_type": _S, "predicate": _S, "object": _S, "object_type": _S, "value": _S,
            "datatype": {"type": "string", "enum": ["", "string", "integer", "number", "money", "date", "boolean"]},
            "status": {"type": "string", "enum": ["asserted", "negated", "hypothetical", "requested"]},
            "quote": _S, "speaker": _S, "confidence": _N})},
        "hints": {"type": "array", "items": _obj({
            "kind": {"type": "string", "enum": ["subclass", "synonym", "definition"]}, "a": _S, "b": _S, "quote": _S})}}),
    "define": _obj({"definition": _S}),
    "same_concept": _obj({"verdict": {"type": "string", "enum": ["same", "narrower", "broader", "different"]}, "confidence": _N}),
    "choose_parent": _obj({"index": {"type": "integer"}, "confidence": _N}),
    "verify": _obj({"supported": _B, "confidence": _N}),
    "judge": _obj({"entailed": _B, "reason": _S}),
    "cluster": _obj({"groups": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}}}),
    "contradict": _obj({"verdict": {"type": "string", "enum": ["contradicts", "compatible"]}, "confidence": {"type": "number"}}),
    "summarize": _obj({"sentences": {"type": "array", "items": _obj({"text": {"type": "string"},
                                                                     "fact_ids": {"type": "array", "items": {"type": "string"}}})}}),
    "canon_types": _obj({"types": {"type": "array", "items": _obj({
        "id": {"type": "integer"}, "kind": {"type": "string", "enum": ["class", "value", "drop"]}, "canonical": _S, "parent": _S})}}),
    "canon_preds": _obj({"predicates": {"type": "array", "items": _obj({"id": {"type": "integer"}, "canonical": _S, "inverse": _B,
                                                                       "single_valued": _B})}}),
    "taxonomy": _obj({"types": {"type": "array", "items": _obj({"id": {"type": "integer"}, "parents": {"type": "array", "items": {"type": "integer"}}})}}),
    "curate": _obj({"ops": {"type": "array", "items": _obj({
        "op": {"type": "string", "enum": ["rename", "merge", "split", "set_parent", "deprecate", "add_class", "lock",
                                          "set_definition", "add_alias"]},
        "target": _S, "source": _S, "label": _S, "parent": _S, "definition": _S, "alias": _S,
        "into": {"type": "array", "items": _S}})}}),
}

def _with_time(schema: dict[str, Any]) -> dict[str, Any]:
    """The extraction schema with the three valid-time fields on every fact."""
    out = json.loads(json.dumps(schema))
    fact = out["properties"]["facts"]["items"]
    fact["properties"].update(valid_from=_S, valid_to=_S, time_phrase=_S)
    fact["required"] = list(fact["properties"])
    return out


SCHEMAS["extract_time"] = _with_time(SCHEMAS["extract"])

# Valid time, read by the model. The conventions are the ones the rule-based reader (temporal.py) follows, so that the
# two can be compared and can stand in for each other: half-open [from, to), a period named by its first day.
TIME_RULE = """- Valid time. "valid_from" and "valid_to" say when the fact holds in the world, when the text says so. The date of
  the document is given with the text: resolve "two weeks ago", "last month", "since March", "next quarter", "the 3rd"
  against it. Write a day as YYYY-MM-DD. "valid_from" is the first day the fact held: "since 12 April", "as of
  12 April", "as of 2026-04-12", "effective 12 April" and "from 12 April" all give valid_from 12 April, for a
  relation and for an attribute value alike ("has 80 seats as of 2026-04-12"). "valid_to" is the first day it
  no longer held, so "until 30 June" and "ended on 30 June" give valid_to 30 June, while "through 30 June", "up to and
  including 30 June" and "expires on 30 June" give valid_to 1 July. A week, month, quarter, season or year stands for
  its first day ("last week" is its Monday, "since March" is 1 March, "in Q3 2025" is 1 July 2025, "since 2021" is
  1 January 2021, "until March" gives valid_to 1 March) and
  "until the end of June" gives valid_to 1 July. "early", "mid" and "late" do not move the day: "in early May" is
  1 May. A month with no year is the nearest one that fits the tense: the latest past one for something that already
  happened, the next one for a plan. "for three months" counts back from the document date.
  The time can be said in another sentence or by another speaker than the fact ("When did they move to Scale?" "Mid
  April."): it still dates that fact, and "quote" stays the sentence that names the fact's subject and object (here
  the question), not the one that only gives the time. A change dates both sides: "moved from Launch to Scale on 2 May" ends the
  Launch fact (valid_to 2 May) and starts the Scale fact (valid_from 2 May).
  When the text only says that the fact stopped being true ("no longer", "used to", "stopped", "cancelled") and gives
  no day, valid_to is the document date and valid_from stays empty. For a negated fact, valid_from is the day from
  which it is not so. For something planned, valid_from is the day it is due to start.
  Leave both empty when the text gives no time for the fact: never fill in the document date as a default, and never
  guess. A date that is the fact's own value ("the renewal date is 3 March 2027") is the value, not a valid time, and
  so is a date that belongs to something else in the sentence (a meeting, a ticket, another fact).
  "time_phrase" is the words of the text that give the time ("since March", "two weeks ago", "Mid April"), copied
  character for character; empty when both dates are empty. A valid time without its phrase is discarded downstream.
"""

EXTRACT_SYSTEM = """You extract knowledge from business documents: customer call transcripts and wiki pages.
Return every entity mention and every fact the text states, as JSON.

Rules
- A fact is (subject, predicate, object) between two named entities, or (subject, predicate, value) for an attribute.
  Put the entity name in "object" and leave "value" empty, or the literal in "value" and leave "object" empty.
- "quote" is the exact sentence or table row from the text that states the fact, copied character for character.
  A fact without a verbatim quote is discarded downstream.
- Resolve pronouns and "we", "they", "it" to the entity name they refer to, using the speaker labels.
- In a transcript, a speaker label ("Speaker 2", "Agent") is that participant's name until the text gives another
  one. "I", "me" and "my" are the speaker of the turn; "you" is the participant being addressed. A relation that a
  turn reveals between the speaker and the person addressed ("Hi, Mom", "you're fired") is a fact about those two
  participants. When the text shows what a participant is called (their name, a nickname), and the schema has a
  property for other names, report it as a fact with the speaker label as subject.
- The thing a conversation is about is often an unnamed case of the business: a booking, an order, a claim, a
  ticket, a search for something. It is an entity too. Name it by its type and what tells it apart ("reservation
  at Sino", "bus trip to Fresno"), type it by that word ("reservation"), and report every detail the speakers settle
  for it as a fact about it (date, time, quantity, place, price, options chosen, outcome), with status requested or
  hypothetical while it is only asked for and asserted once it is confirmed. What a participant asks for, prefers
  or is offered is knowledge about that case, not small talk.
- "status": asserted for a statement of fact (hedges like "I think" or "if I remember correctly" are still asserted);
  negated when the text says it is not so; hypothetical for plans, options and conditionals; requested when someone
  asks for it to become true. Antonym predicates count as negated facts of the positive property when the schema has
  only the positive one (for example "excludes" against a property "includes").
- "datatype" is set for attribute values (date, money, integer, number, boolean, string), empty for relations.
- "confidence" is your probability, 0 to 1, that a careful reviewer would accept the fact as extracted.
- Do not infer facts the text does not state. Small talk carries no facts.
- Type an entity by the most specific role the text gives it in this business ("pilot", "passenger", "airline"),
  not by a generic category ("person", "organization"), whenever the text makes the role clear.
- Name an entity by its name alone, without the type word or article around it: "Berlin", not "the Berlin office".
- Copy a value exactly as the text writes it. Do not reformat dates, numbers or amounts, and treat a redaction
  placeholder such as [EMAIL_1a2b3c4d] as the value it stands for.
- A table states one fact per cell: for every row, every column after the first is a fact about the entity in the
  first column, with the column header as the predicate and the whole row as the quote. Skip no column.
- "hints" record schema knowledge stated in the text: "X is a kind of Y" (subclass a=X b=Y), "X, also called Y"
  (synonym), "An X is ..." (definition a=X b=the definition).
{time}{mode}
{schema}"""

CANON_TYPES_SYSTEM = """You are consolidating the raw vocabulary that an open information extraction pass produced
over a company's call transcripts and wiki pages, so that it can become a clean ontology. You get every type word
it used, with how many entities carry it and some examples.

For each type word (id is the number after T) give:
- kind: "class" for a kind of entity; "value" when the word names a literal or measurement rather than a kind of
  entity (date, amount of money, count, price, email address, job title, status, priority or severity level,
  percentage, duration); "drop" when the word is not a kind of business entity at all: a word for the document
  itself or a part of it (page, brief, call, table, section), or a tagging slip whose examples plainly belong to
  other types.
- canonical: the one type word, chosen from the list, that should name its concept. Type words that name the same
  kind of thing share one canonical word. Keep a genuinely narrower kind (a subclass with its own instances, such
  as a kind of vehicle or a kind of document) as its own canonical word; do not fold subclasses into their parent,
  and do not fold a parent word into one of its kinds: when the list has a broad word and narrower kinds of it
  ("vehicle" beside "truck" and "van"), each keeps its own canonical word. For "value" and "drop" words the
  canonical is the word itself.
- parent: for a class, the canonical word of its direct parent (every instance of this class is an instance of the
  parent) when that parent is in the list, else an empty string. Part-of and related-to are not is-a.
Prefer the most frequent natural word of a group as its canonical word. Answer for every id."""

CANON_PREDS_SYSTEM = """You are consolidating the raw vocabulary that an open information extraction pass produced
over a company's call transcripts and wiki pages, so that it can become a clean ontology. You get every predicate
wording it used, split by the types it connects (subject type -> object type, or -> a datatype for attributes),
with a fact count and an example sentence. The same wording can appear on several rows with different types, and
may then mean different relations.

For each row (id is the number after P) give:
- canonical: one short wording, lower case, chosen from the list where possible, shared by every row that
  expresses the same relation or attribute between the same kinds of things. Merge differences of wording, tense
  and modality ("might hire", "is hiring"), events whose result is the relation ("joined department X",
  "was moved to department X" and "is in department X" all say which department the employee has), a wording
  specialised to a subtype of the same relation ("drives truck" is "operates vehicle" when trucks are vehicles),
  and rows that differ only because one side was typed more broadly or more narrowly.
  Keep apart predicates that mean different things even between the same types (height and width; start date
  and end date), never merge antonyms that name different relations, and never merge rows whose subject or
  object types are unrelated kinds of things, even when the wording is identical.
  Negation and uncertainty are recorded separately as a status on each fact, so "does not own", "no longer owns"
  and "is considering buying" belong to the same canonical predicate as "owns".
- inverse: true when this row states the canonical relation with subject and object swapped ("employee managed by
  manager" against canonical "manager manages employee"). All rows of one canonical predicate must read in the
  same direction once inverse rows are swapped.
- single_valued: true when one subject can have only one value of the canonical predicate at a time, even if it
  changes over time (a person's date of birth, an employee's current department), false when a subject can have
  several at once (a person's skills).
Choose as canonical the most frequent natural wording of its group, and use it consistently. Answer for every id."""

TAXONOMY_SYSTEM = """You are arranging the classes of an ontology into its is-a hierarchy. You get every class name
of one ontology (id is the number after T). For each class give "parents": the ids of its direct parent classes
among the listed ones, such that every instance of the class is an instance of the parent.
- Direct means the most specific listed class that fits: when A is a B and B is a C, the parent of A is B, not C.
- Most classes have exactly one parent. Give two only when the class plainly belongs under two unrelated branches.
- Give an empty list when no listed class is a parent (a top-level class, or its parent is not in the list).
- Part-of, made-of, used-for and related-to are not is-a.
Answer for every id."""

OPEN_MODE = """- Schema mode: OPEN. Use the classes and properties below when they fit. When nothing fits, name a new type or
  predicate in the words of the text (short, lower case, singular types, verb-phrase predicates)."""
CLOSED_MODE = """- Schema mode: CLOSED. Use only the classes and properties below, with their exact labels. A statement that fits
  none of them is left out."""


class ClaudeBackend:
    needs_lexicon_passes = False
    independent_verifier = True  # verify() is a second model reading the span, so its confidence is evidence of its own

    def __init__(self, cfg: ClaudeConfig | None = None, client: Any = None):
        self.cfg = cfg or ClaudeConfig.from_env()
        self.client = client if client is not None else make_client(self.cfg)
        self.name = f"claude:{self.cfg.provider}:{self.cfg.models['extract']}+{self.cfg.models['same_concept']}"
        self.usage = Usage()
        state = Path(self.cfg.state_dir)
        self.ledger = Ledger(state / "spend.json")
        self.cache_path = state / "llm_cache.jsonl"
        self.cache: dict[str, Any] = {}
        if self.cache_path.exists():
            for line in self.cache_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rec = json.loads(line)
                    self.cache[rec["k"]] = rec["v"]
        self.failures: list[dict[str, Any]] = []
        self.step_cost: dict[str, float] = {}  # spend of this backend object per pipeline step
        self.time_stats: dict[str, int] = {}  # valid times the model gave: kept, or dropped and why
        self.workers = self.cfg.workers
        self._lock = threading.Lock()  # guards the cache, the usage counters and in-flight keys
        self._inflight: dict[str, threading.Event] = {}

    # ---- the one place a model is called -------------------------------------------------
    def _price(self, model: str) -> tuple[float, float]:
        for k, v in self.cfg.prices.items():
            if k in model:
                return v
        return max(self.cfg.prices.values())  # unknown model id: assume the most expensive

    def _call(self, step: str, system: str, user: str, sample: int = 0, schema_key: str | None = None) -> dict[str, Any] | None:
        model, schema = self.cfg.models[step], SCHEMAS[schema_key or step]
        key = hashlib.sha256(json.dumps([PROMPT_VERSION + (self.cfg.cache_salt if not self.cfg.cache_salt_steps or step in self.cfg.cache_salt_steps else "") + self.cfg.sample_salts.get(step, "") + (f"#v{self.view}" if self.view and step == "extract" else "") + (f"#s{sample}" if sample else ""), step, model, self.cfg.effort[step], system, user],
                                        sort_keys=True).encode()).hexdigest()
        while True:  # one request per distinct prompt, even when threads ask for it at the same time
            with self._lock:
                if key in self.cache:
                    self.usage.cache_hits += 1
                    return self.cache[key]
                waiter = self._inflight.get(key)
                if waiter is None:
                    self._inflight[key] = threading.Event()
                    break
            waiter.wait()
            with self._lock:
                if key not in self.cache:  # the other thread's request failed: do not repeat it here
                    return None
        try:
            return self._request(step, model, schema, key, system, user)
        finally:
            with self._lock:
                self._inflight.pop(key).set()

    def _request(self, step: str, model: str, schema: dict[str, Any], key: str, system: str, user: str) -> dict[str, Any] | None:
        p_in, p_out = self._price(model)
        max_tokens = MAX_TOKENS[step]
        worst = ((len(system) + len(user)) / 2.5 * p_in + max_tokens * p_out) / 1e6
        if self.ledger.spent + worst > self.cfg.budget_usd:
            raise BudgetExceeded(f"budget ${self.cfg.budget_usd:.2f} reached: spent ${self.ledger.spent:.4f}, "
                                 f"next {step} call could cost up to ${worst:.4f}")
        kwargs: dict[str, Any] = dict(
            model=model, max_tokens=max_tokens,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            output_config={"effort": self.cfg.effort[step], "format": {"type": "json_schema", "schema": schema}})
        with _SLOTS:  # organisations have a cap on concurrent requests; nested thread pools must not exceed it
            if self.cfg.provider == "anthropic" and any(m in model for m in SERVER_FALLBACK_MODELS):
                # a safety decline is re-run on a fallback model inside the same request
                resp = self.client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
            else:
                resp = self.client.messages.create(**kwargs)
        u = resp.usage
        cost = (u.input_tokens * p_in + (getattr(u, "cache_read_input_tokens", 0) or 0) * p_in * 0.1
                + (getattr(u, "cache_creation_input_tokens", 0) or 0) * p_in * 1.25 + u.output_tokens * p_out) / 1e6
        self.ledger.add(model, cost)
        with self._lock:
            self.usage.calls += 1
            self.usage.input_tokens += u.input_tokens + (getattr(u, "cache_read_input_tokens", 0) or 0) + (
                getattr(u, "cache_creation_input_tokens", 0) or 0)
            self.usage.output_tokens += u.output_tokens
            self.usage.cost_usd = round(self.usage.cost_usd + cost, 6)
            self.step_cost[step] = round(self.step_cost.get(step, 0.0) + cost, 6)
        if resp.stop_reason in ("refusal", "max_tokens"):
            self.failures.append({"step": step, "stop_reason": resp.stop_reason})
            return None
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if text is None:
            self.failures.append({"step": step, "stop_reason": "no_text"})
            return None
        try:
            out = json.loads(text)
        except json.JSONDecodeError:
            self.failures.append({"step": step, "stop_reason": "invalid_json"})
            return None
        with self._lock:
            self.cache[key] = out
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with self.cache_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"k": key, "v": out}) + "\n")
        return out

    # ---- steps ---------------------------------------------------------------------------
    def prepare(self, chunks: list[Any]) -> dict[str, Any]:
        meta = chunks[0].doc_meta if chunks else {}
        return {"title": meta.get("title", ""), "date": meta.get("date", ""), "head": chunks[0].text[:400] if chunks else "",
                "focus_entities": list(meta.get("focus_entities") or []), "focus_pairs": list(meta.get("focus_pairs") or [])}

    @staticmethod
    def _render_schema(schema: SchemaView) -> str:
        lines = ["", "Classes:"]
        for c in schema.classes:
            extra = "; ".join(x for x in (f"also: {', '.join(c['aliases'])}" if c.get("aliases") else "",
                                          f"kind of {c['parent']}" if c.get("parent") else "",
                                          f"e.g. {', '.join(c['examples'][:3])}" if c.get("examples") else "") if x)
            lines.append(f"- {c['label']}: {c.get('definition') or ''}" + (f" ({extra})" if extra else ""))
        lines.append("Properties:")
        for p in schema.properties:
            al = [a for a in p.get("aliases", []) if not a.startswith("~")]
            inv = [a[1:] for a in p.get("aliases", []) if a.startswith("~")]
            enum = f"; one of {p['enum_values']}" if p.get("enum_values") else ""
            lines.append(f"- {p['label']} ({p['domain']} -> {p['range']}{enum}): {p.get('definition') or ''}"
                         + (f" Also worded: {', '.join(al)}." if al else "")
                         + (f" Inverse wordings (swap subject and object): {', '.join(inv)}." if inv else ""))
        if not schema.classes and not schema.properties:
            lines = ["", "The ontology is empty so far."]
        if schema.type_lexicon:
            lines.append("Type words seen so far: " + ", ".join(schema.type_lexicon[:60]))
        if schema.forbidden:
            lines.append("Reviewers rejected these as types or properties, never use them: " + ", ".join(schema.forbidden))
        if schema.examples:
            lines.append("Reviewer corrections to learn from:")
            lines += [f"- {json.dumps(e, ensure_ascii=False)}" for e in schema.examples[-12:]]
        return "\n".join(lines)

    def extract(self, chunk: Any, schema: SchemaView, context: dict[str, Any]) -> Extraction:
        # With valid time off the prompt and the answer schema are byte for byte what they were before it existed,
        # so earlier cached answers (and the evaluations recorded from them) still replay.
        timed = self.cfg.valid_time
        sk = "extract_time" if timed else None
        system = EXTRACT_SYSTEM.format(mode=CLOSED_MODE if schema.closed else OPEN_MODE, schema=self._render_schema(schema),
                                       time=TIME_RULE if timed else "")
        user = (f"Document: {context.get('title', '')} ({chunk.source_type}, dated {context.get('date', '') or 'unknown'})\n"
                f"Text:\n<<<\n{chunk.text}\n>>>")
        if context.get("focus_pairs"):
            # Targeted extraction over given argument pairs (the standard setting of relation extraction benchmarks).
            user += ("\nPairs of interest (subject -> object):\n" + "\n".join(f"- {json.dumps(x, ensure_ascii=False)} -> {json.dumps(y, ensure_ascii=False)}"
                                                                              for x, y in context["focus_pairs"]) +
                     "\nGo through the pairs one by one. For each, decide which relations of the schema hold from the subject to "
                     "the object according to the text, stated outright or made plain by how the participants talk to and about "
                     "each other, and report each as a fact with the two names exactly as listed. Most pairs hold at least one "
                     "relation, a pair can hold several, and a pair with none is skipped. For a relation that is plain from the "
                     "whole conversation, quote the one sentence that shows it best.")
        elif context.get("focus_entities"):
            # Targeted extraction: the caller already knows which entities matter (known entities of the graph, or
            # the arguments a benchmark supplies) and wants every schema relation that holds between them.
            user += ("\nEntities of interest: " + json.dumps(context["focus_entities"], ensure_ascii=False) +
                     "\nGo through these entities pair by pair and report every relation from the schema that the text "
                     "states or makes plain between two of them, in both directions where both hold. Name them exactly "
                     "as listed. A fact about an entity that is not listed is not needed.")
        data = self._call("extract", system, user, schema_key=sk)
        for _ in range(self.cfg.gleanings if data else 0):
            # Gleaning: show the first answer and ask only for what it missed. One long list in one pass loses recall.
            found = "\n".join(f"- ({f.get('subject')}) -[{f.get('predicate')}]-> ({f.get('object') or f.get('value')})" for f in data.get("facts", []))
            more = self._call("extract", system, user + "\n\nA first pass over this text already reported these facts:\n" + (found or "(none)") +
                              "\nRead the text again and report only what is missing from that list: facts and relations the text "
                              "states or makes plain that are not in it. Do not repeat or reword a fact from the list. Return empty "
                              "lists when nothing is missing.", schema_key=sk)
            key = lambda f: (str(f.get("subject")).lower(), str(f.get("predicate")).lower(), str(f.get("object") or f.get("value")).lower())  # noqa: E731
            have = {key(f) for f in data.get("facts", [])}
            new_facts = [f for f in (more or {}).get("facts", []) if key(f) not in have]
            if not new_facts:
                break
            data = {"mentions": data.get("mentions", []) + more.get("mentions", []), "facts": data.get("facts", []) + new_facts,
                    "hints": data.get("hints", []) + more.get("hints", [])}
        out = Extraction()
        if not data:
            return out
        seen: set[tuple[int, int]] = set()
        for m in data.get("mentions", []):
            name = (m.get("text") or "").strip()
            if not name:
                continue
            for hit in re.finditer(re.escape(name), chunk.text):
                if (hit.start(), hit.end()) not in seen:
                    seen.add((hit.start(), hit.end()))
                    out.mentions.append(Mention(text=name, start=hit.start(), end=hit.end(), type_label=(m.get("type") or "").lower() or None))
        for f in data.get("facts", []):
            quote = (f.get("quote") or "").strip()
            pos = chunk.text.find(quote) if quote else -1
            if pos < 0 or not f.get("subject") or not f.get("predicate"):
                continue  # ungrounded: dropped here, counted by the grounding filter upstream when the span is wrong
            obj, val = (f.get("object") or "").strip() or None, (f.get("value") or "").strip() or None
            if not obj and not val:
                continue
            out.facts.append(RawFact(
                subject=f["subject"].strip(), subject_type=(f.get("subject_type") or "").lower() or None,
                predicate=f["predicate"].strip().lower(), object=obj, object_type=(f.get("object_type") or "").lower() or None,
                value=None if obj else val, datatype=(f.get("datatype") or None) if not obj else None,
                status=f.get("status") or "asserted", quote=quote, start=pos, end=pos + len(quote),
                speaker=f.get("speaker") or None, confidence=max(0.0, min(1.0, float(f.get("confidence", 0.8)))),
                **(self._valid_time(f, chunk.text, val) if timed else {})))
        for h in data.get("hints", []):
            quote = (h.get("quote") or "").strip()
            pos = max(0, chunk.text.find(quote)) if quote else 0
            if h.get("a") and h.get("b"):
                out.hints.append(TypeHint(kind=h["kind"], a=h["a"], b=h["b"], quote=quote, start=pos, end=pos + len(quote)))
        return out

    def _valid_time(self, f: dict[str, Any], text: str, value: str | None) -> dict[str, Any]:
        """The valid interval the model read for one fact, kept only when it is well formed and grounded: both days
        parse, from is before to, and the phrase it cites is in the text and is not the fact's own value. Anything
        else is dropped here (and counted), and the rule-based reader gets its turn downstream."""
        vf, vt, phrase = ((f.get(k) or "").strip() for k in ("valid_from", "valid_to", "time_phrase"))
        if not vf and not vt:
            return {"time_read": "none"}

        def drop(why: str) -> dict[str, Any]:
            with self._lock:
                self.time_stats[why] = self.time_stats.get(why, 0) + 1
            return {"time_read": "dropped"}

        days = []
        for v in (vf, vt):
            try:
                days.append(dt.date.fromisoformat(v).isoformat() if v else None)
            except ValueError:
                return drop("bad_date")
        if days[0] and days[1] and days[0] >= days[1]:
            return drop("empty_interval")
        if not phrase or norm_text(phrase) not in norm_text(text):
            return drop("no_phrase")
        if value and norm_text(phrase) in norm_text(value):
            return drop("phrase_is_value")
        with self._lock:
            self.time_stats["kept"] = self.time_stats.get("kept", 0) + 1
        return {"valid_from": days[0], "valid_to": days[1], "time_phrase": phrase, "time_read": "read"}

    def define(self, card: ConceptCard, usages: list[str]) -> str:
        if card.definition:
            return card.definition
        data = self._call("define", "Write a one-sentence glossary definition for a term in a business ontology. "
                          "Say what it is, not how often it appears. No examples, no hedging.",
                          f"Term ({card.kind}): {card.label}\nExamples: {card.examples[:5]}\nUsages:\n" + "\n".join(f"- {u}" for u in usages[:5]))
        return (data or {}).get("definition") or f"{card.label} (definition pending review)."

    @staticmethod
    def _card(c: ConceptCard) -> str:
        return f"label: {c.label}\ndefinition: {c.definition or 'n/a'}\nexamples: {', '.join(c.examples[:6]) or 'n/a'}"

    def same_concept(self, a: ConceptCard, b: ConceptCard) -> tuple[str, float]:
        data = self._call("same_concept",
                          "Two candidate ontology elements were found in business documents. Decide how A relates to B: "
                          "same (one concept, two wordings; for properties, the same relation, or its inverse with the "
                          "arguments swapped), narrower (every A is a B), broader (every B is an A), or different. "
                          "Opposites (includes vs excludes) are different. Give your confidence from 0 to 1.",
                          f"Kind: {a.kind}\nA\n{self._card(a)}\n\nB\n{self._card(b)}")
        return ((data["verdict"], float(data["confidence"])) if data else ("different", 0.0))

    def choose_parent(self, child: ConceptCard, candidates: list[ConceptCard]) -> tuple[int | None, float]:
        if not candidates:
            return None, 0.0
        opts = "\n".join(f"{i}. {c.label}: {c.definition or 'n/a'}" for i, c in enumerate(candidates))
        data = self._call("choose_parent",
                          "Pick the direct parent class (is-a) for a class in a business ontology. Answer with the index of "
                          "the most specific candidate such that every instance of the class is an instance of it, or -1 "
                          "when none qualifies. Part-of and related-to are not is-a.",
                          f"Class\n{self._card(child)}\n\nCandidates\n{opts}")
        if not data or not (0 <= int(data["index"]) < len(candidates)):
            return None, float((data or {}).get("confidence", 0.0))
        return int(data["index"]), float(data["confidence"])

    @staticmethod
    def _fact(f: RawFact) -> str:
        tail = f.object if f.object is not None else f.value
        return f"({f.subject}) -[{f.predicate}]-> ({tail}), status: {f.status}"

    def verify(self, fact: RawFact, span_text: str) -> tuple[bool, float]:
        ctx = f"Text before the span (use it only to resolve pronouns, speakers and table column headers):\n{fact.context}\n\n" if fact.context else ""
        data = self._call("verify", "Check one extracted fact against its source span. supported is true only when the "
                          "span states the fact with that status, once pronouns and column headers are resolved from the "
                          "text before it. The fact's predicate may be a paraphrase of the span's wording.",
                          f"{ctx}Span: {span_text}\nFact: {self._fact(fact)}")
        return (bool(data["supported"]), float(data["confidence"])) if data else (False, 0.0)

    def judge_entailment(self, fact: RawFact, span_text: str) -> tuple[bool, str]:
        """Tier 4 judge on a stronger model than the extractor (used on samples by the evaluation harness)."""
        data = self._call("judge", "You are grading a knowledge extraction system. Decide whether the cited evidence entails the "
                          "fact, including its status (asserted, negated, hypothetical, requested). The evidence is a quote "
                          "and, when the system cited them, verbatim source lines that go with it (the header of the "
                          "quote's table, the speaker of the turn, an earlier sentence that names who a pronoun refers "
                          "to). Be strict: world knowledge does not count, only what the evidence says.",
                          f"Evidence:\n{span_text}\nFact: {self._fact(fact)}")
        return (bool(data["entailed"]), data.get("reason", "")) if data else (False, "judge unavailable")

    def cluster_entities(self, records: list[dict[str, Any]]) -> list[list[int]]:
        listing = "\n".join(f"{i}. {json.dumps(r, ensure_ascii=False)}" for i, r in enumerate(records))
        data = self._call("cluster", "Group records that refer to the same real-world entity (spelling and transcription "
                          "variants of one name). Different people or companies with similar names stay apart. Every index "
                          "appears in exactly one group.", listing)
        groups = (data or {}).get("groups") or []
        seen = {i for g in groups for i in g}
        return [[i for i in g if 0 <= i < len(records)] for g in groups] + [[i] for i in range(len(records)) if i not in seen]

    # The two steps below are used only when ONTOSVC_CONTRADICTION=model or ONTOSVC_SUMMARIES=model (see knowledge.py).
    def contradicts(self, new: dict[str, Any], old: dict[str, Any]) -> tuple[str, float]:
        """Does the newer fact end the older one? Asked only about pairs whose wording signals a change."""
        show = lambda f: json.dumps({k: f.get(k) for k in ("subject", "property", "value", "date", "quotes")}, ensure_ascii=False)  # noqa: E731
        data = self._call("contradict", "Two facts about the same subject and property, from different dates. Decide whether "
                          "the newer fact ends the older one. Answer contradicts only when the newer fact's quotes say that the "
                          "older value stopped holding (it was replaced, dropped, cancelled, moved away from). If both can hold "
                          "at once, or the quotes do not say, answer compatible.",
                          f"Newer fact: {show(new)}\nOlder fact: {show(old)}")
        return (data["verdict"], float(data["confidence"])) if data else ("compatible", 0.0)

    def summarize(self, entity: dict[str, Any], facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Sentences about one entity, each citing the ids of the facts it restates. Sentences that cite nothing are
        dropped by the caller, so nothing here can add knowledge."""
        listing = "\n".join(json.dumps(f, ensure_ascii=False) for f in facts)
        data = self._call("summarize", "Write a short summary of one entity from the facts listed, for a reader who does not "
                          "know it. At most eight plain sentences. Every sentence restates one or more of the facts and lists "
                          "their ids in fact_ids. Say nothing that is not in the facts. A fact with ended true no longer "
                          "holds: put it in the past tense with its dates. Keep denied, requested and hypothetical facts "
                          "marked as such. Lead with what holds now.",
                          f"Entity: {entity.get('name')} (a {entity.get('class')})\nFacts:\n{listing}")
        return list((data or {}).get("sentences") or [])

    consensus_samples = 3  # independent answers per consolidation pass; discovery keeps what a majority agrees on
    view = 0  # which independent reading of the corpus this object extracts for (see for_view)

    @property
    def discovery_views(self) -> int:
        """Independent readings that discovery merges by majority vote (ONTOSVC_DISCOVERY_VIEWS, 1 turns it off)."""
        return self.cfg.views

    def for_view(self, i: int) -> "ClaudeBackend":
        """The same backend (cache, ledger, budget, counters) drawing a separate extraction sample for reading i."""
        import copy

        b = copy.copy(self)
        b.view = i
        return b

    def canonicalize_types(self, types: list[dict[str, Any]], sample: int = 0) -> dict[str, tuple[str, str, str]]:
        """One global pass over every type word: label -> (canonical label, kind, parent label)."""
        tl = "\n".join(f"T{i} | {t['label']} | {t['n']} entities | e.g. {', '.join(t['examples'][:4])}" for i, t in enumerate(types))
        data = self._call("canon_types", CANON_TYPES_SYSTEM, f"Type words\n{tl}", sample)
        out: dict[str, tuple[str, str, str]] = {}
        for t in (data or {}).get("types", []):
            if 0 <= int(t["id"]) < len(types):
                lab = types[int(t["id"])]["label"]
                out[lab] = ((t.get("canonical") or lab).strip().lower(), t["kind"], (t.get("parent") or "").strip().lower())
        return out

    def canonicalize_predicates(self, predicates: list[dict[str, Any]], sample: int = 0) -> dict[str, tuple[str, bool, bool]]:
        """One global pass over every predicate wording per type signature: key -> (canonical wording, inverse, single valued)."""
        pl = "\n".join(f"P{i} | {p['label']} | {p['subject_type'] or '?'} -> {p['object_type'] or '?'} | {p['n']} facts | "
                       f"e.g. {p['example'][:160]}" for i, p in enumerate(predicates))
        data = self._call("canon_preds", CANON_PREDS_SYSTEM, f"Predicates\n{pl}", sample)
        out: dict[str, tuple[str, bool, bool]] = {}
        for q in (data or {}).get("predicates", []):
            if 0 <= int(q["id"]) < len(predicates) and (q.get("canonical") or "").strip():
                out[predicates[int(q["id"])]["key"]] = (q["canonical"].strip().lower(), bool(q["inverse"]), bool(q.get("single_valued")))
        return out

    def propose_parents(self, types: list[str], sample: int = 0) -> dict[str, list[str]]:
        """Taxonomy step on a bare list of type names: for each type, its direct parents among the others."""
        listing = "\n".join(f"T{i} | {t}" for i, t in enumerate(types))
        data = self._call("taxonomy", TAXONOMY_SYSTEM, f"Types\n{listing}", sample)
        out: dict[str, list[str]] = {}
        for t in (data or {}).get("types", []):
            if 0 <= int(t["id"]) < len(types):
                ps = [types[int(p)] for p in t.get("parents", []) if 0 <= int(p) < len(types) and int(p) != int(t["id"])]
                if ps:
                    out[types[int(t["id"])]] = ps
        return out

    def curate(self, message: str, ontology: dict[str, Any]) -> list[dict[str, Any]]:
        cl = ontology.get("classes", [])
        cl = list(cl.values()) if isinstance(cl, dict) else cl
        pr = ontology.get("properties", [])
        pr = list(pr.values()) if isinstance(pr, dict) else pr
        ids = {c["id"]: c["label"] for c in cl}
        classes = [f"{c['label']} (parent: {ids.get(c.get('parent') or '', 'none')})" for c in cl if c.get("status") != "deprecated"]
        props = [p["label"] for p in pr if p.get("status") != "deprecated"]
        data = self._call("curate", "Turn an ontology edit request into a list of operations. Refer to elements by their "
                          "label. Fields that an operation does not use are empty strings; 'into' lists the new class labels "
                          "of a split. Ops: rename(target,label), merge(source,target), split(source,into), "
                          "set_parent(target,parent), deprecate(target), add_class(label,parent), lock(target), "
                          "set_definition(target,definition), add_alias(target,alias).",
                          f"Classes: {classes}\nProperties: {props}\nRequest: {message}")
        ops = []
        for o in (data or {}).get("ops", []):
            op = {k: v for k, v in o.items() if v not in ("", [], None)}
            if op.get("op") == "split":
                op["into"] = [{"label": x} for x in o.get("into", [])]
            ops.append(op)
        return ops
