"""Read the time a question is about.

A question can name a time on either axis. "Which plan was Acme on in March?" is about the world (valid time).
"What did we believe in March about Acme's plan?" is about our own knowledge (transaction time). Both can
appear in one question. This module finds the expressions, works out the dates they mean relative to today,
and decides which axis each one belongs to. It is rules only: no model call, the same answer every time, and
every decision is returned so the chat can show it and let a person change it.
"""
from __future__ import annotations

import calendar
import datetime as dt
import re
from dataclasses import dataclass
from typing import Any

MONTHS: dict[str, int] = {}
for _i in range(1, 13):
    MONTHS[calendar.month_name[_i].lower()] = _i
    MONTHS[calendar.month_abbr[_i].lower()] = _i
MONTHS["sept"] = 9
_M = "|".join(sorted(MONTHS, key=len, reverse=True))
_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
        "ten": 10, "eleven": 11, "twelve": 12}
_ORD = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4}

# Words that say the question is about what the system held, not about the world.
BELIEF = re.compile(
    r"\b(?:we|you|the (?:system|graph|knowledge base|record|records|agents?))\s+(?:\w+\s+)?"
    r"(?:believe[ds]?|know|knew|think|thought|ha[ds]|have|held|hold|understand|understood|record(?:ed)?|say|said|show(?:ed)?|assumed?)\b"
    r"|\b(?:believed|on record|recorded|as (?:we )?(?:knew|known|understood|recorded)|as known)\b"
    r"|\b(?:our|the system'?s?) (?:knowledge|records?|understanding|beliefs?|view)\b", re.I)
# Words that ask how knowledge moved rather than what it was.
CHANGES = re.compile(r"\bwhat(?:'s| is| was| has| have)?\s+(?:been\s+)?(?:changed|new|corrected|updated|learned|learnt|added)\b"
                     r"|\bwhat (?:did|have) we (?:learn(?:ed|t)?|correct(?:ed)?|add(?:ed)?|chang(?:e|ed))\b|\bwhat changed\b", re.I)
HISTORY = re.compile(r"\b(?:history|over time|timeline|evolv\w+|chang(?:e|ed|es|ing) over|how (?:did|has|have) .{1,60} chang(?:e|ed)"
                     r"|every (?:value|plan|change)|all the (?:values|changes)|ever (?:been|had|on|use[ds]?))\b", re.I)


@dataclass
class TimeRef:
    """One time expression: the half-open range of days [start, end) it names and where it sits in the question."""
    start: dt.date
    end: dt.date
    label: str
    span: tuple[int, int]
    now: bool = False   # "today", "currently": an explicit request for the present
    lead: str = ""      # the word in front: since, before, until, end of ...

    @property
    def point(self) -> bool:
        return (self.end - self.start).days == 1


def _d(d: dt.date) -> str:
    return f"{d.day} {calendar.month_abbr[d.month]} {d.year}"


def _month(y: int, m: int) -> tuple[dt.date, dt.date]:
    return dt.date(y, m, 1), dt.date(y + (m == 12), m % 12 + 1, 1)


def _shift_months(d: dt.date, n: int) -> dt.date:
    k = d.year * 12 + d.month - 1 + n
    y, m = divmod(k, 12)
    return dt.date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def _quarter(y: int, q: int) -> tuple[dt.date, dt.date]:
    a = dt.date(y, 3 * q - 2, 1)
    return a, _shift_months(a, 3)


def find(text: str, today: dt.date | None = None) -> list[TimeRef]:
    """Every time expression in the text, left to right, without overlaps."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    out: list[TimeRef] = []
    taken: list[tuple[int, int]] = []

    def free(m: re.Match[str]) -> bool:
        return all(m.end() <= a or m.start() >= b for a, b in taken)

    def add(m: re.Match[str], start: dt.date, end: dt.date, label: str, now: bool = False) -> None:
        lead = re.search(r"(end of|start of|beginning of|early|late|since|after|before|until|till|up to|by|as of|from)\s+(?:the\s+)?$",
                         text[max(0, m.start() - 22):m.start()], re.I)
        taken.append(m.span())
        out.append(TimeRef(start, end, label, m.span(), now, lead.group(1).lower() if lead else ""))

    def year_for(month: int, day: int, word: str | None) -> int:
        """The year meant by a month with no year: the most recent one that is not in the future ("last": strictly before this month)."""
        y = today.year
        if (word or "").lower() == "next":
            return y if (month, day) > (today.month, today.day) else y + 1
        if (word or "").lower() == "last":
            return y if month < today.month else y - 1
        return y if (month, day) <= (today.month, today.day) or (word or "").lower() == "this" else y - 1

    for m in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", text):
        try:
            d = dt.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            continue
        add(m, d, d + dt.timedelta(1), _d(d))
    for pat, day_g, mon_g, yr_g in ((rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_M})\b\.?(?:\s*,?\s*(\d{{4}}))?", 1, 2, 3),
                                    (rf"\b({_M})\b\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?!\d)(?:\s*,?\s*(\d{{4}}))?", 2, 1, 3)):
        for m in re.finditer(pat, text, re.I):
            if not free(m):
                continue
            mon, day = MONTHS[m[mon_g].lower()], int(m[day_g])
            try:
                d = dt.date(int(m[yr_g]) if m[yr_g] else year_for(mon, day, None), mon, day)
            except ValueError:
                continue
            add(m, d, d + dt.timedelta(1), _d(d))
    for m in re.finditer(rf"\b(?:(last|this|next)\s+)?({_M})\b\.?(?:\s+(?:of\s+)?(\d{{4}}))?", text, re.I):
        if not free(m):
            continue
        word = m[2].lower()
        if word == "may" and not (m[1] or m[3] or re.search(r"\b(?:in|of|since|during|until|by|before|after|from|to|for)\s+$", text[:m.start()], re.I)):
            continue  # "may" the verb
        if word in ("mar", "jan", "dec", "sep", "oct", "nov", "aug", "jul", "jun", "apr", "feb", "sept") and text[m.start(2):m.end(2)].islower() \
                and not (m[1] or m[3] or re.search(r"\b(?:in|of|since|during|until|by|before|after|from|to)\s+$", text[:m.start()], re.I)):
            continue  # a lower-case abbreviation with nothing around it is more likely another word
        mon = MONTHS[word]
        y = int(m[3]) if m[3] else year_for(mon, 1, m[1])
        a, b = _month(y, mon)
        add(m, a, b, f"{calendar.month_name[mon]} {y}")
    for m in re.finditer(r"\b(?:Q([1-4])|(first|second|third|fourth|1st|2nd|3rd|4th)\s+quarter)(?:\s+(?:of\s+)?(\d{4}))?\b", text, re.I):
        if not free(m):
            continue
        q = int(m[1]) if m[1] else _ORD[m[2].lower()]
        y = int(m[3]) if m[3] else (today.year if _quarter(today.year, q)[0] <= today else today.year - 1)
        add(m, *_quarter(y, q), f"Q{q} {y}")
    for m in re.finditer(r"\b(last|this|previous|past)\s+(week|month|quarter|year)\b", text, re.I):
        if not free(m):
            continue
        back, unit = m[1].lower() != "this", m[2].lower()
        if unit == "week":
            a = today - dt.timedelta(today.weekday() + (7 if back else 0))
            add(m, a, a + dt.timedelta(7), ("last week" if back else "this week") + f" (from {_d(a)})")
        elif unit == "month":
            a = _shift_months(today.replace(day=1), -1 if back else 0)
            add(m, *_month(a.year, a.month), f"{calendar.month_name[a.month]} {a.year}")
        elif unit == "quarter":
            q = (today.month - 1) // 3 + 1
            y, q = (today.year, q) if not back else ((today.year, q - 1) if q > 1 else (today.year - 1, 4))
            add(m, *_quarter(y, q), f"Q{q} {y}")
        else:
            y = today.year - (1 if back else 0)
            add(m, dt.date(y, 1, 1), dt.date(y + 1, 1, 1), str(y))
    for m in re.finditer(rf"\b(\d+|{'|'.join(_NUM)})\s+(day|week|month|year)s?\s+ago\b", text, re.I):
        if not free(m):
            continue
        n = int(m[1]) if m[1].isdigit() else _NUM[m[1].lower()]
        unit = m[2].lower()
        d = today - dt.timedelta(n if unit == "day" else 7 * n) if unit in ("day", "week") else _shift_months(today, -n * (12 if unit == "year" else 1))
        add(m, d, d + dt.timedelta(1), _d(d))
    for m in re.finditer(r"\byesterday\b", text, re.I):
        if free(m):
            d = today - dt.timedelta(1)
            add(m, d, d + dt.timedelta(1), _d(d))
    for m in re.finditer(r"\b(?:in|during|of|for|since|before|after|by|until|from)\s+((?:19|20)\d{2})\b(?!-)", text, re.I):
        if free(m):
            y = int(m[1])
            taken.append(m.span(1))
            out.append(TimeRef(dt.date(y, 1, 1), dt.date(y + 1, 1, 1), str(y), m.span(1), False, m[0].split()[0].lower()))
    for m in re.finditer(r"\b(?:today|right now|now|currently|at present|presently|at the moment|these days)\b", text, re.I):
        if free(m):
            add(m, today, today + dt.timedelta(1), "now", now=True)
    return sorted(out, key=lambda r: r.span)


def _end_instant(d: dt.date) -> str:
    """The last microsecond before day d begins, as the store writes instants."""
    t = dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc) - dt.timedelta(microseconds=1)
    return t.isoformat(timespec="microseconds")


def read(question: str, today: dt.date | None = None) -> dict[str, Any]:
    """The time scope of a question.

    Returns {"valid": {...} | None, "known": {...} | None, "intent": lookup | history | changes, "spans": [...]}.
    valid has either `at` (a day) or `from` / `to` (a period, `to` exclusive); known has `at` (an instant) and,
    for a question about changes, `from`. `now: True` on either means the question asked for the present in words.
    """
    today = today or dt.datetime.now(dt.timezone.utc).date()
    refs = find(question, today)
    belief = BELIEF.search(question)
    changes = CHANGES.search(question)
    dated = [r for r in refs if not r.now]
    tx_ref: TimeRef | None = None
    if (belief or changes) and dated:
        cue = (belief or changes).start()  # type: ignore[union-attr]
        # with two dates the one nearest the belief words is the day of knowledge, the other the day in the world
        tx_ref = min(dated, key=lambda r: (min(abs(r.span[0] - cue), abs(r.span[1] - cue)), r.span[0]))
    valid_refs = [r for r in refs if r is not tx_ref]
    out: dict[str, Any] = {"valid": None, "known": None, "intent": "changes" if changes else "history" if HISTORY.search(question) else "lookup",
                           "spans": [list(r.span) for r in refs]}
    tomorrow = today + dt.timedelta(1)
    if tx_ref is not None:
        r = tx_ref
        if changes or r.lead in ("since", "after", "from"):
            if out["intent"] == "changes":
                out["known"] = {"from": dt.datetime(r.start.year, r.start.month, r.start.day, tzinfo=dt.timezone.utc).isoformat(timespec="microseconds"),
                                "at": None if r.end >= tomorrow or r.lead in ("since", "after", "from") else _end_instant(r.end),
                                "label": f"since {r.label}" if r.lead in ("since", "after", "from") or r.end >= tomorrow else f"during {r.label}", "source": "question"}
            else:  # "what did we know after March": the state once March was over
                out["known"] = {"at": None if r.end >= tomorrow else _end_instant(r.end + dt.timedelta(0)), "label": f"after {r.label}", "source": "question"}
        elif r.lead in ("before", "start of", "beginning of", "early"):
            out["known"] = {"at": _end_instant(r.start) if r.lead == "before" else _end_instant(r.start + dt.timedelta(1)),
                            "label": f"{'just before' if r.lead == 'before' else 'at the start of'} {r.label}", "source": "question"}
        elif r.end >= tomorrow:
            out["known"] = {"at": None, "label": "now", "source": "question", "now": True}
        else:
            out["known"] = {"at": _end_instant(r.end), "label": f"on {r.label}" if r.point else f"at the end of {r.label}", "source": "question"}
    explicit_now = any(r.now for r in valid_refs)
    v = [r for r in valid_refs if not r.now]
    if len(v) >= 2 and re.search(r"\b(?:between|from)\b", question[:v[0].span[0]], re.I):
        a, b = v[0], v[1]
        out["valid"] = {"from": a.start.isoformat(), "to": b.end.isoformat(), "label": f"{a.label} to {b.label}", "source": "question"}
    elif v:
        r = v[0]
        if r.lead in ("since", "after", "from"):
            out["valid"] = {"from": (r.start if r.lead != "after" else r.end).isoformat(), "to": None, "label": f"since {r.label}", "source": "question"}
            if out["intent"] == "lookup":
                out["intent"] = "history"
        elif r.lead in ("before", "until", "till", "up to", "by"):
            d = r.start - dt.timedelta(1) if r.lead == "before" else r.end - dt.timedelta(1)
            out["valid"] = {"at": d.isoformat(), "label": f"{'just before' if r.lead == 'before' else 'at the end of'} {r.label}" if not r.point or r.lead == "before" else r.label, "source": "question"}
        elif r.lead in ("end of", "late"):
            out["valid"] = {"at": (r.end - dt.timedelta(1)).isoformat(), "label": f"the end of {r.label}", "source": "question"}
        elif r.lead in ("start of", "beginning of", "early"):
            out["valid"] = {"at": r.start.isoformat(), "label": f"the start of {r.label}", "source": "question"}
        elif r.point:
            out["valid"] = {"at": r.start.isoformat(), "label": r.label, "source": "question"}
        else:
            out["valid"] = {"from": r.start.isoformat(), "to": r.end.isoformat(), "label": r.label, "source": "question"}
    elif explicit_now:
        out["valid"] = {"at": None, "label": "now", "source": "question", "now": True}
    return out
