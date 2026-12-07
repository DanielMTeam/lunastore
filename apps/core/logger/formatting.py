# telegram html message builder and hashtag normalizer

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Iterable, Sequence

TELEGRAM_MAX_LENGTH = 3950
DEFAULT_QUOTE_LIMIT = 400
_HASHTAG_RE = re.compile(r"[^a-z0-9_]+")


@dataclass(frozen=True)
class Field:
    label: str
    value: str
    monospace: bool = False


@dataclass(frozen=True)
class Link:
    label: str
    url: str


def truncate(text: str, max_len: int = DEFAULT_QUOTE_LIMIT) -> str:
    cleaned = re.sub(r"\n{3,}", "\n\n", str(text or "").strip())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(1, max_len - 1)].rstrip() + "…"


def format_hashtags(tags: Iterable[str] | None) -> str:
    # lowercase ascii tags, deduplicated
    if not tags:
        return ""
    seen: set[str] = set()
    formatted: list[str] = []
    for raw in tags:
        cleaned = str(raw or "").strip().lstrip("#").lower()
        cleaned = _HASHTAG_RE.sub("_", cleaned).strip("_")
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        formatted.append(f"#{cleaned}")
    return " ".join(formatted)


def _render_field(item: Field) -> str:
    label = html.escape(str(item.label), quote=True)
    value = html.escape(str(item.value), quote=True)
    if item.monospace:
        return f"<b>{label}:</b> <code>{value}</code>"
    return f"<b>{label}:</b> {value}"


def _render_links(links: Sequence[Link] | None) -> str:
    if not links:
        return ""
    rendered = []
    for link in links:
        if not link.url:
            continue
        href = html.escape(str(link.url), quote=True)
        label = html.escape(str(link.label), quote=True)
        rendered.append(f'<a href="{href}">{label}</a>')
    if not rendered:
        return ""
    return "🔗 " + " · ".join(rendered)


def build_message(
    *,
    icon: str,
    title: str,
    fields: Sequence[Field] | None = None,
    quote: str | None = None,
    quote_label: str | None = None,
    quote_max_len: int = DEFAULT_QUOTE_LIMIT,
    links: Sequence[Link] | None = None,
    hashtags: Iterable[str] | None = None,
) -> str:
    header = f"{icon} <b>{html.escape(str(title), quote=True)}</b>"

    field_lines = [
        _render_field(item)
        for item in (fields or ())
        if item.value not in (None, "")
    ]

    footer_parts: list[str] = []
    links_line = _render_links(links)
    if links_line:
        footer_parts.append(links_line)
    tags_line = format_hashtags(hashtags)
    if tags_line:
        footer_parts.append(tags_line)
    footer = "\n".join(footer_parts)

    def _assemble(quote_text: str | None) -> str:
        sections: list[str] = [header]
        body_lines = list(field_lines)
        if quote_text:
            escaped_quote = html.escape(quote_text, quote=True)
            if quote_label:
                body_lines.append(
                    f"<b>{html.escape(str(quote_label), quote=True)}:</b>\n"
                    f"<blockquote>{escaped_quote}</blockquote>"
                )
            else:
                body_lines.append(f"<blockquote>{escaped_quote}</blockquote>")
        if body_lines:
            sections.append("\n".join(body_lines))
        if footer:
            sections.append(footer)
        return "\n\n".join(sections)

    prepared_quote = truncate(quote, quote_max_len) if quote and str(quote).strip() else None
    message = _assemble(prepared_quote)

    # keep message under telegram's 4096-char cap without breaking html tags
    if len(message) > TELEGRAM_MAX_LENGTH and prepared_quote:
        overflow = len(message) - TELEGRAM_MAX_LENGTH + 32
        shorter_limit = max(60, len(prepared_quote) - overflow)
        message = _assemble(truncate(quote or "", shorter_limit))

    if len(message) > TELEGRAM_MAX_LENGTH:
        # trim middle fields, keep header and footer intact
        kept_lines: list[str] = []
        budget = TELEGRAM_MAX_LENGTH - len(header) - len(footer) - 16
        used = 0
        for line in field_lines:
            if used + len(line) + 1 <= budget:
                kept_lines.append(line)
                used += len(line) + 1
            else:
                break
        sections = [header]
        if kept_lines:
            sections.append("\n".join(kept_lines))
        if footer:
            sections.append(footer)
        message = "\n\n".join(sections)

    return message
