# Unit tests for dot-delimited flashcard parser.

import pytest
from services.card_parser import CardParseError, ParsedCard, has_card_delimiter, parse_card_line, parse_card_lines


def test_parse_two_fields_and_trailing_android_dot():
    assert parse_card_line("kestävä. устойчивый") == ParsedCard(term="kestävä", translation="устойчивый")
    assert parse_card_line("kestävä. устойчивый.") == ParsedCard(term="kestävä", translation="устойчивый")


def test_parse_four_fields_preserves_periods_in_example():
    card = parse_card_line("kestävä. устойчивый. ˈkestævæ. Kestävä kehitys on tärkeää. Hyvä.")
    assert card == ParsedCard(
        term="kestävä",
        translation="устойчивый",
        transcription="ˈkestævæ",
        example="Kestävä kehitys on tärkeää. Hyvä.",
    )


def test_parse_skip_transcription_double_dot():
    card = parse_card_line("take off. взлетать.. The plane took off on time.")
    assert card == ParsedCard(
        term="take off",
        translation="взлетать",
        transcription=None,
        example="The plane took off on time.",
    )


def test_parse_escaped_literal_dot():
    card = parse_card_line(r"do sth\. . делать что-л\.")
    assert card == ParsedCard(term="do sth.", translation="делать что-л.")


def test_parse_multiline_batch_ignores_blank_lines():
    raw = "\n  ahoj. привет  \n\n  děkuji. спасибо. ˈɟɛkujɪ\n"
    cards = parse_card_lines(raw)
    assert cards == [
        ParsedCard(term="ahoj", translation="привет"),
        ParsedCard(term="děkuji", translation="спасибо", transcription="ˈɟɛkujɪ"),
    ]


def test_parse_sanitizes_html():
    card = parse_card_line("<b>dog</b>. <i>собака</i>")
    assert card == ParsedCard(term="dog", translation="собака")


@pytest.mark.parametrize("bad_input", ["", "   ", "no_delimiter", ". only_translation", "only_term.", "only_term.   "])
def test_parse_invalid_lines_raise(bad_input):
    with pytest.raises(CardParseError):
        parse_card_line(bad_input)


def test_parse_batch_fails_fast_with_line_number():
    with pytest.raises(CardParseError, match="Line 2"):
        parse_card_lines("ok. хорошо\ninvalid_line_without_dot\nstill. ещё")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", False),
        ("привет", False),
        (r"do sth\.", False),
        ("term. translation", True),
        ("term.", True),
    ],
)
def test_has_card_delimiter(text, expected):
    assert has_card_delimiter(text) is expected
