"""Template filters for rendering rich text in plain-text messages."""

import html
from html.entities import html5
from html.parser import HTMLParser

from django import template

register = template.Library()


class _PlainTextParser(HTMLParser):
    """Collect text, decoding only complete HTML character references."""

    def __init__(self, source):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.line_offsets = [
            0,
            *(index + 1 for index, character in enumerate(source) if character == "\n"),
        ]
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def _append_reference(self, reference):
        line, column = self.getpos()
        offset = self.line_offsets[line - 1] + column
        candidate = self.source[offset : offset + len(reference) + 1]
        if candidate == f"{reference};":
            if reference.startswith("&#"):
                self.parts.append(html.unescape(candidate))
            else:
                self.parts.append(html5.get(reference[1:] + ";", candidate))
        else:
            self.parts.append(reference)

    def handle_entityref(self, name):
        self._append_reference(f"&{name}")

    def handle_charref(self, name):
        self._append_reference(f"&#{name}")


@register.filter
def plain_text(value):
    """Convert stored rich-text HTML to readable text without HTML entities."""
    source = value or ""
    parser = _PlainTextParser(source)
    parser.feed(source)
    parser.close()
    return "".join(parser.parts).replace("\xa0", " ")
