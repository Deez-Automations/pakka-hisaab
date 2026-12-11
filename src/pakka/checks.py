"""Deterministic checks on a parchi that the AI has read.

The AI only reads. This module decides. A parchi writes the same money
several ways (bags x rate = line, lines = total, figures = words,
payments + balance = total), so a misreading shows up as a broken equation.

All money is whole rupees (int). No floats anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .numwords import english_words_to_int

VERIFIED = "VERIFIED"          # every possible cross-check ran and passed
UNVERIFIABLE = "UNVERIFIABLE"  # readable, but nothing on the paper to cross-check
FAILED = "FAILED"              # a check failed or a needed value is unreadable


@dataclass
class Finding:
    check: str
    ok: bool
    detail: str
    field: str | None = None  # which field to re-read or ask about
    ur: str = ""              # the same finding in Roman Urdu, for the owner/staff


@dataclass
class Verdict:
    status: str
    findings: list[Finding] = field(default_factory=list)

    @property
    def failures(self) -> list[Finding]:
        return [f for f in self.findings if not f.ok]

    @property
    def checks_passed(self) -> int:
        return sum(1 for f in self.findings if f.ok and f.check != "readable")


def _int(v) -> int | None:
    """Accept ints, or strings like '1,85,000/-' that the reader may return."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if v.is_integer() else None
    s = str(v).strip().lower()
    if s in {"nil", "nill", "0", "zero", "-"}:
        return 0
    digits = "".join(ch for ch in s if ch.isdigit())
    return int(digits) if digits else None


def check_parchi(p: dict) -> Verdict:
    """Run every check the parchi allows and return one verdict.

    Expected shape (any value may be None when the reader could not see it):
      {"lines": [{"desc", "qty", "rate", "amount"}],
       "total": int, "total_in_words": str,
       "payments": [{"method", "to", "amount"}], "balance": int | "Nil"}
    """
    findings: list[Finding] = []
    lines = p.get("lines") or []
    total = _int(p.get("total"))

    # 1. Readability: a line with an amount but no readable number is a hole.
    for i, ln in enumerate(lines, 1):
        for key in ("amount",):
            if ln.get(key) is None:
                findings.append(Finding("readable", False, f"line {i}: {key} unreadable", f"lines[{i-1}].{key}", f"Line {i} ki raqam parhi nahi ja rahi"))
    # A one-line parchi often has no separate total: the line IS the total.
    # (Derived, so lines_sum must NOT count it as a passed cross-check.)
    total_derived = False
    if total is None and len(lines) == 1:
        total = _int(lines[0].get("amount"))
        total_derived = total is not None
    if total is None and lines:
        findings.append(Finding("readable", False, "total unreadable", "total", "Total parha nahi ja raha"))

    # 2. Each line: qty x rate = amount.
    for i, ln in enumerate(lines, 1):
        qty, rate, amt = _int(ln.get("qty")), _int(ln.get("rate")), _int(ln.get("amount"))
        if qty is not None and rate is not None and amt is not None:
            ok = qty * rate == amt
            findings.append(Finding(
                "line_math", ok,
                f"line {i}: {qty} x {rate:,} = {qty*rate:,}" + ("" if ok else f" but paper says {amt:,}"),
                None if ok else f"lines[{i-1}]",
                "" if ok else f"Line {i}: {qty} x {rate:,} = {qty*rate:,} banta hai, parchi pe {amt:,} likha hai",
            ))

    # 3. Lines add up to the total.
    amounts = [_int(ln.get("amount")) for ln in lines]
    if not total_derived and total is not None and amounts and all(a is not None for a in amounts):
        s = sum(amounts)
        ok = s == total
        findings.append(Finding(
            "lines_sum", ok,
            f"lines sum to {s:,}" + ("" if ok else f" but total says {total:,}"),
            None if ok else "total",
            "" if ok else f"Lines ka jor {s:,} banta hai, total {total:,} likha hai",
        ))

    # 4. Total in figures = total in words.
    words = p.get("total_in_words")
    if total is not None and words:
        w = english_words_to_int(words)
        if w is None:
            findings.append(Finding("words_match", False, f"could not parse words: {words!r}", "total_in_words", "Lafzon mein likhi raqam samajh nahi aayi"))
        else:
            ok = w == total
            findings.append(Finding(
                "words_match", ok,
                f"words say {w:,}" + ("" if ok else f" but figures say {total:,}"),
                None if ok else "total_in_words",
                "" if ok else f"Lafzon mein {w:,} likha hai, hindson mein {total:,}",
            ))

    # 5. Payments + balance = total.
    payments = p.get("payments") or []
    paid = [_int(x.get("amount")) for x in payments]
    balance = _int(p.get("balance"))
    if total is not None and payments and all(a is not None for a in paid) and balance is not None:
        got = sum(paid) + balance
        ok = got == total
        findings.append(Finding(
            "payments_balance", ok,
            f"paid {sum(paid):,} + balance {balance:,} = {got:,}" + ("" if ok else f" but total is {total:,}"),
            None if ok else "balance",
            "" if ok else f"Payment {sum(paid):,} + baqaya {balance:,} = {got:,}, lekin total {total:,} hai",
        ))

    if any(not f.ok for f in findings):
        status = FAILED
    elif any(f.ok for f in findings):
        status = VERIFIED
    else:
        status = UNVERIFIABLE
    return Verdict(status, findings)
