"""Backend-neutral data models and markdown parsing helpers."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
# Inline #tags: not inside a word, not a bare '#' heading, allows nesting (#a/b).
INLINE_TAG_RE = re.compile(r"(?<![\w&#])#([A-Za-z0-9_][\w/-]*)")
FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
WIKILINK_RE = re.compile(r"\[\[([^\]|#^]+)(?:[#^][^\]|]*)?(?:\|[^\]]*)?\]\]")


class Backend(str, Enum):
    """Which implementation actually serviced a call."""

    REST = "rest"
    FILESYSTEM = "filesystem"


class ResponseFormat(str, Enum):
    MARKDOWN = "markdown"
    JSON = "json"


class PatchOperation(str, Enum):
    APPEND = "append"
    PREPEND = "prepend"
    REPLACE = "replace"


class PatchTargetType(str, Enum):
    HEADING = "heading"
    BLOCK = "block"
    FRONTMATTER = "frontmatter"


class NoteSummary(BaseModel):
    """Lightweight listing entry."""

    model_config = ConfigDict(frozen=True)

    path: str = Field(description="Vault-relative path, e.g. 'Projects/NicheFinder.md'")
    is_folder: bool = False
    size_bytes: int | None = None
    modified_at: str | None = Field(default=None, description="ISO 8601 UTC timestamp")


class Note(BaseModel):
    """A note's full content plus whatever metadata the backend could supply."""

    path: str
    content: str
    frontmatter: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    links: list[str] = Field(default_factory=list, description="Outgoing wikilink targets")
    backlinks: list[str] = Field(
        default_factory=list, description="Notes linking here. REST backend only."
    )
    size_bytes: int | None = None
    modified_at: str | None = None
    source: Backend = Backend.FILESYSTEM


class SearchHit(BaseModel):
    path: str
    score: float | None = None
    context: list[str] = Field(default_factory=list, description="Snippets around each match")


def split_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Split YAML frontmatter from body.

    Returns ``({}, content)`` when there is no frontmatter or the YAML is
    malformed — a broken header should never make a note unreadable.
    """
    match = FRONTMATTER_RE.match(content)
    if not match:
        return {}, content
    try:
        parsed = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}, content
    if not isinstance(parsed, dict):
        return {}, content
    return parsed, content[match.end() :]


def extract_tags(content: str) -> list[str]:
    """Collect frontmatter and inline tags, deduplicated, without leading '#'."""
    frontmatter, body = split_frontmatter(content)
    tags: list[str] = []

    raw = frontmatter.get("tags") or frontmatter.get("tag")
    if isinstance(raw, str):
        tags.extend(part.strip().lstrip("#") for part in re.split(r"[,\s]+", raw) if part.strip())
    elif isinstance(raw, list):
        tags.extend(str(item).strip().lstrip("#") for item in raw if str(item).strip())

    tags.extend(INLINE_TAG_RE.findall(FENCE_RE.sub("", body)))

    seen: dict[str, None] = {}
    for tag in tags:
        if tag:
            seen.setdefault(tag, None)
    return list(seen)


def extract_links(content: str) -> list[str]:
    """Outgoing ``[[wikilink]]`` targets, deduplicated, headings/aliases stripped."""
    seen: dict[str, None] = {}
    for target in WIKILINK_RE.findall(FENCE_RE.sub("", content)):
        cleaned = target.strip()
        if cleaned:
            seen.setdefault(cleaned, None)
    return list(seen)
