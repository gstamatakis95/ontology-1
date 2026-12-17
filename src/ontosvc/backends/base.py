"""The contract between the pipeline and a model backend.

The pipeline is a deterministic workflow of narrow steps. A backend supplies the judgement in
each step (read a chunk, define a term, compare two concepts, pick a parent, verify a fact,
cluster entity records, parse a curator request). Everything else (grounding, canonicalisation,
hierarchy and constraint induction, validation, calibration, routing) is shared code, so a
rule-based backend and an LLM backend are scored by the same harness.
"""
from __future__ import annotations

from typing import Any, Protocol

from pydantic import BaseModel, Field


class Mention(BaseModel):
    text: str
    start: int  # chunk-relative character offsets
    end: int
    type_label: str | None = None
    pronoun: bool = False
    refers_to: str | None = None  # resolved name for a pronoun


class RawFact(BaseModel):
    subject: str
    subject_type: str | None = None
    predicate: str
    object: str | None = None
    object_type: str | None = None
    value: str | None = None  # literal as written, for attribute facts
    datatype: str | None = None
    status: str = "asserted"  # asserted | negated | hypothetical | requested
    quote: str = ""
    start: int = 0  # chunk-relative span of the quote
    end: int = 0
    speaker: str | None = None
    confidence: float = 0.8
    context: str = ""  # text just before the quote (and the table header), for resolving pronouns when verifying
    valid_from: str | None = None  # when the fact started to hold, if the backend read it from the wording (YYYY-MM-DD)
    valid_to: str | None = None  # when it stopped holding
    time_phrase: str | None = None  # the words of the source that give that time, verbatim
    # How the backend dealt with valid time for this fact: None = it does not read time (the rules decide);
    # "read" = it gave the interval above; "none" = it looked and the text gives this fact no time (the rules are
    # not asked: they would date it by any date in the sentence); "dropped" = it gave one that failed the checks.
    time_read: str | None = None
    cited_context: str = ""  # verbatim source lines stored with the evidence so that it reads on its own (see extraction.cite_context)


class TypeHint(BaseModel):
    kind: str  # subclass | synonym | definition
    a: str
    b: str
    quote: str = ""
    start: int = 0
    end: int = 0


class Extraction(BaseModel):
    mentions: list[Mention] = Field(default_factory=list)
    facts: list[RawFact] = Field(default_factory=list)
    hints: list[TypeHint] = Field(default_factory=list)


class SchemaView(BaseModel):
    """The slice of the ontology shown to the extractor (labels, definitions, examples)."""
    classes: list[dict[str, Any]] = Field(default_factory=list)  # label, definition, aliases, parent, examples
    properties: list[dict[str, Any]] = Field(default_factory=list)  # label, kind, domain, range, aliases, enum_values
    examples: list[dict[str, Any]] = Field(default_factory=list)  # human corrections used as few-shot guidance
    forbidden: list[str] = Field(default_factory=list)
    closed: bool = False  # closed = only known classes and properties may be emitted
    type_lexicon: list[str] = Field(default_factory=list)  # candidate type words seen so far (discovery passes)


class ConceptCard(BaseModel):
    label: str
    definition: str = ""
    examples: list[str] = Field(default_factory=list)
    kind: str = "class"


class Usage(BaseModel):
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    cache_hits: int = 0


class BudgetExceeded(RuntimeError):
    """Raised before a model call that would take spend past the configured cap."""


class StepBackend(Protocol):
    name: str
    usage: Usage

    def prepare(self, chunks: list[Any]) -> dict[str, Any]:
        """Document-level context shared by every chunk (for example who 'we' refers to)."""

    def extract(self, chunk: Any, schema: SchemaView, context: dict[str, Any]) -> Extraction: ...

    def define(self, card: ConceptCard, usages: list[str]) -> str: ...

    def same_concept(self, a: ConceptCard, b: ConceptCard) -> tuple[str, float]:
        """'same' | 'narrower' (a is a kind of b) | 'broader' | 'different', with confidence."""

    def choose_parent(self, child: ConceptCard, candidates: list[ConceptCard]) -> tuple[int | None, float]: ...

    def verify(self, fact: RawFact, span_text: str) -> tuple[bool, float]: ...

    def cluster_entities(self, records: list[dict[str, Any]]) -> list[list[int]]: ...

    def curate(self, message: str, ontology: dict[str, Any]) -> list[dict[str, Any]]:
        """Turn a natural-language edit request into draft ops that reference elements by label."""
