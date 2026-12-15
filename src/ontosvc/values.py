"""Literal detection and type normalisation (dates to ISO 8601, money to amount plus ISO 4217)."""
from __future__ import annotations

import re

MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]
_MON = "|".join(m.capitalize() for m in MONTHS)
DATE_RX = re.compile(rf"\b(?:(\d{{4}})-(\d{{2}})-(\d{{2}})|({_MON}) (\d{{1,2}}), (\d{{4}})|(\d{{1,2}}) ({_MON}) (\d{{4}}))\b")
MONEY_RX = re.compile(r"(?:\$\s?([\d,]+(?:\.\d+)?)(k)?|\b(USD|EUR|GBP) ([\d,]+(?:\.\d+)?)|\b([\d,]+(?:\.\d+)?) (dollars|euros|pounds))")
INT_RX = re.compile(r"(?<![\w.$-])\d[\d,]*(?:\.\d+)?(?![\w-])")
EMAIL_RX = re.compile(r"\[EMAIL_[0-9a-f]{8}\]|\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_CUR = {"dollars": "USD", "euros": "EUR", "pounds": "GBP"}


def find_values(text: str) -> list[tuple[int, int, str, str]]:
    """Non-overlapping (start, end, datatype, normalised) literals, longest patterns first."""
    out: list[tuple[int, int, str, str]] = []

    def add(m: re.Match, dtype: str, norm: str) -> None:
        if not any(m.start() < e and s < m.end() for s, e, _, _ in out):
            out.append((m.start(), m.end(), dtype, norm))

    for m in EMAIL_RX.finditer(text):
        add(m, "string", m.group())
    for m in DATE_RX.finditer(text):
        add(m, "date", normalize(m.group(), "date")[1])
    for m in MONEY_RX.finditer(text):
        add(m, "money", normalize(m.group(), "money")[1])
    for m in INT_RX.finditer(text):
        add(m, "integer" if "." not in m.group() else "number", m.group().replace(",", ""))
    return sorted(out)


def normalize(raw: object, datatype: str | None = None) -> tuple[str, str]:
    """Return (datatype, canonical string). Unknown shapes fall back to a trimmed, lowercased string."""
    s = str(raw).strip()
    if datatype in (None, "date"):
        m = DATE_RX.fullmatch(s)
        if m:
            if m.group(1):
                return "date", f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
            mon, day, year = (m.group(4), m.group(5), m.group(6)) if m.group(4) else (m.group(8), m.group(7), m.group(9))
            return "date", f"{year}-{MONTHS.index(mon.lower()) + 1:02d}-{int(day):02d}"
    if datatype in (None, "money"):
        m = MONEY_RX.fullmatch(s) or re.fullmatch(r"([\d,]+(?:\.\d+)?) (USD|EUR|GBP)", s)
        if m and m.re is not MONEY_RX:
            return "money", f"{float(m.group(1).replace(',', '')):.2f} {m.group(2)}"
        if m:
            if m.group(1):
                amt, cur = float(m.group(1).replace(",", "")) * (1000 if m.group(2) else 1), "USD"
            elif m.group(3):
                amt, cur = float(m.group(4).replace(",", "")), m.group(3)
            else:
                amt, cur = float(m.group(5).replace(",", "")), _CUR[m.group(6)]
            return "money", f"{amt:.2f} {cur}"
    if datatype in (None, "integer", "number"):
        if re.fullmatch(r"-?\d[\d,]*", s):
            return "integer", str(int(s.replace(",", "")))
        if re.fullmatch(r"-?\d[\d,]*\.\d+", s):
            return "number", str(float(s.replace(",", "")))
    if datatype == "boolean" and s.lower() in ("true", "false", "yes", "no"):
        return "boolean", "true" if s.lower() in ("true", "yes") else "false"
    if EMAIL_RX.fullmatch(s):
        return "string", s
    return ("enum" if datatype == "enum" else "string"), " ".join(s.lower().split())


def compatible(datatype: str, found: str) -> bool:
    """Whether a detected literal type satisfies a declared property datatype."""
    if datatype == found:
        return True
    return (datatype, found) in {("number", "integer"), ("string", "enum"), ("enum", "string"), ("string", "integer"),
                                 ("string", "number")}


def tolerant_equal(a: str, b: str, datatype: str) -> bool:
    """Attribute-tolerant match: numerics within 1%, strings with token F1 >= 0.8."""
    from .text import token_f1

    if a == b:
        return True
    if datatype in ("integer", "number", "money"):
        try:
            x, y = float(a.split()[0]), float(b.split()[0])
        except ValueError:
            return False
        return a.split()[1:] == b.split()[1:] and abs(x - y) <= 0.01 * max(abs(x), abs(y))
    return datatype in ("string", "enum") and token_f1(a, b) >= 0.8
