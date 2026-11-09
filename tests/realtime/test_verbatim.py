"""verbatim_match: did the model say the scripted words?"""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from orqest.realtime import verbatim_match


@given(st.text())
def test_verbatim_match_is_reflexive(s):
    assert verbatim_match(s, s)


@given(st.text(), st.text())
def test_verbatim_match_is_symmetric(a, b):
    assert verbatim_match(a, b) == verbatim_match(b, a)


def test_verbatim_tolerates_punctuation_and_number_words():
    assert verbatim_match("Booked: Mon 07:00.", "booked mon seven o'clock")
    assert verbatim_match("zeven uur", "07:00")
    assert not verbatim_match("Tue", "Mon")


@pytest.mark.parametrize(
    ("expected", "spoken"),
    [
        ("Is that right?", "is that   right"),
        ("It’s “done” — really", 'it\'s "done" - really'),
        ("I'll add three swims", "I’ll add 3 swims"),
        ("twenty-one", "21"),
        ("twenty one", "21"),
        ("ninety-nine", "99"),
        ("one hundred", "100"),
        ("a hundred", "100"),
        ("zero", "0"),
        ("eenentwintig", "21"),
        ("tweeëntwintig", "22"),
        ("drieënveertig", "43"),
        ("honderd", "100"),
        ("één", "1"),
        ("vijftien", "15"),
        ("Monday at seven, Thursday at seven", "Monday at 7, Thursday at 7"),
        ("at 07:30", "at seven thirty"),
        ("om 19.00 uur", "om negentien uur"),
        ("om zeven uur", "om 7"),
        ("at 7 o clock", "at 07:00"),
        ("€12", "12"),
        ("€3.50", "3.50"),
        ("-5 degrees", "minus five degrees"),
        ("−5", "-5"),
        ("07:00-08:00", "07:00 08:00"),
        ("it costs 5.", "it costs 5"),
        ("", ""),
    ],
)
def test_equivalent_forms_match(expected, spoken):
    assert verbatim_match(expected, spoken)


@pytest.mark.parametrize(
    ("expected", "spoken"),
    [
        ("Monday at seven", "Monday at eight"),
        ("07:00", "07:30"),
        ("21", "twenty two"),
        ("three swims", "three swims and a coffee"),
        ("Is that right?", "That is right."),
        ("19:00", "seven"),  # 24-hour vs 12-hour is not guessed: a mismatch is the safe answer
        ("not", "no"),
        ("twenty one hundred", "100"),  # only "one", "a" or "een" make a hundred
        ("€0.05", "€0.5"),
        ("€3.05", "€3.5"),
        ("€1,000", "€1.0"),
        ("at 7:05", "at 7.5"),
        ("om 7.05 uur", "om 7.5 uur"),
        ("-5 degrees", "5 degrees"),
        ("−5 degrees", "5 degrees"),
    ],
)
def test_different_words_do_not_match(expected, spoken):
    assert not verbatim_match(expected, spoken)


def test_huge_digit_strings_do_not_crash():
    big = "9" * 10_000
    assert verbatim_match(big, big)
    assert verbatim_match("0" + big, big)
