"""Booru-style search query parser and SQLModel query builder."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field

from sqlalchemy import exists, func, or_
from sqlmodel import select

from app.models import MediaItem, MediaTag, Subject, Tag, normalize_tag, slugify

MEDIA_TYPE_ALIASES = {
    "image": "image",
    "images": "image",
    "img": "image",
    "photo": "image",
    "video": "video",
    "videos": "video",
    "vid": "video",
    "clip": "video",
}


@dataclass
class ParsedQuery:
    """Structured representation of a booru-style search query."""

    include_tags: list[str] = field(default_factory=list)
    exclude_tags: list[str] = field(default_factory=list)
    media_types: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    subjects: list[str] = field(default_factory=list)
    terms: list[str] = field(default_factory=list)


def _tokenize(raw_query: str) -> list[str]:
    """Split query into tokens while preserving quoted phrases and tolerating unclosed quotes."""
    text = raw_query.strip()
    if not text:
        return []
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _append_unique(target: list[str], value: str) -> None:
    if value and value not in target:
        target.append(value)


def parse_booru_query(raw_query: str) -> ParsedQuery:
    """Parse a booru-style search string into structured filter criteria.

    Supported syntax:
      - `subject_name` or `"Multi Word Subject"` (matches subject name/slug, tag, or title)
      - `subject:<name>` (explicit subject filter)
      - `+<tag>` (require tag)
      - `-<tag>` (exclude tag)
      - `type:image` / `type:video`
      - `source:<adapter_name>`
    """
    parsed = ParsedQuery()
    for token in _tokenize(raw_query):
        if not token:
            continue

        lower = token.lower()

        if lower.startswith("type:"):
            val = lower.split(":", 1)[1].strip()
            canonical = MEDIA_TYPE_ALIASES.get(val)
            if canonical:
                _append_unique(parsed.media_types, canonical)
            continue

        if lower.startswith("source:"):
            val = lower.split(":", 1)[1].strip()
            if val:
                _append_unique(parsed.sources, val)
            continue

        if lower.startswith("subject:"):
            val = token.split(":", 1)[1].strip().lower()
            if val:
                _append_unique(parsed.subjects, val)
            continue

        if token.startswith("+") and len(token) > 1:
            tag = normalize_tag(token[1:])
            if tag:
                _append_unique(parsed.include_tags, tag)
            continue

        if token.startswith("-") and len(token) > 1:
            tag = normalize_tag(token[1:])
            if tag:
                _append_unique(parsed.exclude_tags, tag)
            continue

        _append_unique(parsed.terms, token.strip().lower())

    return parsed


def apply_booru_query(stmt, parsed: ParsedQuery):
    """Apply ParsedQuery filters to a SQLModel select(MediaItem) statement."""
    if parsed.media_types:
        stmt = stmt.where(MediaItem.media_type.in_(parsed.media_types))

    if parsed.sources:
        stmt = stmt.where(func.lower(MediaItem.source_name).in_(parsed.sources))

    for subj in parsed.subjects:
        subj_slug = slugify(subj)
        subj_exists = exists(
            select(1)
            .select_from(Subject)
            .where(
                Subject.id == MediaItem.subject_id,
                or_(
                    func.lower(Subject.name).contains(subj),
                    func.lower(Subject.slug).contains(subj_slug),
                ),
            )
        )
        stmt = stmt.where(subj_exists)

    for tag in parsed.include_tags:
        tag_exists = exists(
            select(1)
            .select_from(MediaTag)
            .join(Tag, Tag.id == MediaTag.tag_id)
            .where(
                MediaTag.media_item_id == MediaItem.id,
                Tag.name == tag,
            )
        )
        stmt = stmt.where(tag_exists)

    for tag in parsed.exclude_tags:
        tag_exists = exists(
            select(1)
            .select_from(MediaTag)
            .join(Tag, Tag.id == MediaTag.tag_id)
            .where(
                MediaTag.media_item_id == MediaItem.id,
                Tag.name == tag,
            )
        )
        stmt = stmt.where(~tag_exists)

    for term in parsed.terms:
        norm_term = normalize_tag(term)
        term_slug = slugify(term)
        subject_match = exists(
            select(1)
            .select_from(Subject)
            .where(
                Subject.id == MediaItem.subject_id,
                or_(
                    func.lower(Subject.name).contains(term),
                    func.lower(Subject.slug).contains(term_slug),
                ),
            )
        )
        tag_match = exists(
            select(1)
            .select_from(MediaTag)
            .join(Tag, Tag.id == MediaTag.tag_id)
            .where(
                MediaTag.media_item_id == MediaItem.id,
                or_(Tag.name == norm_term, Tag.name.contains(norm_term)),
            )
        )
        title_match = func.lower(func.coalesce(MediaItem.title, "")).contains(term)
        stmt = stmt.where(or_(subject_match, tag_match, title_match))

    return stmt
