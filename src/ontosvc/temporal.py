"""Valid time from wording.

A statement in a call or a page is made on one day but can be about another: "they moved to Enterprise
two weeks ago", "on the Team plan since March", "the contract runs until 30 June", "they no longer use
the connector". `resolve` reads such expressions in the sentence that supports a fact and turns them
into a valid interval, relative to the day the source was said or written. It is deterministic and
needs no model, so it runs for every backend; a backend may also supply the interval itself.

Only expressions with a cue word count. A bare date in a sentence is as likely to be a value (a renewal
date) as the time the fact held, so it is left alone.
"""
from __future__ import annotations

import calendar
import datetime as dt
import re
from dataclasses import dataclass

MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})
MONTHS["sept"] = 9
NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
       "ten": 10, "eleven": 11, "twelve": 12, "couple of": 2, "a couple of": 2, "few": 3, "a few": 3}
_MON = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_NUM = r"(?:\d+|a couple of|couple of|a few|few|an?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
_UNIT = r"(day|week|month|quarter|year)s?"
# an absolute or relative time expression; order matters (most specific first)
_EXPR = re.compile(
    rf"(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})"
    rf"|(?P<dmy>\d{{1,2}})(?:st|nd|rd|th)?(?: of)? (?P<dmy_m>{_MON})\.?,?(?: (?P<dmy_y>\d{{4}}))?"
    rf"|(?P<mdy_m>{_MON})\.? (?P<mdy>\d{{1,2}})(?:st|nd|rd|th)?(?:,? (?P<mdy_y>\d{{4}}))?(?![\d-])"
    rf"|(?P<my_m>{_MON})\.?(?: of)?,? (?P<my_y>\d{{4}})"
    rf"|\bq(?P<q>[1-4])(?:(?: of)?,? (?P<q_y>\d{{4}}))?(?![\w-])"
    rf"|(?P<ago_n>{_NUM})(?P<ago_h1> and a half)? (?P<ago_u>{_UNIT})(?P<ago_h2> and a half)? ago"
    rf"|the (?P<bl_u>week|month) before last"
    rf"|(?:the )?(?P<edge>beginning|start|end) of (?:the|this|last|next) (?P<edge_u>year|month|quarter)"
    rf"|(?P<season>spring|summer|autumn|fall|winter)(?: of)? (?P<season_y>\d{{4}})"
    rf"|the (?P<dom>\d{{1,2}})(?:st|nd|rd|th)(?! of)"
    rf"|in (?P<in_n>{_NUM}) (?P<in_u>{_UNIT})(?:' time)?"
    rf"|(?P<rel>last|this|next) (?P<rel_u>week|month|quarter|year)"
    rf"|(?P<word>yesterday|today|tomorrow)"
    rf"|(?:the )?(?:start|beginning|end) of (?P<of_y>\d{{4}})"
    rf"|(?P<m_only>{_MON})(?![a-z])"
    rf"|(?<![\d$€£.,])(?P<y_only>(?:19|20)\d{{2}})(?![\d%-])", re.I)
_START = r"since|as of|as from|starting(?: from| on| in)?|effective(?: from| on)?|beginning(?: on| in)?|from|by"
_END = r"until|till|up to|through|thru|ending(?: on| in)?|ends(?: on| in)?|ended(?: on| in)?|expires?(?: on| in)?|expired(?: on| in)?|expiring(?: on| in)?|valid (?:to|until)|runs (?:to|until|through)"
_AT = r"on|in|at|during|back in"
_CUE = re.compile(rf"\b(?P<cue>{_START}|{_END}|{_AT})\s+(?:the\s+)?(?:(?P<part>early|mid|late|(?:the\s+)?(?:beginning|start|end)\s+of)[\s-]+)?$", re.I)
_FOR = re.compile(rf"\b(?:has|have|'s|'ve) been\b[^.;]*?\bfor (?P<n>{_NUM}) (?P<u>{_UNIT})\b", re.I)
_FOR_LAST = re.compile(rf"\bfor (?:the |over the )?(?:last|past) (?P<n>{_NUM}) (?P<u>{_UNIT})\b", re.I)
_BETWEEN = re.compile(r"\bbetween\s+(?:the\s+)?$", re.I)
_ENDED = re.compile(r"\b(no longer|not any ?more|any ?more|used to|formerly|previously|stopped|ceased|discontinued|"
                    r"was (?:on|using|with|at)|were (?:on|using|with|at)|churned|cancell?ed|left us|moved (?:off|away from)|switched (?:off|away from))\b", re.I)


@dataclass
class Hit:
    valid_from: str | None = None
    valid_to: str | None = None
    rule: str = ""
    phrase: str = ""
    ended: bool = False  # the wording says the fact no longer holds on the day of the statement

    def __bool__(self) -> bool:
        return bool(self.valid_from or self.valid_to or self.ended)


def _n(tok: str) -> int:
    tok = tok.lower()
    return int(tok) if tok.isdigit() else NUM.get(tok, 1)


def _shift_months(d: dt.date, n: int) -> dt.date:
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return dt.date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def _shift(d: dt.date, n: int, unit: str) -> dt.date:
    unit = unit.lower().rstrip("s")
    if unit == "day":
        return d + dt.timedelta(days=n)
    if unit == "week":
        return d + dt.timedelta(weeks=n)
    return _shift_months(d, n * {"month": 1, "quarter": 3, "year": 12}[unit])


def _nearest(ref: dt.date, month: int, day: int | None, past_only: bool) -> dt.date:
    """A month (and day) with no year: the occurrence closest to the reference day, or the latest past one."""
    cands = []
    for y in (ref.year - 1, ref.year, ref.year + 1):
        try:
            cands.append(dt.date(y, month, day or 1))
        except ValueError:
            cands.append(dt.date(y, month, calendar.monthrange(y, month)[1]))
    if past_only:
        cands = [c for c in cands if c <= ref] or cands[:1]
        return max(cands)
    return min(cands, key=lambda c: abs((c - ref).days))


def _period(m: re.Match[str], ref: dt.date, past_only: bool) -> tuple[dt.date, dt.date] | None:
    """The [start, end) days an expression denotes."""
    g = m.groupdict()
    day = dt.timedelta(days=1)
    try:
        if g["iso"]:
            d = dt.date.fromisoformat(g["iso"])
            return d, d + day
        if g["dmy"] or g["mdy"]:
            dd, mm, yy = (g["dmy"], g["dmy_m"], g["dmy_y"]) if g["dmy"] else (g["mdy"], g["mdy_m"], g["mdy_y"])
            mon = MONTHS[mm.lower().rstrip(".")]
            d = dt.date(int(yy), mon, int(dd)) if yy else _nearest(ref, mon, int(dd), past_only)
            return d, d + day
        if g["my_m"]:
            d = dt.date(int(g["my_y"]), MONTHS[g["my_m"].lower()], 1)
            return d, _shift_months(d, 1)
        if g["q"]:
            d = dt.date(int(g["q_y"] or ref.year), 3 * int(g["q"]) - 2, 1)
            return d, _shift_months(d, 3)
        if g["ago_n"]:
            d = _shift(ref, -_n(g["ago_n"]), g["ago_u"])
            if g["ago_h1"] or g["ago_h2"]:
                half = {"year": (6, "month"), "month": (15, "day"), "week": (4, "day"), "quarter": (6, "week"), "day": (0, "day")}[g["ago_u"].lower().rstrip("s")]
                d = _shift(d, -half[0], half[1])
            return d, d + day
        if g["bl_u"]:
            if g["bl_u"].lower() == "week":
                d = ref - dt.timedelta(days=ref.weekday()) - dt.timedelta(weeks=2)
                return d, d + dt.timedelta(weeks=1)
            d = _shift_months(ref.replace(day=1), -2)
            return d, _shift_months(d, 1)
        if g["edge"]:
            k = {"the": 0, "this": 0, "last": -1, "next": 1}[re.search(r"of (the|this|last|next)", m.group(0), re.I).group(1).lower()]  # type: ignore[union-attr]
            u = g["edge_u"].lower()
            a = (dt.date(ref.year + k, 1, 1) if u == "year" else _shift_months(ref.replace(day=1), k) if u == "month"
                 else _shift_months(dt.date(ref.year, 3 * ((ref.month - 1) // 3) + 1, 1), 3 * k))
            b = _shift_months(a, {"year": 12, "month": 1, "quarter": 3}[u])
            return (b - day, b) if g["edge"].lower() == "end" else (a, a + day)
        if g["season"]:
            d = dt.date(int(g["season_y"]), {"spring": 3, "summer": 6, "autumn": 9, "fall": 9, "winter": 12}[g["season"].lower()], 1)
            return d, _shift_months(d, 3)
        if g["dom"]:
            d = ref.replace(day=min(int(g["dom"]), calendar.monthrange(ref.year, ref.month)[1]))
            d = d if d <= ref else _shift_months(d, -1)
            return d, d + day
        if g["in_n"]:
            d = _shift(ref, _n(g["in_n"]), g["in_u"])
            return d, d + day
        if g["rel"]:
            k = {"last": -1, "this": 0, "next": 1}[g["rel"].lower()]
            u = g["rel_u"].lower()
            if u == "week":
                d = ref - dt.timedelta(days=ref.weekday()) + dt.timedelta(weeks=k)
                return d, d + dt.timedelta(weeks=1)
            if u == "month":
                d = _shift_months(ref.replace(day=1), k)
                return d, _shift_months(d, 1)
            if u == "quarter":
                d = _shift_months(dt.date(ref.year, 3 * ((ref.month - 1) // 3) + 1, 1), 3 * k)
                return d, _shift_months(d, 3)
            d = dt.date(ref.year + k, 1, 1)
            return d, dt.date(ref.year + k + 1, 1, 1)
        if g["word"]:
            d = ref + dt.timedelta(days={"yesterday": -1, "today": 0, "tomorrow": 1}[g["word"].lower()])
            return d, d + day
        if g["of_y"]:
            y = int(g["of_y"])
            return (dt.date(y, 12, 31), dt.date(y + 1, 1, 1)) if "end" in m.group(0).lower() else (dt.date(y, 1, 1), dt.date(y, 1, 2))
        if g["m_only"]:
            d = _nearest(ref, MONTHS[g["m_only"].lower()], None, past_only)
            return d, _shift_months(d, 1)
        if g["y_only"]:
            y = int(g["y_only"])
            return dt.date(y, 1, 1), dt.date(y + 1, 1, 1)
    except (ValueError, KeyError):
        return None
    return None


def resolve(text: str, ref_date: str | None, exclude: tuple[str, ...] = ()) -> Hit:
    """Valid interval stated in `text`, relative to `ref_date` (the day of the source, YYYY-MM-DD).

    `exclude` lists strings that are the fact's own value or object: a time expression inside one of them is
    the value, not the time the fact held. Returns an empty Hit when the wording says nothing about time."""
    try:
        ref = dt.date.fromisoformat((ref_date or "")[:10])
    except ValueError:
        return Hit()
    low = text.lower()
    spans = [(low.find(x.lower()), low.find(x.lower()) + len(x)) for x in exclude if x and low.find(x.lower()) >= 0]
    hit = Hit()
    ms = list(_EXPR.finditer(text))
    i = 0
    while i < len(ms):
        m = ms[i]
        i += 1
        if any(a <= m.start() < b for a, b in spans):
            continue
        before = text[:m.start()]
        relative = bool(m.group("ago_n") or m.group("rel") or m.group("word") or m.group("in_n") or m.group("bl_u"))
        cue_m = _CUE.search(before)
        cue = cue_m.group("cue").lower() if cue_m else ""
        if m.group("in_n"):
            cue = "starting"
        btw = _BETWEEN.search(before)
        if not cue and not relative and not btw:
            continue
        if (m.group("m_only") or m.group("y_only")) and cue in ("at", "on", ""):
            continue  # "on May", "at 2024" are not dates
        is_start, is_end = bool(re.fullmatch(_START, cue)), bool(re.fullmatch(_END, cue))
        per = _period(m, ref, past_only=cue.startswith("since") or cue == "back in")
        if per is None:
            continue
        start, end = per
        part = (cue_m.group("part") or "").lower() if cue_m else ""
        if cue == "by" or (is_start and "end" in part):
            start = end if (cue == "by" and "end" in part) or "end" in part else start  # "by the end of June": from 1 July
        nxt = ms[i] if i < len(ms) else None
        gap = text[m.end():nxt.start()].strip().lower() if nxt else ""
        if nxt is not None and ((cue == "from" and gap in ("to", "until", "till", "through", "-", "–")) or (btw and gap == "and")):
            per2 = _period(nxt, ref, past_only=False)
            if per2:
                hit = Hit(start.isoformat(), (per2[1] if gap == "through" else per2[0]).isoformat(), "from_to", text[m.start():nxt.end()])
                i += 1
                continue
        if btw:
            continue
        phrase = text[cue_m.start():m.end()] if cue_m else m.group(0)
        if is_end:
            inclusive = cue.startswith(("through", "thru", "runs through")) or "expire" in cue or "ends" in cue or "ending" in cue
            inclusive = (inclusive or "end" in part) and not ("start" in part or "beginning" in part)  # "until the end of June": to 1 July
            hit.valid_to, hit.rule, hit.phrase = (end if inclusive else start).isoformat(), hit.rule or "until", hit.phrase or phrase
        elif is_start or relative or cue in ("on", "in", "at", "during", "back in"):
            if hit.valid_from is None:
                hit.valid_from = start.isoformat()
                hit.rule, hit.phrase = ("since" if is_start else "relative" if relative else "at"), phrase
    dur = _FOR.search(text) or _FOR_LAST.search(text)
    if dur and hit.valid_from is None and hit.valid_to is None:
        hit.valid_from, hit.rule, hit.phrase = _shift(ref, -_n(dur.group("n")), dur.group("u")).isoformat(), "since", dur.group(0)
    e = _ENDED.search(text)
    if e and not any(a <= e.start() < b for a, b in spans):
        hit.ended = True
        if hit.valid_to is None:
            # all the wording tells us is that it had stopped by the day of the statement (or by the stated day)
            if hit.valid_from and hit.rule in ("relative", "at") and hit.valid_from <= ref.isoformat():
                hit.valid_to, hit.valid_from = hit.valid_from, None
            else:
                hit.valid_to = ref.isoformat()
        hit.rule = (hit.rule + "+ended") if hit.rule else "ended"
        hit.phrase = hit.phrase or e.group(0)
    if hit.valid_from and hit.valid_to and hit.valid_from >= hit.valid_to:
        return Hit()
    return hit
