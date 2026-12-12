# SQLAlchemy models for ForeignCards Neon PostgreSQL database.

import enum
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Type
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum as SQLEnum,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Language(str, enum.Enum):
    ENGLISH = "en"
    FINNISH = "fi"
    CZECH = "cs"


class PromptSide(str, enum.Enum):
    TERM = "term"
    TRANSLATION = "translation"


class ReviewRating(str, enum.Enum):
    REMEMBER = "remember"
    FORGOT = "forgot"
    SKIP = "skip"


def _enum_values(enum_cls: Type[enum.Enum]) -> List[str]:
    # Extract string enum values so SQLAlchemy persists canonical codes ('en', 'term', 'remember').
    return [member.value for member in enum_cls]


@dataclass
class User(Base):
    __tablename__ = "users"

    # Telegram 64-bit user ID (exceeds 32-bit INT4 limit).
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    # Telegram profile full name used in logs and admin approval prompts.
    name: Mapped[str] = mapped_column(String, nullable=False)
    # True once approved by admin (auto-True for TELEGRAM_ADMIN_ID).
    is_authorized: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # True while waiting for admin Approve/Reject callback.
    approval_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Currently selected deck language ('en', 'fi', 'cs').
    active_language: Mapped[Language] = mapped_column(SQLEnum(Language, native_enum=False, length=5, values_callable=_enum_values), default=Language.ENGLISH, nullable=False)
    # Card face displayed first as the question ('term' or 'translation').
    prompt_side: Mapped[PromptSide] = mapped_column(SQLEnum(PromptSide, native_enum=False, length=16, values_callable=_enum_values), default=PromptSide.TERM, nullable=False)
    # True = 1-tap <tg-spoiler> reveal; False = classic 2-tap [Show Answer] button.
    use_spoiler: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # UTC timestamp when the user record was created.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    cards: Mapped[List["Card"]] = relationship("Card", back_populates="user", cascade="all, delete-orphan")


@dataclass
class Card(Base):
    __tablename__ = "cards"

    # Sequential integer ID preserving chronological/batch insertion order for ID-locality.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Owner's 64-bit Telegram user ID.
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False)
    # ISO 639-1 language code of this card ('en', 'fi', 'cs').
    language: Mapped[Language] = mapped_column(SQLEnum(Language, native_enum=False, length=5, values_callable=_enum_values), nullable=False)
    # Foreign word, phrase, or idiom being learned (legacy: Word).
    term: Mapped[str] = mapped_column(Text, nullable=False)
    # Ordered non-empty list of meanings/translations in the user's native language (legacy: Transl).
    translations: Mapped[List[str]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=False)
    # Optional parenthetical disambiguation/grammar context note (NULL when absent).
    context: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Optional phonetic transcription or pronunciation hint (legacy: Transc; NULL when absent).
    transcription: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Optional example sentence showing usage in context (NULL when absent).
    example: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Consecutive 'remember' count; resets to 0 on 'forgot'.
    streak: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Current scheduled spacing interval in days (0.0 for new or forgotten cards).
    interval_days: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    # Personal difficulty multiplier for interval growth (clamped to 1.3..3.0).
    ease_factor: Mapped[float] = mapped_column(Float, default=2.5, nullable=False)
    # Next UTC timestamp when this card becomes due for review.
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # UTC timestamp of most recent graded review (used for elapsed_days & double-tap guard).
    last_reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Hides retired cards from training while preserving their review history.
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # UTC timestamp when the card was originally created.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user: Mapped["User"] = relationship("User", back_populates="cards")
    reviews: Mapped[List["CardReview"]] = relationship("CardReview", back_populates="card", cascade="all, delete-orphan")

    __table_args__ = (
        CheckConstraint(
            "jsonb_typeof(translations) = 'array' AND jsonb_array_length(translations) >= 1",
            name="ck_cards_translations_non_empty",
        ).ddl_if(dialect="postgresql"),
        Index("ix_cards_study_queue", "user_id", "language", "is_archived", "due_at", "id"),
        Index("ix_cards_lookup_term", "user_id", "language", "term"),
    )


@dataclass
class CardReview(Base):
    __tablename__ = "card_reviews"

    # Sequential review event ID.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Reference to the reviewed flashcard.
    card_id: Mapped[int] = mapped_column(Integer, ForeignKey("cards.id", ondelete="CASCADE"), nullable=False)
    # Recall outcome ('remember', 'forgot', or 'skip' for ungraded legacy views).
    rating: Mapped[ReviewRating] = mapped_column(SQLEnum(ReviewRating, native_enum=False, length=12, values_callable=_enum_values), nullable=False)
    # Card face shown as the prompt ('term' or 'translation'; NULL if unknown in legacy data).
    prompt_side: Mapped[Optional[PromptSide]] = mapped_column(SQLEnum(PromptSide, native_enum=False, length=16, values_callable=_enum_values), nullable=True)
    # Active review duration in milliseconds (<= 30,000 ms; NULL when > 30s idle/AFK).
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Actual days elapsed since the card's previous graded review (NULL on first-ever review).
    elapsed_days: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # Consecutive streak entering this review (enables exact Undo & retention-by-streak analysis).
    prev_streak: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Scheduled interval (days) before this review.
    prev_interval_days: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    # Updated scheduled interval (days) assigned after this review.
    new_interval_days: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    # Ease factor before this review.
    prev_ease: Mapped[float] = mapped_column(Float, default=2.5, nullable=False)
    # Updated ease factor after this review.
    new_ease: Mapped[float] = mapped_column(Float, default=2.5, nullable=False)
    # Exact UTC timestamp when the review occurred (legacy: Views.Time).
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    card: Mapped["Card"] = relationship("Card", back_populates="reviews")

    __table_args__ = (
        Index("ix_card_reviews_card_history", "card_id", "reviewed_at", "id"),
        Index("ix_card_reviews_reviewed_at", "reviewed_at"),
    )


TABLE_MODELS: List[Type[Base]] = [
    User,
    Card,
    CardReview,
]

TABLE_PK_MAP: Dict[str, str] = {
    "users": "user_id",
    "cards": "id",
    "card_reviews": "id",
}
