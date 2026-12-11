"""Numbers <-> words, Pakistani style (lakh / crore grouping).

english_words_to_int: reads the "amount in words" line on a bill,
  e.g. "Two Lac Eighty Two Thousand Two Hundred Only" -> 282200.
int_to_roman_urdu: builds spoken readbacks from VERIFIED numbers,
  e.g. 314600 -> "teen lakh chaudah hazaar chhe sau".
  Code writes what the voice says; the LLM never does.
"""

from __future__ import annotations

import re

_EN_SMALL = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
    "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50, "sixty": 60,
    "seventy": 70, "eighty": 80, "ninety": 90,
}
_EN_SCALE = {
    "hundred": 100,
    "thousand": 1_000,
    "lac": 100_000, "lacs": 100_000, "lakh": 100_000, "lakhs": 100_000, "lak": 100_000,
    "crore": 10_000_000, "crores": 10_000_000, "cr": 10_000_000,
    "million": 1_000_000,
}
_EN_FILLER = {"and", "only", "rupees", "rupee", "rs", "pkr", "/-", "-", "", "of"}


def english_words_to_int(text: str) -> int | None:
    """Parse amount-in-words. Returns None if any word is unknown."""
    if not text:
        return None
    tokens = re.split(r"[\s,\-/.]+", text.lower())
    total = 0      # completed lakh/crore/thousand groups
    current = 0    # group being built (< 1000 before a scale word)
    seen = False
    for t in tokens:
        if t in _EN_FILLER:
            continue
        if t in _EN_SMALL:
            current += _EN_SMALL[t]
            seen = True
        elif t == "hundred":
            current = (current or 1) * 100
            seen = True
        elif t in _EN_SCALE:
            total += (current or 1) * _EN_SCALE[t]
            current = 0
            seen = True
        else:
            return None
    return total + current if seen else None


# 0-99 in Urdu are irregular, so they are listed, not computed.
_UR = (
    "sifar ek do teen chaar paanch chhe saat aath nau "
    "das gyaarah baarah terah chaudah pandrah solah satrah athaarah unnees "
    "bees ikkees baaees teyees chaubees pachchees chhabbees sattaaees atthaaees untees "
    "tees iktees battees taintees chauntees paintees chhattees saintees artees untaalees "
    "chaalees iktaalees bayaalees taintaalees chawaalees paintaalees chhiyaalees saintaalees artaalees unchaas "
    "pachaas ikyaavan baavan tirpan chauvan pachpan chhappan sattaavan atthaavan unsath "
    "saath iksath baasath tirsath chausath painsath chhiyaasath sarsath arsath unhattar "
    "sattar ikhattar bahattar tihattar chauhattar pachhattar chhihattar sathattar athhattar unnaasi "
    "assi ikyaasi bayaasi tiraasi chauraasi pachaasi chhiyaasi sattaasi atthaasi nawaasi "
    "nawway ikyaanway baanway tiraanway chauraanway pachaanway chhiyaanway sattaanway atthaanway ninyaanway"
).split()
assert len(_UR) == 100


def int_to_roman_urdu(n: int) -> str:
    """Whole rupees -> Roman Urdu words with crore/lakh/hazaar/sau grouping."""
    if n < 0:
        return "minus " + int_to_roman_urdu(-n)
    if n < 100:
        return _UR[n]
    parts = []
    for size, word in ((10_000_000, "crore"), (100_000, "lakh"), (1_000, "hazaar"), (100, "sau")):
        if n >= size:
            q, n = divmod(n, size)
            parts.append(f"{int_to_roman_urdu(q)} {word}")
    if n:
        parts.append(_UR[n])
    return " ".join(parts)


def pk_digits(n: int) -> str:
    """282200 -> '2,82,200' (Pakistani digit grouping, for text readbacks)."""
    s = str(abs(n))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        s = ",".join(groups + [tail])
    return ("-" if n < 0 else "") + s


_URS = (
    "صفر ایک دو تین چار پانچ چھ سات آٹھ نو "
    "دس گیارہ بارہ تیرہ چودہ پندرہ سولہ سترہ اٹھارہ انیس "
    "بیس اکیس بائیس تئیس چوبیس پچیس چھبیس ستائیس اٹھائیس انتیس "
    "تیس اکتیس بتیس تینتیس چونتیس پینتیس چھتیس سینتیس اڑتیس انتالیس "
    "چالیس اکتالیس بیالیس تینتالیس چوالیس پینتالیس چھیالیس سینتالیس اڑتالیس انچاس "
    "پچاس اکاون باون ترپن چون پچپن چھپن ستاون اٹھاون انسٹھ "
    "ساٹھ اکسٹھ باسٹھ ترسٹھ چونسٹھ پینسٹھ چھیاسٹھ سڑسٹھ اڑسٹھ انہتر "
    "ستر اکہتر بہتر تہتر چوہتر پچھتر چھہتر ستتر اٹھتر اناسی "
    "اسی اکیاسی بیاسی تراسی چوراسی پچاسی چھیاسی ستاسی اٹھاسی نواسی "
    "نوے اکیانوے بانوے ترانوے چورانوے پچانوے چھیانوے ستانوے اٹھانوے ننانوے"
).split()
assert len(_URS) == 100


def int_to_urdu_script(n: int) -> str:
    """Whole numbers -> Urdu-script words (crore/lakh/hazaar/sau), for the ElevenLabs voice. Code, not the model,
    decides how a number is said."""
    if n < 0:
        return "منفی " + int_to_urdu_script(-n)
    if n < 100:
        return _URS[n]
    parts = []
    for size, word in ((10_000_000, "کروڑ"), (100_000, "لاکھ"), (1_000, "ہزار"), (100, "سو")):
        if n >= size:
            q, n = divmod(n, size)
            parts.append(f"{int_to_urdu_script(q)} {word}")
    if n:
        parts.append(_URS[n])
    return " ".join(parts)
