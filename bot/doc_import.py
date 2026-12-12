"""Bring hand edits made in the review Google Doc back into the article.

The reviewer comments in the Doc, but also simply corrects the text there. Those
corrections used to be lost: publishing sent the bot's own copy to Shopify, and
"Apply my comments" overwrote the Doc with it.

The Doc is laid out by `_article_html`: title, a small header, a rule, the
article, a rule, the check list. Only the part between the rules is article. It
is compared with the bot's copy block by block, and only blocks a person changed
are taken from the Doc, so untouched paragraphs keep their exact markup.
"""
import html as _html
import re
from difflib import SequenceMatcher
from html.parser import HTMLParser

HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
# Losing more than this share of the words is a broken read, not an edit.
MIN_KEPT_SHARE = 0.4


class DocUnreadable(Exception):
    """The Doc could not be understood well enough to trust it."""


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _real_url(href: str) -> str:
    """Google wraps every link: …google.com/url?q=<real>&sa=…"""
    from urllib.parse import parse_qs, urlsplit
    parts = urlsplit(href)
    if parts.netloc.endswith("google.com") and parts.path == "/url":
        return (parse_qs(parts.query).get("q") or [href])[0]
    return href


class _Blocks(HTMLParser):
    """Flatten article HTML into blocks: {kind, html, text}.

    kind is a heading, "p", "ul" or "ol" (one block per list item), or "hr".
    Reads both the bot's tags (<strong>) and Google's inline styles.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self._lists = []
        self._open = None           # the block being filled
        self._spans = []            # closing tags owed by each open <span>
        self._skip = 0              # inside a comment marker or <style>
        self._links = []

    # --- block bookkeeping ---
    def _start(self, kind):
        self._finish()
        self._open = {"kind": kind, "html": "", "text": ""}

    def _finish(self):
        b, self._open = self._open, None
        if b is None:
            return
        b["text"] = _norm(b["text"])
        # Neighbouring spans of the same style read as one run of text.
        inner = re.sub(r"</(strong|em)>(\s*)<\1>", r"\2", b["html"])
        b["html"] = re.sub(r"[ \t\r\n\xa0]+", " ", inner).strip()
        if b["text"]:
            self.blocks.append(b)

    def _raw(self, markup):
        if self._open is not None:
            self._open["html"] += markup

    # --- parser events ---
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("sup", "style", "script"):
            self._skip += 1
        if self._skip:
            return
        if tag == "hr":
            self._finish()
            self.blocks.append({"kind": "hr", "html": "", "text": ""})
        elif tag in HEADINGS:
            self._start(tag)
        elif tag in ("ul", "ol"):
            self._finish()
            self._lists.append(tag)
        elif tag == "li":
            self._start(self._lists[-1] if self._lists else "ul")
        elif tag == "p":
            if not (self._open and self._open["kind"] in ("ul", "ol")):
                self._start("p")        # a <p> inside <li> is still that item
        elif tag == "br":
            self._raw("<br>")
            if self._open is not None:
                self._open["text"] += " "
        elif tag in ("strong", "b", "em", "i"):
            self._raw("<strong>" if tag in ("strong", "b") else "<em>")
        elif tag == "a":
            href = attrs.get("href") or ""
            keep = bool(href) and not href.startswith("#")
            self._links.append(keep)
            if keep:
                self._raw(f'<a href="{_html.escape(_real_url(href), quote=True)}">')
        elif tag == "span":
            style = (attrs.get("style") or "").replace(" ", "").lower()
            heading = self._open is not None and self._open["kind"] in HEADINGS
            close = ""
            if not heading and re.search(r"font-weight:([6-9]00|bold)", style):
                self._raw("<strong>")
                close = "</strong>" + close
            if not heading and "font-style:italic" in style:
                self._raw("<em>")
                close = "</em>" + close
            self._spans.append(close)

    def handle_endtag(self, tag):
        if tag in ("sup", "style", "script"):
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if tag in HEADINGS or tag == "li":
            self._finish()
        elif tag == "p":
            if not (self._open and self._open["kind"] in ("ul", "ol")):
                self._finish()
        elif tag in ("ul", "ol"):
            self._finish()
            if self._lists:
                self._lists.pop()
        elif tag in ("strong", "b", "em", "i"):
            self._raw("</strong>" if tag in ("strong", "b") else "</em>")
        elif tag == "a":
            if self._links and self._links.pop():
                self._raw("</a>")
        elif tag == "span" and self._spans:
            self._raw(self._spans.pop())

    def handle_data(self, data):
        if self._skip:
            return
        if self._open is None:
            if not data.strip():
                return
            self._start("p")            # loose text between blocks
        self._open["html"] += _html.escape(data, quote=False)
        self._open["text"] += data


def to_blocks(html: str) -> list:
    parser = _Blocks()
    parser.feed(html or "")
    parser.close()
    parser._finish()
    return parser.blocks


def to_html(blocks: list) -> str:
    out, current = [], None
    for b in blocks:
        kind = b["kind"]
        is_list = kind in ("ul", "ol")
        if current and kind != current:
            out.append(f"</{current}>")
            current = None
        if is_list:
            if current is None:
                out.append(f"<{kind}>")
                current = kind
            out.append(f"<li>{b['html']}</li>")
        elif kind != "hr":
            out.append(f"<{kind}>{b['html']}</{kind}>")
    if current:
        out.append(f"</{current}>")
    return "\n".join(out)


def read_doc(export_html: str) -> dict:
    """{"title", "meta", "blocks"} of an exported review Doc."""
    body = export_html[export_html.find("<body"):] if "<body" in export_html \
        else export_html
    blocks = to_blocks(body)
    rules = [i for i, b in enumerate(blocks) if b["kind"] == "hr"]
    if not rules:
        raise DocUnreadable("the lines around the article are gone")
    head = blocks[:rules[0]]
    # Without a second rule the check list is missing or merged into the text.
    if len(rules) < 2:
        raise DocUnreadable("the line below the article is gone")
    title = next((b["text"] for b in head if b["kind"] == "h1"), "")
    header = "\n".join(re.sub(r"<[^>]+>", "", b["html"].replace("<br>", "\n"))
                       for b in head if b["kind"] != "h1")
    m = re.search(r"Meta-Description:\s*([^\n]*)", _html.unescape(header))
    article = [b for b in blocks[rules[0] + 1:rules[-1]] if b["kind"] != "hr"]
    return {"title": title, "meta": _norm(m.group(1)) if m else "",
            "blocks": article}


# Markup this module can rebuild. Anything else (a table, say) is compared as
# plain text and never rewritten from the Doc.
_KNOWN_TAGS = set(HEADINGS) | {"p", "ul", "ol", "li", "strong", "b", "em", "i",
                               "a", "br", "span", "hr"}


def _key(block: dict) -> tuple:
    return block["kind"], block["text"]


def _words(blocks: list) -> list:
    return " ".join(b["text"] for b in blocks).split()


def merge_body(body_html: str, doc_blocks: list, written_html: str = None):
    """Carry hand edits from the Doc into the article.

    `written_html` is the text the bot last wrote into the Doc; only a
    difference from *that* is a hand edit. Without it, a Doc the bot failed to
    update would look like the reviewer undoing the latest changes.

    Returns (new_html, number_of_changed_passages), or None when nobody edited
    the Doc. Raises DocUnreadable when the edits cannot be carried over safely.
    """
    written = written_html or body_html
    base = [b for b in to_blocks(written) if b["kind"] != "hr"]
    a, b = [_key(x) for x in base], [_key(x) for x in doc_blocks]
    if a == b:
        return None
    tags = {t.lower() for t in re.findall(r"<([a-zA-Z][a-zA-Z0-9]*)", written)}
    if tags - _KNOWN_TAGS:
        if "".join(_words(base)) == "".join(_words(doc_blocks)):
            return None
        raise DocUnreadable("the article contains a table or other special "
                            "formatting, and the Doc's text was changed")
    if base and len(_words(doc_blocks)) < MIN_KEPT_SHARE * len(_words(base)):
        raise DocUnreadable("most of the article is missing from the Doc")
    if [_key(x) for x in to_blocks(body_html) if x["kind"] != "hr"] != a:
        raise DocUnreadable("the Doc was corrected by hand, but it still shows "
                            "an older version of the article")
    merged, changed = [], 0
    for op, a1, a2, b1, b2 in SequenceMatcher(None, a, b,
                                              autojunk=False).get_opcodes():
        if op == "equal":
            merged += base[a1:a2]
        else:
            merged += doc_blocks[b1:b2]
            changed += max(a2 - a1, b2 - b1)
    return to_html(merged), changed


def highlighted_passages(export_html: str) -> list:
    """Text a reviewer marked with a background colour; white is the page.

    Google has exported colours both as CSS classes and as inline styles.
    """
    colour = r"background-color:\s*#(?!ffffff\b)[0-9a-fA-F]{6}"
    classes = set(re.findall(rf"\.(c\d+)\s*\{{[^}}]*{colour}", export_html))
    found = []
    for attrs, inner in re.findall(r"<span([^>]*)>(.*?)</span>", export_html, re.S):
        cls = re.search(r'class="([^"]*)"', attrs)
        named = cls and classes & set(cls.group(1).split())
        if not (named or re.search(colour, attrs)):
            continue
        text = _norm(_html.unescape(re.sub(r"<[^>]+>", "", inner)))
        if len(text) > 3:
            found.append(text)
    return found
