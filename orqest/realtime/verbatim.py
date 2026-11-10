"""Check that a spoken transcript says the scripted words.

``verbatim_match`` compares word sequences after normalising what a
transcript is free to vary: case, whitespace, punctuation, curly quotes,
dashes and accents, and numbers written as digits or words (0–100 and clock
times, in English and Dutch). It does not guess between 12- and 24-hour
times or read fractions like "half past": those come back as a mismatch,
which is the safe answer for a check that flags lines to a human. Currency
symbols are ignored ("€12" is "12"); decimals and thousands stay as written
("0.05" is neither "0.5" nor "0,05"), and a minus sign before a digit is the
word "minus".
"""

from __future__ import annotations

import re
import unicodedata

__all__ = ["verbatim_match"]

_EN_UNITS = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
}
_EN_TEENS = {
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
_EN_TENS = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
# Accents are stripped before lookup, so "één" is "een" and "tweeëntwintig"
# is "tweeentwintig".
_NL_UNITS = {
    "nul": 0,
    "een": 1,
    "twee": 2,
    "drie": 3,
    "vier": 4,
    "vijf": 5,
    "zes": 6,
    "zeven": 7,
    "acht": 8,
    "negen": 9,
}
_NL_TEENS = {
    "tien": 10,
    "elf": 11,
    "twaalf": 12,
    "dertien": 13,
    "veertien": 14,
    "vijftien": 15,
    "zestien": 16,
    "zeventien": 17,
    "achttien": 18,
    "negentien": 19,
}
_NL_TENS = {
    "twintig": 20,
    "dertig": 30,
    "veertig": 40,
    "vijftig": 50,
    "zestig": 60,
    "zeventig": 70,
    "tachtig": 80,
    "negentig": 90,
}

_NUMBER_WORDS: dict[str, int] = {
    **_EN_UNITS,
    **_EN_TEENS,
    **_EN_TENS,
    **_NL_UNITS,
    **_NL_TEENS,
    **_NL_TENS,
    "hundred": 100,
    "honderd": 100,
    "eenhonderd": 100,
    # Dutch writes 21–99 as one word: unit + "en" + tens ("eenentwintig").
    **{
        unit + "en" + tens: u + t
        for unit, u in _NL_UNITS.items()
        if u > 0
        for tens, t in _NL_TENS.items()
    },
}
_HUNDRED = {"hundred", "honderd"}
_ONE_BEFORE_HUNDRED = {"one", "a", "een"}
_CLOCK_WORDS = {"oclock", "uur"}

_QUOTES = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",
        "′": "'",
        "`": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "‟": '"',
        "″": '"',
    }
)
_DASHES = re.compile(r"[‐-―−-]")
_CLOCK = re.compile(r"(?<![0-9])([0-9]{1,2}):([0-9]{2})(?![0-9])")
_DUTCH_CLOCK = re.compile(r"(?<![0-9])([0-9]{1,2})\.([0-9]{2})(?=\s*uur\b)")
# A minus sign before a digit, not a dash inside a word or a range ("07:00-08:00").
_SIGN = re.compile(r"(?<![\w])[-\u2212](?=[0-9])")
# Digit groups joined by "." or "," stay one token: "0.05" is not "0 5".
_TOKEN = re.compile(r"[0-9]+(?:[.,][0-9]+)+|[^\W_]+")


def verbatim_match(expected: str, spoken: str) -> bool:
    """True when ``spoken`` says the same words as ``expected``."""
    return _words(expected) == _words(spoken)


def _words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    text = _SIGN.sub(" minus ", text.translate(_QUOTES))
    text = _DASHES.sub(" ", text)
    text = _CLOCK.sub(_clock, text)
    text = _DUTCH_CLOCK.sub(_clock, text)
    text = text.replace("'", "")  # o'clock, I'll, 's avonds
    return _canonical(_TOKEN.findall(text))


def _clock(match: re.Match[str]) -> str:
    """ "07:00" -> "7", "07:30" -> "7 30": how the time is said, give or take
    "o'clock" or "uur", which are dropped after any number."""
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 24 or minute > 59:
        return match.group(0)
    return f" {hour} " if minute == 0 else f" {hour} {minute} "


def _canonical(tokens: list[str]) -> list[str]:
    out: list[str] = []
    after_number = False
    previous = ""
    i = 0
    while i < len(tokens):
        token = tokens[i]
        following = tokens[i + 1] if i + 1 < len(tokens) else ""
        if after_number and token in _CLOCK_WORDS:
            after_number = False
            i += 1
            continue
        if after_number and token == "o" and following == "clock":
            after_number = False
            i += 2
            continue
        if token in _EN_TENS and following in _EN_UNITS and _EN_UNITS[following] > 0:
            out.append(str(_EN_TENS[token] + _EN_UNITS[following]))
            after_number, previous = True, token + following
            i += 2
            continue
        if token in _HUNDRED and previous in _ONE_BEFORE_HUNDRED and out:
            out.pop()
            out.append("100")
            after_number, previous = True, token
        elif token.isascii() and token.isdigit():  # a standalone integer: "07" is "7"
            out.append(token.lstrip("0") or "0")
            after_number, previous = True, token
        elif token in _NUMBER_WORDS:
            out.append(str(_NUMBER_WORDS[token]))
            after_number, previous = True, token
        else:
            out.append(token)
            after_number, previous = False, token
        i += 1
    return out
