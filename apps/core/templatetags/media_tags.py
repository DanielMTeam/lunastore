from django import template

from apps.core.media import spire_thumb_url

register = template.Library()


@register.filter(name="spire_thumb")
def spire_thumb(value, preset="icon"):
    return spire_thumb_url(value, preset or "icon")
