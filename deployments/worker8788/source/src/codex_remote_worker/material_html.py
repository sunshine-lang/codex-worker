"""Readable Excel HTML and exact source offsets for lossless translation backfill."""
import re
from bisect import bisect_right
from html import escape
from html.parser import HTMLParser

from lxml import etree, html

HTML_TAG = re.compile(r"<(?:p|br|a|span|strong|b|em|i|u|div|ol|ul|li|table|tr|td|th|h[1-6]|img|sub|sup)(?=[\s/>])",
                      re.IGNORECASE)


def visible_html(value):
    """Project HTML to reading text. The original cell string is stored separately."""
    if not HTML_TAG.search(value):
        return None
    try:
        fragment = html.fragment_fromstring(value, create_parent="div")
    except (etree.ParserError, ValueError):
        return None
    for hidden in fragment.xpath(".//script | .//style | .//template"):
        hidden.drop_tree()
    for element in fragment.iterdescendants():
        if element.tag in ("ol", "ul"):
            # HTML ordered lists may start at an authored number.
            start = element.get("start", "1")
            number = int(start) if re.fullmatch(r"-?\d{1,9}", start) else 1
            for item in element.findall("li"):
                override = item.get("value", "")
                if re.fullmatch(r"-?\d{1,9}", override):
                    number = int(override)
                prefix = f"{number}. " if element.tag == "ol" else "• "
                item.text = "\n" + prefix + (item.text or "")
                number += 1
        if element.tag in ("td", "th") and element.getprevious() is not None:
            element.text = " | " + (element.text or "")
        if element.tag == "img" and element.get("alt"):
            element.tail = element.get("alt") + (element.tail or "")
        elif element.tag in ("br", "p", "li", "tr", "div", "h1", "h2", "h3", "h4", "h5", "h6"):
            separator = " " if element.xpath("ancestor::td | ancestor::th") else "\n"
            if element.tag != "br":
                element.text = separator + (element.text or "")
            element.tail = separator + (element.tail or "")
    return "\n".join(line.strip() for line in fragment.text_content().splitlines() if line.strip())


PROTECTED_TEXT = re.compile(
    r"""(?:https?://|mailto:|www\.)(?:(?!&(?:gt|lt|quot|apos);)[^\s<>"'])+"""
    r"|\{\{[^{}\n]+\}\}|\$?\{[^{}\n]+\}|%(?:\([^)]+\)|\d+\$)?[sdif]|\[|\]",
    re.IGNORECASE,
)


class _TextNodes(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=False)
        self.lines = [0, *(m.end() for m in re.finditer("\n", source))]
        self.ranges = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template", "head"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if self.hidden and tag in ("script", "style", "template", "head"):
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            line, column = self.getpos()
            start = self.lines[line - 1] + column
            self.ranges.append((start, start + len(data)))


def html_text_spans(source):
    """Unicode-code-point offsets into the submitted string, never into parsed/serialized HTML."""
    parser = _TextNodes(source)
    try:
        parser.feed(source)
        parser.close()
    except (ValueError, AssertionError):
        return []
    return _editable_ranges(source, parser.ranges)


def plain_text_spans(source):
    return _editable_ranges(source, [(0, len(source))])


def _editable_ranges(source, ranges):
    protected = [m.span() for m in PROTECTED_TEXT.finditer(source)]
    ends = [end for _, end in protected]
    edits = []

    def add(start, end):
        part = source[start:end]
        if any(char.isalpha() for char in part):
            edits.append([start + len(part) - len(part.lstrip()), start + len(part.rstrip())])

    for start, end in ranges:
        index = bisect_right(ends, start)
        while index < len(protected) and protected[index][0] < end:
            before, after = protected[index]
            add(start, max(start, before))
            start = max(start, after)
            index += 1
        if start < end:
            add(start, end)
    return edits


def refill_html(source, translations):
    """Rebuild from untouched source slices; new text is escaped as HTML text."""
    pieces, end = [], 0
    for (start, stop), text in zip(html_text_spans(source), translations, strict=True):
        original = source[start:stop]
        pieces.extend((source[end:start], original if text == original else escape(text, quote=False)))
        end = stop
    pieces.append(source[end:])
    return "".join(pieces)
