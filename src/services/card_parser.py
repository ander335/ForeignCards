# Dot-delimited flashcard parser supporting single-card and multi-line batch entry.

import re
from dataclasses import dataclass
from typing import List, Optional
from core.security_utils import InputValidator

_SPLIT_RE = re.compile(r"(?<!\\)\.")
MAX_TERM_LEN = 300
MAX_TRANSLATION_LEN = 500
MAX_TRANSCRIPTION_LEN = 200
MAX_EXAMPLE_LEN = 1000


class CardParseError(ValueError):
    # Raised when one or more card lines fail dot-delimited format validation.
    pass


@dataclass(frozen=True)
class ParsedCard:
    term: str
    translation: str
    transcription: Optional[str] = None
    example: Optional[str] = None


def has_card_delimiter(text: str) -> bool:
    # Return True when text contains at least one unescaped '.' card field delimiter.
    return bool(text and _SPLIT_RE.search(text))


def _clean_field(raw: str, max_length: int) -> Optional[str]:
    # Unescape literal dots, sanitize text, and convert empty strings to None.
    unescaped = raw.replace(r"\.", ".")
    cleaned = InputValidator.sanitize_text(unescaped, max_length=max_length)
    return cleaned if cleaned else None


def parse_card_line(line: str) -> ParsedCard:
    # Parse a single 'term. translation[. transcription[. example]]' line.
    if not line or not line.strip(): raise CardParseError("Empty card line")
    parts = _SPLIT_RE.split(line.strip(), maxsplit=3)
    if len(parts) < 2: raise CardParseError("Expected at least 'term. translation'")
    term = _clean_field(parts[0], MAX_TERM_LEN)
    translation = _clean_field(parts[1], MAX_TRANSLATION_LEN)
    if not term: raise CardParseError("Missing term before first '.'")
    if not translation: raise CardParseError("Missing translation after first '.'")
    transcription = _clean_field(parts[2], MAX_TRANSCRIPTION_LEN) if len(parts) >= 3 else None
    example = _clean_field(parts[3], MAX_EXAMPLE_LEN) if len(parts) >= 4 else None
    return ParsedCard(term=term, translation=translation, transcription=transcription, example=example)


def parse_card_lines(text: str) -> List[ParsedCard]:
    # Parse one or more non-empty lines into ParsedCard objects, failing fast on invalid lines.
    if not text or not text.strip(): raise CardParseError("Empty input")
    non_empty = [line for line in text.splitlines() if line.strip()]
    if not non_empty: raise CardParseError("No card lines found")
    cards: List[ParsedCard] = []
    for idx, line in enumerate(non_empty, start=1):
        try:
            cards.append(parse_card_line(line))
        except CardParseError as e:
            prefix = f"Line {idx}: " if len(non_empty) > 1 else ""
            raise CardParseError(f"{prefix}{e}") from e
    return cards
