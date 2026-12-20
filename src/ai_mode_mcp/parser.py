"""Clean-room HTML fragment to Markdown parser for Google AI Mode responses."""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
import re
from typing import Optional
from urllib.parse import urlparse

from .models import Citation

VOID_ELEMENTS: frozenset[str] = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "command",
        "embed",
        "hr",
        "img",
        "input",
        "keygen",
        "link",
        "menuitem",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

IGNORED_ELEMENTS: frozenset[str] = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "head",
        "meta",
        "link",
    }
)

HEADING_TAGS: frozenset[str] = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})

CONTAINER_BLOCK_TAGS: frozenset[str] = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "blockquote",
        "header",
        "footer",
        "main",
        "aside",
        "figure",
        "figcaption",
        "dl",
        "dt",
        "dd",
    }
)

BLOCK_CLASSES: frozenset[str] = frozenset({"n6owBd", "T286Pc"})
HEADING_CLASS = "otQkpb"
LIST_ITEM_CLASS = "Z1qcYe"
BOLD_CLASS = "Yjhzub"
CHIP_CLASSES: frozenset[str] = frozenset({"NMq1me", "PMDqCb"})
FOLLOWUP_CLASSES: frozenset[str] = frozenset({"zckduc", "RkJvxe", "YHsVn"})
CUT_CLASSES: frozenset[str] = frozenset({"N6Axvb", "vIWmYe"})

FOLLOWUP_UI_STOPWORDS: frozenset[str] = frozenset(
    {
        "copy",
        "share",
        "good response",
        "bad response",
        "helpful",
        "not helpful",
        "like",
        "dislike",
        "more",
        "feedback",
        "report",
        "listen",
        "export",
        "regenerate",
        "retry",
        "close",
        "cancel",
        "done",
        "ok",
        "search",
    }
)

EVIDENCE_SITES_RE = re.compile(r"^\s*(?:\d+|N)\s+sites?\s*$", re.IGNORECASE)
SITE_BADGE_RE = re.compile(r"(?:\+\s*)?\d+\s*(?:sites?|个站点)", re.IGNORECASE)
ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
HIGHLIGHT_MARKER_RE = re.compile(
    r"\[(?:Highlight (?:start|end)|突显文字开始|突显文字结束)\]", re.IGNORECASE
)

# Whole lines that are pure AI Mode page chrome, not part of the answer.
UI_NOISE_LINE_RE = re.compile(
    r"^(?:[#>\-*\s]*)"
    r"(?:AI 模式针对.*的回复"
    r"|已分享|分享|复制|已复制|无法复制|答得好|答得不好|详细信息"
    r"|全部显示收起|全部显示|收起|请稍后重试。?|已复制到剪贴板|未能复制到剪贴板"
    r"|关于此回答|关于您的地点|AI 可能会出错，请注意核查 AI 回答"
    r"|跳到主要内容|无障碍功能帮助|跳至上一个提示|\d+ 个文件)"
    r"\s*$"
)
WHITESPACE_RE = re.compile(r"\s+")
LEADING_HASHES_RE = re.compile(r"^#+\s*")
LANGUAGE_CLASS_RE = re.compile(r"^language-([A-Za-z0-9_+-]+)$")
TRAILING_BADGE_SEP_RE = re.compile(r"(?:\s*[·•|]\s*)+$")
LEADING_BADGE_SEP_RE = re.compile(r"^(?:\s*[·•|]\s*)+")
EMPTY_HEADING_RE = re.compile(r"^#{1,6}\s*$")
MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
INNER_MULTI_SPACE_RE = re.compile(r"(?<=\S) {2,}")


@dataclass
class ParsedAnswer:
    """Structured Markdown and metadata extracted from an AI Mode HTML response."""

    content: str
    citations: list[Citation] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    follow_up_questions: list[str] = field(default_factory=list)


class _CutFound(Exception):
    """Internal control-flow signal raised when the first region cut marker is hit."""

    def __init__(self, offset: int) -> None:
        super().__init__(offset)
        self.offset = offset


def _split_classes(raw: Optional[str]) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(tok for tok in raw.split() if tok)


def _attrs_to_dict(attrs: list[tuple[str, Optional[str]]]) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, val in attrs:
        if key:
            result[key.lower()] = "" if val is None else val
    return result


def _is_external_http_url(href: str) -> bool:
    lowered = href.strip().lower()
    return lowered.startswith("http://") or lowered.startswith("https://")


def _is_chip_styled_span(tag: str, attrs: dict[str, str], classes: frozenset[str]) -> bool:
    if tag != "span":
        return False
    if classes & CHIP_CLASSES:
        return True
    for cls in classes:
        lowered = cls.lower()
        if "chip" in lowered or "citation" in lowered:
            return True
    aria_label = attrs.get("aria-label", "")
    if "related links" in aria_label.lower():
        return True
    return False


def _is_citation_anchor(
    tag: str,
    attrs: dict[str, str],
    classes: frozenset[str],
    in_chip_span: bool,
) -> bool:
    if tag != "a":
        return False
    href = attrs.get("href", "").strip()
    if not href or href.lower().startswith("javascript:"):
        return False
    if classes & CHIP_CLASSES:
        return True
    aria_label = attrs.get("aria-label", "")
    if "related links" in aria_label.lower():
        return True
    if in_chip_span and _is_external_http_url(href):
        return True
    return False


def _compute_line_starts(text: str) -> list[int]:
    starts = [0]
    pos = 0
    while True:
        idx = text.find("\n", pos)
        if idx == -1:
            break
        starts.append(idx + 1)
        pos = idx + 1
    return starts


class _RegionScanner(HTMLParser):
    """Lightweight HTML scanner that locates the first trailing non-answer marker."""

    def __init__(self, line_starts: list[int]) -> None:
        super().__init__(convert_charrefs=True)
        self._line_starts = line_starts
        self._chip_anchor_depth = 0
        self._chip_span_depth = 0
        self._open_stack: list[tuple[str, bool, bool]] = []

    def _current_offset(self) -> int:
        lineno, col = self.getpos()
        if 1 <= lineno <= len(self._line_starts):
            return self._line_starts[lineno - 1] + col
        return 0

    def _check_cut(self, attrs: dict[str, str], classes: frozenset[str]) -> None:
        if self._chip_anchor_depth > 0:
            return
        if classes & CUT_CLASSES:
            raise _CutFound(self._current_offset())
        if attrs.get("data-type", "").strip().lower() == "hovc":
            raise _CutFound(self._current_offset())
        aria_label = attrs.get("aria-label", "")
        if aria_label and EVIDENCE_SITES_RE.match(aria_label):
            raise _CutFound(self._current_offset())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag_l = tag.lower()
        attr_map = _attrs_to_dict(attrs)
        classes = _split_classes(attr_map.get("class"))
        self._check_cut(attr_map, classes)

        if tag_l in VOID_ELEMENTS:
            return

        is_chip_span = _is_chip_styled_span(tag_l, attr_map, classes)
        is_chip_a = _is_citation_anchor(
            tag_l, attr_map, classes, self._chip_span_depth > 0
        )
        if is_chip_span:
            self._chip_span_depth += 1
        if is_chip_a:
            self._chip_anchor_depth += 1
        self._open_stack.append((tag_l, is_chip_span, is_chip_a))

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, Optional[str]]]
    ) -> None:
        attr_map = _attrs_to_dict(attrs)
        classes = _split_classes(attr_map.get("class"))
        self._check_cut(attr_map, classes)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in VOID_ELEMENTS:
            return
        for idx in range(len(self._open_stack) - 1, -1, -1):
            if self._open_stack[idx][0] == tag_l:
                for _, was_span, was_a in self._open_stack[idx:]:
                    if was_span:
                        self._chip_span_depth = max(0, self._chip_span_depth - 1)
                    if was_a:
                        self._chip_anchor_depth = max(0, self._chip_anchor_depth - 1)
                del self._open_stack[idx:]
                break


def extract_answer_region(html: str) -> str:
    """Return the answer portion of an HTML fragment, dropping trailing chrome/panels."""
    if not isinstance(html, str) or not html:
        return ""
    line_starts = _compute_line_starts(html)
    scanner = _RegionScanner(line_starts)
    try:
        scanner.feed(html)
        scanner.close()
    except _CutFound as cut:
        return html[: max(0, cut.offset)]
    except Exception:
        return html
    return html


@dataclass
class _TextNode:
    text: str


@dataclass
class _ElementNode:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    classes: frozenset[str] = field(default_factory=frozenset)
    children: list[_Node] = field(default_factory=list)


_Node = _TextNode | _ElementNode


class _TreeBuilder(HTMLParser):
    """Fault-tolerant stdlib HTML parser that constructs a lightweight DOM tree."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _ElementNode(tag="#root")
        self._stack: list[_ElementNode] = [self.root]

    def _auto_close_for(self, tag: str) -> None:
        if tag == "li":
            for idx in range(len(self._stack) - 1, 0, -1):
                cur = self._stack[idx].tag
                if cur == "li":
                    del self._stack[idx:]
                    return
                if cur in ("ul", "ol", "table"):
                    return
        elif tag in ("td", "th"):
            for idx in range(len(self._stack) - 1, 0, -1):
                cur = self._stack[idx].tag
                if cur in ("td", "th"):
                    del self._stack[idx:]
                    return
                if cur in ("tr", "table"):
                    return
        elif tag == "tr":
            for idx in range(len(self._stack) - 1, 0, -1):
                cur = self._stack[idx].tag
                if cur == "tr":
                    del self._stack[idx:]
                    return
                if cur == "table":
                    return
        elif tag == "p":
            if len(self._stack) > 1 and self._stack[-1].tag == "p":
                self._stack.pop()
        elif tag == "a":
            for idx in range(len(self._stack) - 1, 0, -1):
                if self._stack[idx].tag == "a":
                    del self._stack[idx:]
                    return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag_l = tag.lower()
        self._auto_close_for(tag_l)
        attr_map = _attrs_to_dict(attrs)
        classes = _split_classes(attr_map.get("class"))
        node = _ElementNode(tag=tag_l, attrs=attr_map, classes=classes)
        self._stack[-1].children.append(node)
        if tag_l not in VOID_ELEMENTS:
            self._stack.append(node)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, Optional[str]]]
    ) -> None:
        tag_l = tag.lower()
        attr_map = _attrs_to_dict(attrs)
        classes = _split_classes(attr_map.get("class"))
        node = _ElementNode(tag=tag_l, attrs=attr_map, classes=classes)
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in VOID_ELEMENTS:
            return
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == tag_l:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if data:
            self._stack[-1].children.append(_TextNode(data))


def _normalize_text(text: str) -> str:
    cleaned = ZERO_WIDTH_RE.sub("", text)
    return WHITESPACE_RE.sub(" ", cleaned)


def _join_inline(parts: list[str]) -> str:
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        if not out:
            out.append(part)
            continue
        prev = out[-1]
        if part.startswith("\n"):
            out[-1] = prev.rstrip(" ")
            out.append(part)
        elif prev.endswith("\n"):
            trimmed = part.lstrip(" ")
            if trimmed:
                out.append(trimmed)
        elif prev.endswith(" ") and part.startswith(" "):
            trimmed = part.lstrip(" ")
            if trimmed:
                out.append(trimmed)
        else:
            out.append(part)
    return "".join(out)


def _wrap_emphasis(inner: str, marker: str) -> str:
    if not inner:
        return ""
    has_lead = inner[0] == " "
    has_trail = inner[-1] == " "
    core = inner.strip()
    if not core:
        return ""
    lead = " " if has_lead else ""
    trail = " " if has_trail else ""
    return f"{lead}{marker}{core}{marker}{trail}"


def _strip_outer_pairs(text: str, pairs: tuple[tuple[str, str], ...]) -> str:
    s = text.strip()
    changed = True
    while changed and len(s) >= 2:
        changed = False
        for left, right in pairs:
            if s.startswith(left) and s.endswith(right):
                s = s[len(left) : len(s) - len(right)].strip()
                changed = True
                break
    return s


def _clean_chip_label(raw: str, href: str) -> str:
    label = ZERO_WIDTH_RE.sub("", raw)
    label = HIGHLIGHT_MARKER_RE.sub("", label)
    label = SITE_BADGE_RE.sub("", label)
    label = WHITESPACE_RE.sub(" ", label).strip()
    label = TRAILING_BADGE_SEP_RE.sub("", label)
    label = LEADING_BADGE_SEP_RE.sub("", label)
    label = _strip_outer_pairs(label, (("[", "]"),))
    label = WHITESPACE_RE.sub(" ", label).strip()
    if not label:
        parsed = urlparse(href)
        label = parsed.hostname or href
    return label


def _clean_followup_text(raw: str) -> str:
    text = ZERO_WIDTH_RE.sub("", raw)
    text = HIGHLIGHT_MARKER_RE.sub("", text)
    text = SITE_BADGE_RE.sub("", text)
    text = WHITESPACE_RE.sub(" ", text).strip()
    text = _strip_outer_pairs(
        text,
        (
            ('"', '"'),
            ("'", "'"),
            ("\u201c", "\u201d"),
            ("\u2018", "\u2019"),
            ("[", "]"),
        ),
    )
    text = WHITESPACE_RE.sub(" ", text).strip()
    return text


def _is_aria_hidden(el: _ElementNode) -> bool:
    return el.attrs.get("aria-hidden", "").strip().lower() == "true"


def _is_heading(el: _ElementNode) -> bool:
    return el.tag in HEADING_TAGS or HEADING_CLASS in el.classes


def _is_followup(el: _ElementNode) -> bool:
    return bool(el.classes & FOLLOWUP_CLASSES)


def _has_followup_descendant(el: _ElementNode) -> bool:
    for child in el.children:
        if isinstance(child, _ElementNode):
            if _is_followup(child) or _has_followup_descendant(child):
                return True
    return False


def _is_block_element(el: _ElementNode) -> bool:
    if el.tag in IGNORED_ELEMENTS:
        return False
    if _is_heading(el):
        return True
    if el.tag in ("ul", "ol", "li", "pre", "table", "hr"):
        return True
    if LIST_ITEM_CLASS in el.classes:
        return True
    if el.tag in CONTAINER_BLOCK_TAGS:
        return True
    if el.classes & BLOCK_CLASSES:
        return True
    return False


class _AnswerConverter:
    """Walks a parsed DOM tree to produce Markdown, citations, images, and follow-ups."""

    def __init__(self) -> None:
        self.citations: list[Citation] = []
        self._seen_citation_urls: set[str] = set()
        self.images: list[str] = []
        self._seen_images: set[str] = set()
        self.follow_up_questions: list[str] = []
        self._seen_follow_ups: set[str] = set()

    def convert(self, root: _ElementNode) -> ParsedAnswer:
        pieces = self._render_blocks(root.children, list_depth=0, in_chip_span=False)
        raw_body = self._join_blocks(pieces)
        body = self._finalize_body(raw_body)

        sections: list[str] = []
        if body:
            sections.append(body)
        if self.images:
            img_block = "\n".join(f"![]({url})" for url in self.images)
            sections.append(f"## Images\n\n{img_block}")
        if self.follow_up_questions:
            fu_block = "\n".join(f"- {q}" for q in self.follow_up_questions)
            sections.append(f"## Follow-ups\n\n{fu_block}")

        return ParsedAnswer(
            content="\n\n".join(sections),
            citations=self.citations,
            images=self.images,
            follow_up_questions=self.follow_up_questions,
        )

    def _register_image(self, el: _ElementNode) -> None:
        if el.tag != "img":
            return
        src = el.attrs.get("src", "").strip()
        if not src or src.startswith("/"):
            return
        if "encrypted-tbn" not in src:
            return
        if not _is_external_http_url(src):
            return
        if src not in self._seen_images:
            self._seen_images.add(src)
            self.images.append(src)

    def _collect_images_only(self, node: _Node) -> None:
        if not isinstance(node, _ElementNode):
            return
        if node.tag in IGNORED_ELEMENTS:
            return
        if node.tag == "img":
            self._register_image(node)
            return
        for child in node.children:
            self._collect_images_only(child)

    def _register_citation(self, href: str, label: str) -> None:
        if href not in self._seen_citation_urls:
            self._seen_citation_urls.add(href)
            self.citations.append(
                Citation(index=len(self.citations) + 1, url=href, title=label)
            )

    def _extract_plain_text(self, nodes: list[_Node]) -> str:
        parts: list[str] = []
        for node in nodes:
            if isinstance(node, _TextNode):
                parts.append(_normalize_text(node.text))
            else:
                if node.tag in IGNORED_ELEMENTS:
                    continue
                if _is_aria_hidden(node):
                    self._collect_images_only(node)
                    continue
                if node.tag == "img":
                    self._register_image(node)
                    continue
                if node.tag == "br":
                    parts.append(" ")
                    continue
                parts.append(self._extract_plain_text(node.children))
        return _join_inline(parts)

    def _extract_followup(self, el: _ElementNode) -> None:
        if _has_followup_descendant(el):
            for child in el.children:
                if isinstance(child, _ElementNode):
                    if _is_followup(child):
                        self._extract_followup(child)
                    elif _has_followup_descendant(child):
                        self._extract_followup(child)
                    else:
                        self._collect_images_only(child)
            return

        raw = self._extract_plain_text(el.children)
        cleaned = _clean_followup_text(raw)
        if not cleaned:
            return
        if cleaned.lower() in FOLLOWUP_UI_STOPWORDS:
            return
        if cleaned not in self._seen_follow_ups:
            self._seen_follow_ups.add(cleaned)
            self.follow_up_questions.append(cleaned)

    def _join_blocks(self, pieces: list[tuple[str, str]]) -> str:
        out: list[str] = []
        prev_kind: Optional[str] = None
        for kind, text in pieces:
            if not text:
                continue
            if not out:
                out.append(text)
            elif prev_kind == "list_item" and kind == "list_item":
                out.append("\n" + text)
            else:
                out.append("\n\n" + text)
            prev_kind = kind
        return "".join(out)

    def _render_blocks(
        self,
        nodes: list[_Node],
        list_depth: int,
        in_chip_span: bool,
    ) -> list[tuple[str, str]]:
        pieces: list[tuple[str, str]] = []
        inline_buf: list[_Node] = []

        def flush_inline() -> None:
            if not inline_buf:
                return
            rendered = self._render_inline(
                inline_buf,
                in_bold=False,
                in_italic=False,
                in_chip_span=in_chip_span,
            )
            inline_buf.clear()
            text = rendered.strip(" \t\n")
            if text:
                pieces.append(("para", text))

        for node in nodes:
            if isinstance(node, _TextNode):
                inline_buf.append(node)
                continue

            if node.tag in IGNORED_ELEMENTS:
                continue
            if _is_aria_hidden(node):
                if _is_block_element(node):
                    flush_inline()
                    self._collect_images_only(node)
                else:
                    inline_buf.append(node)
                continue
            if _is_followup(node):
                if _is_block_element(node):
                    flush_inline()
                    self._extract_followup(node)
                else:
                    inline_buf.append(node)
                continue

            if _is_block_element(node):
                flush_inline()
                if _is_heading(node):
                    heading = self._render_heading(node, in_chip_span)
                    if heading:
                        pieces.append(("heading", heading))
                elif node.tag in ("ul", "ol"):
                    lines = self._render_list(node, list_depth, in_chip_span)
                    if lines:
                        pieces.append(("list", "\n".join(lines)))
                elif node.tag == "li" or LIST_ITEM_CLASS in node.classes:
                    lines = self._render_list_item(node, list_depth, in_chip_span)
                    if lines:
                        pieces.append(("list_item", "\n".join(lines)))
                elif node.tag == "pre":
                    code_block = self._render_pre(node)
                    if code_block:
                        pieces.append(("code", code_block))
                elif node.tag == "table":
                    table_md = self._render_table(node, in_chip_span)
                    if table_md:
                        pieces.append(("table", table_md))
                elif node.tag == "hr":
                    pass
                else:
                    child_pieces = self._render_blocks(
                        node.children,
                        list_depth=list_depth,
                        in_chip_span=in_chip_span,
                    )
                    pieces.extend(child_pieces)
            else:
                inline_buf.append(node)

        flush_inline()
        return pieces

    def _render_heading(self, el: _ElementNode, in_chip_span: bool) -> str:
        if HEADING_CLASS in el.classes:
            level = 2
        elif el.tag in HEADING_TAGS:
            level = int(el.tag[1])
        else:
            level = 2
        inner = self._render_inline(
            el.children,
            in_bold=False,
            in_italic=False,
            in_chip_span=in_chip_span,
        )
        text = inner.replace("\n", " ").strip()
        text = HIGHLIGHT_MARKER_RE.sub("", text).strip()
        text = LEADING_HASHES_RE.sub("", text).strip()
        if not text:
            return ""
        return f"{'#' * level} {text}"

    def _render_list(
        self,
        el: _ElementNode,
        depth: int,
        in_chip_span: bool,
    ) -> list[str]:
        lines: list[str] = []
        for child in el.children:
            if isinstance(child, _TextNode):
                continue
            if child.tag in IGNORED_ELEMENTS:
                continue
            if _is_aria_hidden(child):
                self._collect_images_only(child)
                continue
            if _is_followup(child):
                self._extract_followup(child)
                continue
            if child.tag == "li" or LIST_ITEM_CLASS in child.classes:
                lines.extend(self._render_list_item(child, depth, in_chip_span))
            elif child.tag in ("ul", "ol"):
                lines.extend(self._render_list(child, depth + 1, in_chip_span))
            else:
                # Some malformed lists wrap <li> items inside a <div>.
                lines.extend(self._render_list(child, depth, in_chip_span))
        return lines

    def _render_list_item(
        self,
        el: _ElementNode,
        depth: int,
        in_chip_span: bool,
    ) -> list[str]:
        inline_parts: list[str] = []
        nested_lines: list[str] = []

        def walk(children: list[_Node]) -> None:
            for child in children:
                if isinstance(child, _TextNode):
                    inline_parts.append(_normalize_text(child.text))
                    continue
                if child.tag in IGNORED_ELEMENTS:
                    continue
                if _is_aria_hidden(child):
                    self._collect_images_only(child)
                    continue
                if _is_followup(child):
                    self._extract_followup(child)
                    continue
                if child.tag in ("ul", "ol"):
                    nested_lines.extend(
                        self._render_list(child, depth + 1, in_chip_span)
                    )
                elif child.tag == "pre":
                    code_block = self._render_pre(child)
                    if code_block:
                        nested_lines.append(code_block)
                elif child.tag == "table":
                    table_md = self._render_table(child, in_chip_span)
                    if table_md:
                        nested_lines.append(table_md)
                elif child.tag in CONTAINER_BLOCK_TAGS or (child.classes & BLOCK_CLASSES):
                    if inline_parts and not inline_parts[-1].endswith((" ", "\n")):
                        inline_parts.append(" ")
                    walk(child.children)
                else:
                    inline_parts.append(
                        self._render_inline(
                            [child],
                            in_bold=False,
                            in_italic=False,
                            in_chip_span=in_chip_span,
                        )
                    )

        walk(el.children)
        text = _join_inline(inline_parts).strip(" \t\n")
        indent = "  " * depth
        result: list[str] = []
        if text:
            result.append(f"{indent}- {text}")
        result.extend(nested_lines)
        return result

    def _extract_pre_text(self, node: _Node) -> str:
        if isinstance(node, _TextNode):
            return ZERO_WIDTH_RE.sub("", node.text)
        if node.tag in IGNORED_ELEMENTS or _is_aria_hidden(node):
            return ""
        if node.tag == "br":
            return "\n"
        return "".join(self._extract_pre_text(c) for c in node.children)

    def _detect_code_language(self, el: _ElementNode) -> str:
        for cls in el.classes:
            m = LANGUAGE_CLASS_RE.match(cls)
            if m:
                return m.group(1)
        for child in el.children:
            if isinstance(child, _ElementNode) and child.tag == "code":
                for cls in child.classes:
                    m = LANGUAGE_CLASS_RE.match(cls)
                    if m:
                        return m.group(1)
        return ""

    def _render_pre(self, el: _ElementNode) -> str:
        raw = self._extract_pre_text(el)
        code = raw.strip("\r\n")
        if not code.strip():
            return ""
        lang = self._detect_code_language(el)
        fence = "````" if "```" in code else "```"
        return f"{fence}{lang}\n{code}\n{fence}"

    def _render_inline_code(self, el: _ElementNode) -> str:
        raw = self._extract_plain_text(el.children).strip()
        if not raw:
            return ""
        if "`" in raw:
            return f"`` {raw} ``"
        return f"`{raw}`"

    def _render_citation_chip(self, el: _ElementNode) -> str:
        href = el.attrs.get("href", "").strip()
        raw_text = self._extract_plain_text(el.children)
        label = _clean_chip_label(raw_text, href)
        self._register_citation(href, label)
        return f"[[{label}]({href})]"

    def _render_link(
        self,
        el: _ElementNode,
        in_bold: bool,
        in_italic: bool,
        in_chip_span: bool,
    ) -> str:
        href = el.attrs.get("href", "").strip()
        if _is_citation_anchor(el.tag, el.attrs, el.classes, in_chip_span):
            return self._render_citation_chip(el)
        inner = self._render_inline(
            el.children,
            in_bold=in_bold,
            in_italic=in_italic,
            in_chip_span=in_chip_span,
        )
        if not href or href.lower().startswith("javascript:"):
            return inner
        has_lead = bool(inner) and inner[0] == " "
        has_trail = bool(inner) and inner[-1] == " "
        core = inner.strip()
        if not core:
            core = href
        lead = " " if has_lead else ""
        trail = " " if has_trail else ""
        return f"{lead}[{core}]({href}){trail}"

    def _render_inline(
        self,
        nodes: list[_Node],
        in_bold: bool,
        in_italic: bool,
        in_chip_span: bool,
    ) -> str:
        parts: list[str] = []
        for node in nodes:
            if isinstance(node, _TextNode):
                parts.append(_normalize_text(node.text))
                continue

            if node.tag in IGNORED_ELEMENTS:
                continue
            if _is_aria_hidden(node):
                self._collect_images_only(node)
                continue
            if _is_followup(node):
                self._extract_followup(node)
                continue
            if node.tag == "img":
                self._register_image(node)
                continue
            if node.tag == "br":
                parts.append("\n")
                continue
            if node.tag == "code":
                parts.append(self._render_inline_code(node))
                continue
            if node.tag == "a":
                parts.append(
                    self._render_link(node, in_bold, in_italic, in_chip_span)
                )
                continue

            child_chip_span = in_chip_span or _is_chip_styled_span(
                node.tag, node.attrs, node.classes
            )

            if node.tag in ("strong", "b") or BOLD_CLASS in node.classes:
                inner = self._render_inline(
                    node.children,
                    in_bold=True,
                    in_italic=in_italic,
                    in_chip_span=child_chip_span,
                )
                parts.append(inner if in_bold else _wrap_emphasis(inner, "**"))
                continue

            if node.tag in ("em", "i"):
                inner = self._render_inline(
                    node.children,
                    in_bold=in_bold,
                    in_italic=True,
                    in_chip_span=child_chip_span,
                )
                parts.append(inner if in_italic else _wrap_emphasis(inner, "*"))
                continue

            parts.append(
                self._render_inline(
                    node.children,
                    in_bold=in_bold,
                    in_italic=in_italic,
                    in_chip_span=child_chip_span,
                )
            )
        return _join_inline(parts)

    def _collect_table_rows(self, el: _ElementNode) -> list[_ElementNode]:
        rows: list[_ElementNode] = []
        for child in el.children:
            if not isinstance(child, _ElementNode):
                continue
            if child.tag in IGNORED_ELEMENTS or _is_aria_hidden(child):
                continue
            if child.tag == "tr":
                rows.append(child)
            elif child.tag in ("thead", "tbody", "tfoot"):
                rows.extend(self._collect_table_rows(child))
        return rows

    def _render_table(self, el: _ElementNode, in_chip_span: bool) -> str:
        tr_nodes = self._collect_table_rows(el)
        rendered_rows: list[list[str]] = []
        for tr in tr_nodes:
            cells: list[str] = []
            for child in tr.children:
                if not isinstance(child, _ElementNode):
                    continue
                if child.tag not in ("th", "td"):
                    continue
                cell_md = self._render_inline(
                    child.children,
                    in_bold=False,
                    in_italic=False,
                    in_chip_span=in_chip_span,
                )
                cell_md = WHITESPACE_RE.sub(" ", cell_md).strip()
                cells.append(cell_md)
            if cells:
                rendered_rows.append(cells)

        if not rendered_rows:
            return ""

        num_cols = max(len(r) for r in rendered_rows)
        padded = [r + [""] * (num_cols - len(r)) for r in rendered_rows]

        lines = [
            "| " + " | ".join(padded[0]) + " |",
            "| " + " | ".join(["---"] * num_cols) + " |",
        ]
        for row in padded[1:]:
            lines.append("| " + " | ".join(row) + " |")
        return "\n".join(lines)

    def _finalize_body(self, raw: str) -> str:
        text = ZERO_WIDTH_RE.sub("", raw)
        text = HIGHLIGHT_MARKER_RE.sub("", text)

        out_lines: list[str] = []
        in_fence = False
        fence_marker = ""
        for line in text.split("\n"):
            stripped = line.strip()
            if not in_fence and (stripped.startswith("```") or stripped.startswith("````")):
                in_fence = True
                fence_marker = "````" if stripped.startswith("````") else "```"
                out_lines.append(line.rstrip(" \t"))
                continue
            if in_fence:
                out_lines.append(line.rstrip(" \t"))
                if stripped == fence_marker:
                    in_fence = False
                    fence_marker = ""
                continue

            cleaned_line = line.rstrip(" \t")
            cleaned_line = INNER_MULTI_SPACE_RE.sub(" ", cleaned_line)
            if EMPTY_HEADING_RE.match(cleaned_line):
                continue
            if UI_NOISE_LINE_RE.match(cleaned_line.strip()):
                continue
            out_lines.append(cleaned_line)

        result = "\n".join(out_lines)
        result = MULTI_NEWLINE_RE.sub("\n\n", result)
        return result.strip()


def parse_answer(html: str) -> ParsedAnswer:
    """Convert an AI Mode HTML fragment (or full page) into a ParsedAnswer."""
    if not isinstance(html, str) or not html:
        return ParsedAnswer(content="")

    region = extract_answer_region(html)
    builder = _TreeBuilder()
    try:
        builder.feed(region)
        builder.close()
    except Exception:
        pass

    try:
        return _AnswerConverter().convert(builder.root)
    except Exception:
        return ParsedAnswer(content="")
