"""Confluence storage format (XHTML with ac:/ri: elements) -> Markdown.

Stdlib only. The goal is faithful, readable text for search and citation, not a
round-trippable conversion: macros that render dynamic content (children lists,
Jira tables, diagrams) become a short marker.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import List, Optional
from urllib.parse import urljoin

VOID = {"br", "hr", "img", "col", "input", "meta", "link", "source", "wbr"}
BLOCK = {"p", "div", "section", "article", "header", "footer", "main", "aside", "nav",
         "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "table", "thead", "tbody",
         "tfoot", "tr", "th", "td", "pre", "blockquote", "hr", "dl", "dt", "dd", "figure"}
PANEL_MACROS = {"info": "Info", "note": "Note", "warning": "Warning", "tip": "Tip",
                "panel": "", "success": "Success", "error": "Error"}
DROP_MACROS = {"toc", "anchor", "children", "pagetree", "recently-updated", "contributors",
               "livesearch", "pagetreesearch", "create-from-template", "content-report-table",
               "page-properties-report", "blog-posts", "profile", "viewfile", "attachments"}
DIAGRAM_MACROS = {"drawio", "gliffy", "plantuml", "mermaid", "inc-drawio", "lucidchart"}


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs=None, parent: "Optional[Node]" = None):
        self.tag = tag
        self.attrs = dict(attrs or {})
        self.children: List = []   # Node | str
        self.parent = parent

    def find(self, tag: str) -> "Optional[Node]":
        for c in self.children:
            if isinstance(c, Node):
                if c.tag == tag:
                    return c
                hit = c.find(tag)
                if hit is not None:
                    return hit
        return None

    def direct(self, tag: str) -> "List[Node]":
        return [c for c in self.children if isinstance(c, Node) and c.tag == tag]

    def text(self) -> str:
        out = []
        for c in self.children:
            out.append(c if isinstance(c, str) else c.text())
        return "".join(out)


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        n = Node(tag, attrs, self.cur)
        self.cur.children.append(n)
        if tag not in VOID:
            self.cur = n

    def handle_startendtag(self, tag, attrs):
        self.cur.children.append(Node(tag, attrs, self.cur))

    def handle_endtag(self, tag):
        n = self.cur
        while n is not None and n.tag != tag:
            n = n.parent
        if n is not None and n.parent is not None:
            self.cur = n.parent

    def handle_data(self, data):
        self.cur.children.append(data)

    def unknown_decl(self, data):
        if data.startswith("CDATA["):
            self.cur.children.append(data[len("CDATA["):])


def parse(storage: str) -> Node:
    b = _TreeBuilder()
    b.feed(storage or "")
    b.close()
    return b.root


def _param(macro: Node, name: str) -> str:
    for c in macro.children:
        if isinstance(c, Node) and c.tag == "ac:parameter" and c.attrs.get("ac:name") == name:
            return c.text().strip()
    return ""


_WS = re.compile(r"[ \t\r\n\f\v]+")


def _inline_escape_pipes(s: str) -> str:
    return s.replace("|", "\\|")


class Renderer:
    def __init__(self, site_base: str = ""):
        self.site_base = site_base.rstrip("/")

    # -- public -----------------------------------------------------------
    def render(self, root: Node) -> str:
        md = self.blocks(root.children)
        md = re.sub(r"\n{3,}", "\n\n", md)
        return md.strip() + "\n" if md.strip() else ""

    # -- blocks -------------------------------------------------------------
    def blocks(self, children, list_depth: int = 0) -> str:
        out: List[str] = []
        inline_buf: List[str] = []

        def flush():
            text = "".join(inline_buf).strip()
            inline_buf.clear()
            if text:
                out.append(text)

        for c in children:
            if isinstance(c, str):
                inline_buf.append(_WS.sub(" ", c))
                continue
            if self._is_block(c):
                flush()
                b = self.block(c, list_depth)
                if b.strip():
                    out.append(b.strip("\n"))
            else:
                inline_buf.append(self.inline(c))
        flush()
        return "\n\n".join(out)

    def _is_block(self, n: Node) -> bool:
        if n.tag in BLOCK:
            return True
        if n.tag == "ac:structured-macro":
            name = n.attrs.get("ac:name", "")
            return name not in ("status", "jira", "anchor") or name == "code"
        if n.tag in ("ac:task-list", "ac:layout", "ac:layout-section", "ac:layout-cell",
                     "ac:rich-text-body", "ac:adf-extension", "ac:image"):
            return n.tag != "ac:image"
        return False

    def block(self, n: Node, depth: int) -> str:
        t = n.tag
        if t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            return "#" * int(t[1]) + " " + self.inline_children(n).strip()
        if t in ("p", "div", "section", "article", "header", "footer", "main", "aside",
                 "nav", "figure", "dd", "dt", "dl", "thead", "tbody", "tfoot",
                 "ac:layout", "ac:layout-section", "ac:layout-cell", "ac:rich-text-body",
                 "ac:adf-extension"):
            return self.blocks(n.children, depth)
        if t == "hr":
            return "---"
        if t == "pre":
            return "~~~\n" + n.text().strip("\n") + "\n~~~"
        if t == "blockquote":
            inner = self.blocks(n.children, depth)
            return "\n".join("> " + ln if ln else ">" for ln in inner.splitlines())
        if t in ("ul", "ol"):
            return self.list_(n, depth)
        if t == "li":
            return "- " + self.blocks(n.children, depth + 1)
        if t == "table":
            return self.table(n)
        if t in ("tr", "td", "th"):
            return self.inline_children(n)
        if t == "ac:task-list":
            lines = []
            for task in n.direct("ac:task"):
                status = task.find("ac:task-status")
                body = task.find("ac:task-body")
                done = status is not None and status.text().strip() == "complete"
                text = self.inline_children(body).strip() if body is not None else ""
                lines.append(("- [x] " if done else "- [ ] ") + text)
            return "\n".join(lines)
        if t == "ac:structured-macro":
            return self.macro(n, depth)
        return self.blocks(n.children, depth)

    def list_(self, n: Node, depth: int) -> str:
        ordered = n.tag == "ol"
        lines: List[str] = []
        i = 0
        for c in n.children:
            if not isinstance(c, Node):
                continue
            if c.tag in ("ul", "ol"):           # malformed nesting: list directly in list
                lines.append(self.list_(c, depth + 1))
                continue
            if c.tag != "li":
                continue
            i += 1
            marker = f"{i}. " if ordered else "- "
            head: List[str] = []
            nested: List[str] = []
            for cc in c.children:
                if isinstance(cc, Node) and cc.tag in ("ul", "ol"):
                    nested.append(self.list_(cc, depth + 1))
                elif isinstance(cc, Node) and self._is_block(cc):
                    head.append(self.block(cc, depth + 1).strip())
                elif isinstance(cc, str):
                    head.append(_WS.sub(" ", cc))
                else:
                    head.append(self.inline(cc))
            text = " ".join(x.strip() for x in head if x.strip())
            lines.append("  " * depth + marker + text)
            lines.extend(nested)
        return "\n".join(lines)

    def table(self, n: Node) -> str:
        rows: List[List[str]] = []
        header_first = False

        def walk(x: Node):
            nonlocal header_first
            for c in x.children:
                if not isinstance(c, Node):
                    continue
                if c.tag == "tr":
                    cells = [cc for cc in c.children if isinstance(cc, Node) and cc.tag in ("td", "th")]
                    if not rows and cells and all(cc.tag == "th" for cc in cells):
                        header_first = True
                    rows.append([_inline_escape_pipes(self._cell(cc)) for cc in cells])
                elif c.tag in ("thead", "tbody", "tfoot", "colgroup"):
                    walk(c)
        walk(n)
        if not rows:
            return ""
        width = max(len(r) for r in rows)
        rows = [r + [""] * (width - len(r)) for r in rows]
        if header_first:
            head, body = rows[0], rows[1:]
        else:
            head, body = [""] * width, rows
        out = ["| " + " | ".join(head) + " |", "|" + "---|" * width]
        out += ["| " + " | ".join(r) + " |" for r in body]
        return "\n".join(out)

    def _cell(self, c: Node) -> str:
        txt = self.blocks(c.children)
        return " <br> ".join(ln.strip() for ln in txt.splitlines() if ln.strip())

    def macro(self, n: Node, depth: int) -> str:
        name = n.attrs.get("ac:name", "")
        body = n.find("ac:rich-text-body")
        if name in ("code", "noformat"):
            lang = _param(n, "language") if name == "code" else ""
            ptb = n.find("ac:plain-text-body")
            code = ptb.text() if ptb is not None else ""
            fence = "~~~~" if "~~~" in code else "~~~"
            return f"{fence}{lang}\n{code.strip(chr(10))}\n{fence}"
        if name in PANEL_MACROS:
            label = PANEL_MACROS[name] or _param(n, "title")
            title = _param(n, "title")
            inner = self.blocks(body.children, depth) if body is not None else ""
            head = f"**{label}{': ' + title if title and title != label else ''}**" if label else ""
            text = (head + "\n" + inner).strip() if head else inner
            return "\n".join("> " + ln if ln else ">" for ln in text.splitlines())
        if name == "expand":
            title = _param(n, "title") or "Details"
            inner = self.blocks(body.children, depth) if body is not None else ""
            return f"**{title}**\n\n{inner}"
        if name in DIAGRAM_MACROS:
            dn = _param(n, "diagramName") or _param(n, "name") or name
            return f"[diagram: {dn}]"
        if name in DROP_MACROS:
            return ""
        if name == "excerpt" or name == "section" or name == "column" or name == "details":
            return self.blocks(body.children, depth) if body is not None else ""
        if body is not None:
            return self.blocks(body.children, depth)
        return ""

    # -- inline -------------------------------------------------------------
    def inline_children(self, n: Optional[Node]) -> str:
        if n is None:
            return ""
        out = []
        for c in n.children:
            if isinstance(c, str):
                out.append(_WS.sub(" ", c))
            elif self._is_block(c):
                out.append(" " + self.block(c, 0).replace("\n", " ") + " ")
            else:
                out.append(self.inline(c))
        return "".join(out)

    def _wrap(self, mark: str, inner: str) -> str:
        s = inner.strip()
        if not s:
            return inner
        lead = " " if inner[:1].isspace() else ""
        trail = " " if inner[-1:].isspace() else ""
        return f"{lead}{mark}{s}{mark}{trail}"

    def inline(self, n: Node) -> str:
        t = n.tag
        if t == "br":
            return "  \n"
        if t in ("strong", "b"):
            return self._wrap("**", self.inline_children(n))
        if t in ("em", "i"):
            return self._wrap("*", self.inline_children(n))
        if t in ("s", "del", "strike"):
            return self._wrap("~~", self.inline_children(n))
        if t == "code":
            s = n.text()
            return f"`{s}`" if "`" not in s else f"`` {s} ``"
        if t == "a":
            text = self.inline_children(n).strip()
            href = n.attrs.get("href", "")
            if href.startswith("/") and self.site_base:
                href = urljoin(self.site_base + "/", href.lstrip("/"))
            if not href:
                return text
            return f"[{text or href}]({href})"
        if t == "ac:link":
            body = n.find("ac:link-body") or n.find("ac:plain-text-link-body")
            label = body.text().strip() if body is not None else ""
            target = None
            for c in n.children:
                if isinstance(c, Node) and c.tag.startswith("ri:"):
                    target = c
                    break
            if target is None:
                return label
            if target.tag == "ri:page" or target.tag == "ri:blog-post":
                return label or target.attrs.get("ri:content-title", "")
            if target.tag == "ri:attachment":
                return label or f"[attachment: {target.attrs.get('ri:filename', '')}]"
            if target.tag == "ri:user":
                return label or "[a person]"
            if target.tag == "ri:url":
                url = target.attrs.get("ri:value", "")
                return f"[{label or url}]({url})"
            return label
        if t == "ac:image":
            att = n.find("ri:attachment")
            url = n.find("ri:url")
            alt = n.attrs.get("ac:alt", "")
            if att is not None:
                return f"[image: {alt or att.attrs.get('ri:filename', '')}]"
            if url is not None:
                return f"[image: {alt or url.attrs.get('ri:value', '')}]"
            return "[image]"
        if t == "img":
            return f"[image: {n.attrs.get('alt', '')}]".replace(": ]", "]")
        if t == "ac:emoticon":
            return ""
        if t == "ac:structured-macro":
            name = n.attrs.get("ac:name", "")
            if name == "status":
                return f"[{_param(n, 'title') or 'status'}]"
            if name == "jira":
                return _param(n, "key") or "[jira issues]"
            if name == "anchor":
                return ""
            return self.inline_children(n.find("ac:rich-text-body"))
        if t == "ac:parameter" or t == "ac:placeholder":
            return ""
        if t == "time":
            return n.attrs.get("datetime", "") or n.text()
        if t.startswith("ri:"):
            return ""
        if t in ("sup", "sub", "span", "u", "font", "small", "big", "abbr", "cite",
                 "label", "mark", "ac:inline-comment-marker", "ac:task-body"):
            return self.inline_children(n)
        return self.inline_children(n)


def to_markdown(storage: str, site_base: str = "") -> str:
    """Convert a Confluence storage-format body to Markdown."""
    return Renderer(site_base).render(parse(storage))
