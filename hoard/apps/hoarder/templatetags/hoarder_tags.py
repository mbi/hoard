from django import template
from django.utils.safestring import mark_safe
from markdown_it import MarkdownIt

register = template.Library()

# Raw HTML is escaped by markdown-it: payloads are untrusted client input.
# ``breaks`` keeps single newlines as <br>, matching chat transcripts.
_markdown = MarkdownIt(
    "commonmark",
    {"html": False, "breaks": True, "linkify": False, "typographer": False},
)
_markdown.enable(["table", "strikethrough"])


@register.filter(name="markdown")
def render_markdown(text):
    if not text:
        return ""
    return mark_safe(_markdown.render(str(text)).strip())
