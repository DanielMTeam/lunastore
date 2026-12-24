"""Shared catalog pagination and IE6-compatible partial loading helpers."""

from __future__ import annotations

from django.http import JsonResponse
from django.template.loader import render_to_string

CATALOG_DEFAULT_PER_PAGE = 10
CATALOG_PER_PAGE_CHOICES = (10, 50, 100)
CATALOG_MAX_ALL_ITEMS = 500


def parse_catalog_per_page(
    raw_value: str | None,
    *,
    total_count: int | None = None,
    allow_all: bool = True,
) -> tuple[str, int]:
    """Return ``(selected_key, page_size)`` for catalog list views."""
    value = str(raw_value or "").strip().lower()
    if allow_all and value == "all":
        if total_count is None:
            return "all", CATALOG_MAX_ALL_ITEMS
        return "all", min(max(int(total_count), 1), CATALOG_MAX_ALL_ITEMS)
    if value in {str(choice) for choice in CATALOG_PER_PAGE_CHOICES}:
        parsed = int(value)
        return str(parsed), parsed
    return str(CATALOG_DEFAULT_PER_PAGE), CATALOG_DEFAULT_PER_PAGE


def serialize_catalog_partial(request, *, template_name: str, context: dict, page_obj) -> JsonResponse:
    """Render a catalog page fragment for XHR auto-loading / 'Load more'."""
    html = render_to_string(template_name, context, request=request)
    has_next = page_obj.has_next()
    return JsonResponse({
        "html": html,
        "has_next": has_next,
        "next_page": page_obj.next_page_number() if has_next else None,
        "page": page_obj.number,
        "num_pages": page_obj.paginator.num_pages,
        "count": page_obj.paginator.count,
    })
