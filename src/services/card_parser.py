# Dot-delimited flashcard parser supporting single-card, multi-meaning, context notes, and batch entry.

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple
from core.security_utils import InputValidator

_SPLIT_RE = re.compile(r"(?<!\\)\.")
MAX_TERM_LEN = 300
MAX_TRANSLATION_LEN = 500
MAX_CONTEXT_LEN = 200
MAX_TRANSCRIPTION_LEN = 200
MAX_EXAMPLE_LEN = 1000


class CardParseError(ValueError):
    # Raised when one or more card lines fail dot-delimited format validation.
    pass


@dataclass(frozen=True)
class ParsedCard:
    term: str
    translations: Tuple[str, ...]
    context: Optional[str] = None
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


def _sanitize_strict(raw: str, max_length: int, label: str) -> Optional[str]:
    # Unescape, sanitize without silent truncation, and fail fast if length exceeds max_length.
    unescaped = raw.replace(r"\.", ".")
    cleaned = InputValidator.sanitize_text(unescaped, max_length=max(len(unescaped), max_length) + 1)
    if not cleaned: return None
    if len(cleaned) > max_length: raise CardParseError(f"{label} exceeds {max_length} characters")
    return cleaned


def _split_top_level_commas(text: str) -> List[str]:
    # Split text on commas outside balanced (...) parentheses.
    parts: List[str] = []
    start = 0
    depth = 0
    for idx, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:idx])
            start = idx + 1
    parts.append(text[start:])
    return parts


def parse_translations(raw: str) -> Tuple[str, ...]:
    # Parse comma-separated meanings outside (...), rejecting empty segments or over-length values.
    cleaned_raw = _sanitize_strict(raw, MAX_TRANSLATION_LEN, "Translation")
    if not cleaned_raw: raise CardParseError("Missing translation")
    segments = _split_top_level_commas(cleaned_raw)
    if len(segments) > 1 and not segments[-1].strip(): segments.pop()
    items: List[str] = []
    for seg in segments:
        item = _sanitize_strict(seg, MAX_TRANSLATION_LEN, "Translation")
        if not item: raise CardParseError("Empty translation meaning")
        items.append(item)
    return tuple(items)


def parse_translations_and_context(raw: str) -> Tuple[Tuple[str, ...], Optional[str]]:
    # Extract an optional single trailing '(context)' note, then parse remaining comma-separated meanings.
    unescaped = raw.replace(r"\.", ".")
    cleaned = InputValidator.sanitize_text(unescaped, max_length=max(len(unescaped), MAX_TRANSLATION_LEN + MAX_CONTEXT_LEN) + 1)
    if not cleaned: raise CardParseError("Missing translation")
    candidate = cleaned[:-1].strip() if cleaned.endswith(",") else cleaned
    if candidate.endswith(")"):
        depth = 0
        open_idx: Optional[int] = None
        for idx in range(len(candidate) - 1, -1, -1):
            if candidate[idx] == ")":
                depth += 1
            elif candidate[idx] == "(":
                depth -= 1
                if depth == 0:
                    open_idx = idx
                    break
        if open_idx is not None:
            raw_prefix = candidate[:open_idx].strip()
            prefix = raw_prefix[:-1].strip() if raw_prefix.endswith(",") else raw_prefix
            if prefix:
                ctx_raw = candidate[open_idx + 1 : -1]
                context = _sanitize_strict(ctx_raw, MAX_CONTEXT_LEN, "Context")
                return parse_translations(prefix), context
    return parse_translations(cleaned), None


def parse_card_line(line: str) -> ParsedCard:
    # Parse a single 'term. meaning 1, meaning 2 (context)[. transcription[. example]]' line.
    if not line or not line.strip(): raise CardParseError("Empty card line")
    parts = _SPLIT_RE.split(line.strip(), maxsplit=3)
    if len(parts) < 2: raise CardParseError("Expected at least 'term. translation'")
    term = _clean_field(parts[0], MAX_TERM_LEN)
    if not term: raise CardParseError("Missing term before first '.'")
    if not parts[1].strip(): raise CardParseError("Missing translation after first '.'")
    translations, context = parse_translations_and_context(parts[1])
    transcription = _clean_field(parts[2], MAX_TRANSCRIPTION_LEN) if len(parts) >= 3 else None
    example = _clean_field(parts[3], MAX_EXAMPLE_LEN) if len(parts) >= 4 else None
    return ParsedCard(term=term, translations=translations, context=context, transcription=transcription, example=example)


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
