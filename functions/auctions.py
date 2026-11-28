"""Auction due-diligence checklist (pure, stdlib — unit-testable).

AGENTS.md §Auction lists what a buyer must settle before bidding on an izsoles auction:
clear title / no inherited debts, occupancy, an interior inspection and cash for the full
price within the payment window. An announcement can only *raise* doubts about these; it
can never prove them. So every check is either "flagged" (the text names a risk) or
"unverified" (nothing found, or only a seller's claim) — never "passed". The evidence
lists the announcement words that led to the status so the family can see why.
"""
from __future__ import annotations

import re

CHECKS = ("title_debt", "occupancy", "inspection", "cash_ready")
UNVERIFIED = "unverified"
FLAGGED = "flagged"

# Registered encumbrances, mortgages, prohibitions or debts named in the announcement.
_TITLE_DEBT = re.compile(
    r"\w*(?:parād(?!ī)|apgrūtinājum|ieķīlājum|hipotēk|aizliegum|piedzinēj)\w*", re.IGNORECASE
)
# Only a share of the flat is sold ("1/2 domājamo daļu no divistabu dzīvokļa"). The building
# share that comes with every flat ("kopīpašuma 2090/72790 domājamās daļas") does not match.
_PART_SHARE = re.compile(
    r"\b\d+/\d+\s+domājam\w*\s+daļ\w*\s+no\s+(?:\w+\s+)?dzīvokļ\w*", re.IGNORECASE
)
# Tenants or residents. "neizīrēts" (not let) is a claim, not a risk, so it is excluded
# here and kept as evidence below. The infinitive "izīrēt" is skipped: it appears in the
# standard "may not … iznomāt (izīrēt)" encumbrance wording of most bailiff sales.
_OCCUPIED = re.compile(
    r"(?<!ne)izīrēt[sa]\b|\w*īrniek\w*|īres līgum\w*|deklarēt\w*|\w*iemītniek\w*",
    re.IGNORECASE,
)
_NOT_LET = re.compile(r"\bneizīrēt\w*", re.IGNORECASE)
_NO_INSPECTION = re.compile(
    r"(?:nav iespējam|netiek|nenodrošin|neiespējam|nebūs|nav paredzēt)[^.]{0,60}?apskat\w*"
    r"|apskat\w*[^.]{0,60}?(?:nav iespējam\w*|netiek|nenodrošin\w*|neiespējam\w*|nebūs|nav paredzēt\w*)",
    re.IGNORECASE,
)
_INSPECTION = re.compile(r"apskat\w*(?:\s+[^\s,;]+){0,3}", re.IGNORECASE)
# Payment windows such as "viena mēneša laikā", "divu nedēļu laikā", "30 (trīsdesmit) dienu laikā".
_WINDOW = re.compile(
    r"\b(?:\d+|\w+)\s+(?:\(\w+\)\s+)?(?:darba\s+)?(?:mēneš\w*|nedēļ\w*|dien\w*)\s+laikā",
    re.IGNORECASE,
)
_PAY = re.compile(r"samaks", re.IGNORECASE)


def _unique(words: list[str]) -> list[str]:
    seen: list[str] = []
    for word in words:
        word = " ".join(word.split()).rstrip(" .")
        if word and word.lower() not in (w.lower() for w in seen):
            seen.append(word)
    return seen


def _payment_window(text: str) -> list[str]:
    """The payment window nearest a 'samaksa/jāsamaksā' mention (within ~150 chars)."""
    pays = [m.start() for m in _PAY.finditer(text)]
    best: tuple[int, str] | None = None
    for match in _WINDOW.finditer(text):
        for pos in pays:
            gap = min(abs(match.start() - pos), abs(match.end() - pos))
            if gap <= 150 and (best is None or gap < best[0]):
                best = (gap, match.group(0))
    return [best[1]] if best else []


def assess_due_diligence(text: str) -> dict:
    """Return the checklist for an auction announcement: check -> status + evidence."""
    text = text or ""
    debt = _unique(_PART_SHARE.findall(text) + _TITLE_DEBT.findall(text))
    occupied = _unique(_OCCUPIED.findall(text))
    no_inspection = _unique(_NO_INSPECTION.findall(text))
    return {
        "title_debt": {"status": FLAGGED if debt else UNVERIFIED, "evidence": debt[:4]},
        "occupancy": {
            "status": FLAGGED if occupied else UNVERIFIED,
            "evidence": (occupied or _unique(_NOT_LET.findall(text)))[:3],
        },
        "inspection": {
            "status": FLAGGED if no_inspection else UNVERIFIED,
            "evidence": (no_inspection or _unique(_INSPECTION.findall(text)))[:1],
        },
        # Only the buyer can confirm cash for the full price; the text gives the deadline.
        "cash_ready": {"status": UNVERIFIED, "evidence": _payment_window(text)},
    }
