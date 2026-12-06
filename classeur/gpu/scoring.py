"""Scoring what an OCR engine read: answer-key fields, and numbers against a digital PDF's own text layer."""
import re
from collections import Counter

_SPACES = "   "
# A number: French money with spaced thousands ("1 234,56"), or digits with dots and commas ("1,234.56", "09").
# Plain spaces otherwise separate numbers: in a table's text layer they separate cells ("100 250.50").
# Signs are ignored: a dash is as often a date or range separator ("2026-09-30") as a minus.
_NUMBER = re.compile(rf"(?<![\d.,])(?:\d{{1,3}}(?:[{_SPACES}]\d{{3}})+,\d{{1,2}}(?!\d)|\d+(?:[.,]\d+)*)")
_AMOUNT = re.compile(rf"[+-]?[\d{_SPACES}.,]*\d[\d{_SPACES}.,]*")
_ISO_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
# A Code 39 barcode's caption, which text layers often space out ("* 2 0 2 6 R 7 *") while engines read the code.
_BARCODE_CAPTION = re.compile(r"\*(?: ?[0-9A-Z])+ ?\*")


def canonical(number: str) -> str:
    """One spelling per value: a separator followed by exactly 3 digits groups thousands, any other is the
    decimal point; leading and trailing zeros go. "1 234,56" and "1,234.56" → "1234.56", "09" → "9"."""
    parts = re.split(r"[.,]", re.sub(f"[{_SPACES}]", "", number.lstrip("+-")))
    whole, fraction = ("".join(parts[:-1]), parts[-1]) if len(parts) > 1 and len(parts[-1]) != 3 else ("".join(parts), "")
    whole, fraction = whole.lstrip("0") or "0", fraction.rstrip("0")
    return f"{whole}.{fraction}" if fraction else whole


def numbers(text: str) -> Counter:
    text = _BARCODE_CAPTION.sub(lambda m: m.group(0).replace(" ", ""), text)
    return Counter(canonical(n) for n in _NUMBER.findall(text))


_MONTHS = {1: "janvier|janv|january|jan", 2: "février|fevrier|févr|fevr|february|feb", 3: "mars|march|mar",
           4: "avril|avr|april|apr", 5: "mai|may", 6: "juin|june|jun", 7: "juillet|juil|july|jul",
           8: "août|aout|august|aug", 9: "septembre|sept|september|sep", 10: "octobre|october|oct",
           11: "novembre|november|nov", 12: "décembre|decembre|déc|december|dec"}


def _amount_pattern(value: str) -> str:
    """One amount however it is written: "8 925", "8,925.00", "€8925", "0000008925", never "8 926"."""
    whole, _, fraction = canonical(value).partition(".")
    groups = [whole[max(0, end - 3):end] for end in range(len(whole), 0, -3)][::-1]
    tail = rf"[.,]{fraction}0*" if fraction else r"(?:[.,]0+)?"
    return rf"(?<![\d.,])0*{f'[{_SPACES}.,]?'.join(groups)}{tail}(?!\d|[.,]\d)"


def _date_pattern(y: str, m: str, d: str) -> str:
    """Day first or in words, never month first: 03/10/2026, 2026-10-03, 3 octobre 2026, 03-Oct-2026,
    October 3, 2026. All refer to 3 October."""
    day, names = rf"0?{int(d)}", _MONTHS[int(m)]
    return (rf"(?<!\d)(?:{day}[/.\-]0?{int(m)}[/.\-]{y}|{y}-{m}-{d}"
            rf"|{day}(?:er|st|nd|rd|th)?[\s.\-]+(?:{names})\.?[\s.,\-]+{y}"
            rf"|(?:{names})\.?\s+{day}(?:st|nd|rd|th)?,?\s+{y})(?!\d)")


def field_found(expected: str, text: str) -> bool:
    value = expected.strip()
    if _AMOUNT.fullmatch(value):
        return re.search(_amount_pattern(value), text) is not None
    if date := _ISO_DATE.fullmatch(value):
        return re.search(_date_pattern(*date.groups()), text, re.IGNORECASE) is not None
    squash = lambda s: " ".join(s.casefold().split())
    return squash(value) in squash(text)


def score(answers: list[dict], texts: dict[tuple[int, int], str]) -> dict[str, float]:
    """Per field, the share of answers whose value is in the OCR text of their page."""
    found, asked = Counter(), Counter()
    for answer in answers:
        text = texts.get((answer["document_id"], answer["page"]), "")
        for field, value in answer["fields"].items():
            asked[field] += 1
            found[field] += field_found(str(value), text)
    return {field: found[field] / asked[field] for field in asked}


def number_recall(expected: str, ocr_text: str) -> tuple[int, int]:
    """How many of the numbers in `expected` (repeats counted) the OCR text also holds, out of how many."""
    wanted = numbers(expected)
    return sum((wanted & numbers(ocr_text)).values()), sum(wanted.values())
