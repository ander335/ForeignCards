# Unit tests for dot-delimited flashcard parser, comma-separated translations, and context notes.

import pytest
from services.card_parser import (
    MAX_CONTEXT_LEN,
    MAX_TRANSLATION_LEN,
    CardParseError,
    ParsedCard,
    has_card_delimiter,
    parse_card_line,
    parse_card_lines,
    parse_translations,
    parse_translations_and_context,
)


def test_parse_two_fields_and_trailing_android_dot():
    assert parse_card_line("kestävä. устойчивый") == ParsedCard(term="kestävä", translations=("устойчивый",))
    assert parse_card_line("kestävä. устойчивый.") == ParsedCard(term="kestävä", translations=("устойчивый",))
    assert parse_card_line("tangle. запутываться в клубок") == ParsedCard(
        term="tangle", translations=("запутываться в клубок",)
    )


def test_parse_multi_meaning_and_context():
    assert parse_card_line("bowl. миска, чашка") == ParsedCard(term="bowl", translations=("миска", "чашка"))
    assert parse_card_line("vieressä. у, возле (послелог)") == ParsedCard(
        term="vieressä", translations=("у", "возле"), context="послелог"
    )
    assert parse_card_line("vieressä. у, возле, (послелог),") == ParsedCard(
        term="vieressä", translations=("у", "возле"), context="послелог"
    )


def test_parse_translations_vs_parse_translations_and_context():
    assert parse_translations("миска, чашка,") == ("миска", "чашка")
    assert parse_translations("сделать (кого-то, что-то), выполнить") == ("сделать (кого-то, что-то)", "выполнить")
    assert parse_translations("у, возле (послелог)") == ("у", "возле (послелог)")
    assert parse_translations_and_context("у, возле (послелог)") == (("у", "возле"), "послелог")
    assert parse_translations_and_context("слово (разг., устар.)") == (("слово",), "разг., устар.")
    assert parse_translations_and_context("сделать (а, б), выполнить (разг., кн.)") == (
        ("сделать (а, б)", "выполнить"),
        "разг., устар." if False else "разг., кн.",
    )
    assert parse_translations_and_context("(только в мн. ч.)") == (("(только в мн. ч.)",), None)
    assert parse_translations_and_context("слово ()") == (("слово",), None)


def test_parse_four_fields_preserves_periods_in_example():
    card = parse_card_line("kestävä. устойчивый. ˈkestævæ. Kestävä kehitys on tärkeää. Hyvä.")
    assert card == ParsedCard(
        term="kestävä",
        translations=("устойчивый",),
        transcription="ˈkestævæ",
        example="Kestävä kehitys on tärkeää. Hyvä.",
    )


def test_parse_skip_transcription_double_dot():
    card = parse_card_line("take off. взлетать.. The plane took off on time.")
    assert card == ParsedCard(
        term="take off",
        translations=("взлетать",),
        transcription=None,
        example="The plane took off on time.",
    )


def test_parse_escaped_literal_dot():
    card = parse_card_line(r"do sth\. . делать что-л\.")
    assert card == ParsedCard(term="do sth.", translations=("делать что-л.",))


def test_parse_multiline_batch_ignores_blank_lines():
    raw = "\n  ahoj. привет  \n\n  děkuji. спасибо, благодарю (вежл\\.). ˈɟɛkujɪ\n"
    cards = parse_card_lines(raw)
    assert cards == [
        ParsedCard(term="ahoj", translations=("привет",)),
        ParsedCard(term="děkuji", translations=("спасибо", "благодарю"), context="вежл.", transcription="ˈɟɛkujɪ"),
    ]


def test_parse_sanitizes_html():
    card = parse_card_line(r"<b>dog</b>. <i>собака</i>, пёс (разг\.)")
    assert card == ParsedCard(term="dog", translations=("собака", "пёс"), context="разг.")


@pytest.mark.parametrize(
    "bad_input",
    ["", "   ", "no_delimiter", ". only_translation", "only_term.", "only_term.   ", "term. ,", "term. a, , b"],
)
def test_parse_invalid_lines_raise(bad_input):
    with pytest.raises(CardParseError):
        parse_card_line(bad_input)


@pytest.mark.parametrize("bad_transl", ["", "   ", ",", "a, , b", "a, b, ,", "<b></b>, b"])
def test_parse_translations_rejects_empty_segments(bad_transl):
    with pytest.raises(CardParseError):
        parse_translations(bad_transl)


def test_parse_length_limits():
    assert parse_translations("a" * MAX_TRANSLATION_LEN) == ("a" * MAX_TRANSLATION_LEN,)
    with pytest.raises(CardParseError, match="Translation exceeds"):
        parse_translations("a" * (MAX_TRANSLATION_LEN + 1))

    ok_ctx = "c" * MAX_CONTEXT_LEN
    assert parse_translations_and_context(f"meaning ({ok_ctx})") == (("meaning",), ok_ctx)
    with pytest.raises(CardParseError, match="Context exceeds"):
        parse_translations_and_context(f"meaning ({'c' * (MAX_CONTEXT_LEN + 1)})")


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
