"""A small YAML reader for Kubernetes manifests and Compose files.

It covers the subset these files use in practice: block mappings, block
sequences, flow mappings and sequences (possibly across lines), quoted and
plain scalars, block scalars, comments, multiple documents, and anchors and
aliases (resolved, with merge keys "<<"). Every scalar keeps its line number.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple


class Node:
    __slots__ = ("value", "line")

    def __init__(self, value: Any, line: int):
        self.value = value
        self.line = line

    def __repr__(self):  # pragma: no cover
        return f"Node({self.value!r}, {self.line})"


class YamlError(Exception):
    pass


_KEY_RE = re.compile(r"""^(?:"((?:[^"\\]|\\.)*)"|'((?:[^']|'')*)'|([^\s'"\[{][^:]*?|[^:\s'"{}\[\]]))\s*:(?:\s+(.*))?$""")


def _strip_comment(s: str) -> str:
    out = []
    q = None
    i = 0
    while i < len(s):
        c = s[i]
        if q:
            out.append(c)
            if q == '"' and c == "\\" and i + 1 < len(s):
                out.append(s[i + 1])
                i += 2
                continue
            if c == q:
                if q == "'" and i + 1 < len(s) and s[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                q = None
        else:
            if c in "\"'" and (i == 0 or s[i - 1] in " \t:,[{"):
                q = c
                out.append(c)
            elif c == "#" and (i == 0 or s[i - 1] in " \t"):
                break
            else:
                out.append(c)
        i += 1
    return "".join(out).rstrip()


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        body = s[1:-1]
        try:
            return bytes(body, "utf-8").decode("unicode_escape") if "\\" in body else body
        except UnicodeDecodeError:
            return body
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


class _Line:
    __slots__ = ("indent", "text", "no", "raw")

    def __init__(self, indent, text, no, raw=""):
        self.indent = indent
        self.text = text
        self.no = no
        self.raw = raw


class Parser:
    def __init__(self, text: str):
        self.src = text.splitlines()
        self.lines: List[_Line] = []
        self._prepare()
        self.pos = 0
        self.anchors: Dict[str, Node] = {}

    # ---------- preprocessing ----------
    def _prepare(self):
        i = 0
        n = len(self.src)
        while i < n:
            raw = self.src[i]
            stripped = raw.lstrip(" ")
            if not stripped.strip() or stripped.startswith("#"):
                i += 1
                continue
            indent = len(raw) - len(stripped)
            if "\t" in raw[:indent + 1] and raw.startswith("\t"):
                indent = len(raw) - len(raw.lstrip("\t "))
            text = _strip_comment(stripped)
            if not text:
                i += 1
                continue
            self.lines.append(_Line(indent, text, i + 1, raw))
            # block scalar: swallow the literal body
            m = re.search(r"(?:^|[\s:\-])([|>])([+-]?\d*|\d*[+-]?)\s*$", text)
            if m and not text.startswith(("|", ">")) or (m and text in ("|", ">", "|-", ">+", "|+")):
                j = i + 1
                body = []
                while j < n:
                    r = self.src[j]
                    if r.strip() == "":
                        body.append("")
                        j += 1
                        continue
                    ind = len(r) - len(r.lstrip(" "))
                    if ind <= indent:
                        break
                    body.append(r.strip())
                    j += 1
                joined = " ".join(b for b in body if b)
                self.lines[-1].text = text[: m.start(1)] + '"' + joined.replace('"', '\\"') + '"'
                i = j
                continue
            i += 1

    # ---------- helpers ----------
    def peek(self) -> Optional[_Line]:
        return self.lines[self.pos] if self.pos < len(self.lines) else None

    def _anchor(self, text: str) -> Tuple[Optional[str], Optional[str], str]:
        """Pull leading &anchor / !tag tokens off a value. Returns (anchor, alias, rest)."""
        anchor = alias = None
        while True:
            m = re.match(r"^(&\S+|!\S*)(?:\s+(.*))?$", text)
            if not m:
                break
            if m.group(1).startswith("&"):
                anchor = m.group(1)[1:]
            text = (m.group(2) or "").strip()
        m = re.match(r"^\*(\S+)\s*$", text)
        if m:
            alias = m.group(1)
        return anchor, alias, text

    def _register(self, anchor, node):
        if anchor:
            self.anchors[anchor] = node
        return node

    # ---------- documents ----------
    def documents(self) -> List[Node]:
        docs = []
        while self.pos < len(self.lines):
            ln = self.peek()
            if ln.text in ("---", "...") or ln.text.startswith("--- "):
                if ln.text.startswith("--- ") and ln.text != "---":
                    ln.text = ln.text[4:].strip()
                    self.anchors = {}
                    docs.append(self.parse_node(-1))
                    continue
                self.pos += 1
                self.anchors = {}
                continue
            docs.append(self.parse_node(-1))
        return docs

    # ---------- nodes ----------
    def parse_node(self, parent_indent: int) -> Node:
        ln = self.peek()
        if ln is None:
            return Node(None, 0)
        anchor, alias, rest = self._anchor(ln.text)
        if alias is not None:
            self.pos += 1
            return self.anchors.get(alias, Node(None, ln.no))
        if rest != ln.text:
            if rest == "":
                self.pos += 1
                nxt = self.peek()
                if nxt is not None and nxt.indent > ln.indent:
                    return self._register(anchor, self.parse_node(ln.indent - 1 if nxt.indent <= ln.indent else ln.indent))
                if nxt is not None and nxt.indent == ln.indent and nxt.text.startswith("- ") or (nxt is not None and nxt.text == "-"):
                    return self._register(anchor, self.parse_sequence(ln.indent))
                return self._register(anchor, Node(None, ln.no))
            ln.text = rest
        if ln.text.startswith(("{", "[")):
            self.pos += 1
            buf, line = ln.text, ln.no
            while not _flow_balanced(buf) and self.pos < len(self.lines):
                buf += " " + self.lines[self.pos].text
                self.pos += 1
            node, _ = _parse_flow(buf, 0, line, self.anchors)
            return self._register(anchor, node)
        if ln.text == "-" or ln.text.startswith("- "):
            return self._register(anchor, self.parse_sequence(ln.indent))
        if _split_key(ln.text) is not None:
            return self._register(anchor, self.parse_mapping(ln.indent))
        self.pos += 1
        return self._register(anchor, Node(_unquote(ln.text), ln.no))

    def parse_sequence(self, indent: int) -> Node:
        items: List[Node] = []
        first = self.peek()
        seq = Node(items, first.no)
        while True:
            ln = self.peek()
            if ln is None or ln.indent != indent or not (ln.text == "-" or ln.text.startswith("- ")):
                break
            if ln.text == "-":
                self.pos += 1
                nxt = self.peek()
                if nxt is not None and (nxt.indent > indent or (nxt.indent == indent and (nxt.text.startswith("- ") or nxt.text == "-") and False)):
                    items.append(self.parse_node(indent))
                else:
                    items.append(Node(None, ln.no))
                continue
            rest = ln.text[1:]
            off = len(rest) - len(rest.lstrip(" "))
            rest = rest.strip()
            # rewrite the line as the item content at its virtual indent
            ln.text = rest
            ln.indent = indent + 1 + off
            items.append(self.parse_node(indent))
        return seq

    def parse_mapping(self, indent: int) -> Node:
        m: Dict[str, Node] = {}
        first = self.peek()
        node = Node(m, first.no)
        merges: List[Node] = []
        while True:
            ln = self.peek()
            if ln is None or ln.indent != indent:
                break
            if ln.text in ("---", "...") or ln.text.startswith("--- "):
                break
            kv = _split_key(ln.text)
            if kv is None:
                break
            key, rest = kv
            key_line = ln.no
            anchor, alias, rest2 = self._anchor(rest) if rest else (None, None, rest)
            if key == "<<":
                self.pos += 1
                if alias is not None:
                    merges.append(self.anchors.get(alias, Node(None, key_line)))
                elif rest2.startswith(("[",)):
                    fl, _ = _parse_flow(rest2, 0, key_line, self.anchors)
                    if isinstance(fl.value, list):
                        merges.extend(fl.value)
                elif rest2 == "":
                    nxt = self.peek()
                    if nxt is not None and nxt.indent > indent:
                        sub = self.parse_node(indent)
                        if isinstance(sub.value, list):
                            merges.extend(sub.value)
                        else:
                            merges.append(sub)
                continue
            if rest == "":
                self.pos += 1
                nxt = self.peek()
                if nxt is None:
                    m[key] = Node(None, key_line)
                elif nxt.indent > indent:
                    m[key] = self.parse_node(indent)
                elif nxt.indent == indent and (nxt.text == "-" or nxt.text.startswith("- ")):
                    m[key] = self.parse_sequence(indent)
                else:
                    m[key] = Node(None, key_line)
                continue
            if alias is not None:
                self.pos += 1
                m[key] = self.anchors.get(alias, Node(None, key_line))
                continue
            if rest2 != rest:
                if rest2 == "":
                    ln.text = key + ":"
                    # nested block after anchor: handle by re-reading
                    self.pos += 1
                    nxt = self.peek()
                    if nxt is not None and nxt.indent > indent:
                        m[key] = self._register(anchor, self.parse_node(indent))
                    elif nxt is not None and nxt.indent == indent and (nxt.text == "-" or nxt.text.startswith("- ")):
                        m[key] = self._register(anchor, self.parse_sequence(indent))
                    else:
                        m[key] = self._register(anchor, Node(None, key_line))
                    continue
                rest = rest2
            if rest.startswith(("{", "[")):
                self.pos += 1
                buf = rest
                while not _flow_balanced(buf) and self.pos < len(self.lines):
                    buf += " " + self.lines[self.pos].text
                    self.pos += 1
                val, _ = _parse_flow(buf, 0, key_line, self.anchors)
                m[key] = self._register(anchor, val)
                continue
            self.pos += 1
            # plain scalar continued on more-indented lines
            parts = [rest]
            while True:
                nxt = self.peek()
                if nxt is None or nxt.indent <= indent or nxt.text.startswith(("- ",)) or nxt.text == "-":
                    break
                if _split_key(nxt.text) is not None and not parts[0].startswith(("\"", "'")):
                    break
                parts.append(nxt.text)
                self.pos += 1
            m[key] = self._register(anchor, Node(_unquote(" ".join(parts)), key_line))
        if merges:
            merged: Dict[str, Node] = {}
            for src in merges:
                if isinstance(src.value, dict):
                    for k, v in src.value.items():
                        merged.setdefault(k, v)
            for k, v in m.items():
                merged[k] = v
            node.value = merged
        return node


def _split_key(text: str) -> Optional[Tuple[str, str]]:
    if text.startswith(("{", "[", "- ", "*")) or text == "-":
        return None
    m = _KEY_RE.match(text)
    if not m:
        return None
    if m.group(1) is not None:
        key = _unquote('"' + m.group(1) + '"')
    elif m.group(2) is not None:
        key = m.group(2).replace("''", "'")
    else:
        key = m.group(3).strip()
    return key, (m.group(4) or "").strip()


def _flow_balanced(s: str) -> bool:
    depth = 0
    q = None
    for c in s:
        if q:
            if c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
    return depth <= 0


def _parse_flow(s: str, i: int, line: int, anchors) -> Tuple[Node, int]:
    while i < len(s) and s[i] == " ":
        i += 1
    if i >= len(s):
        return Node(None, line), i
    c = s[i]
    if c == "{":
        m: Dict[str, Node] = {}
        i += 1
        while i < len(s):
            while i < len(s) and s[i] in " ,":
                i += 1
            if i >= len(s) or s[i] == "}":
                i += 1
                break
            # key
            if s[i] in "\"'":
                q = s[i]
                j = i + 1
                while j < len(s) and s[j] != q:
                    j += 1
                key = _unquote(s[i:j + 1])
                j += 1
            else:
                j = i
                while j < len(s) and s[j] not in ":,}":
                    j += 1
                key = s[i:j].strip()
            while j < len(s) and s[j] == " ":
                j += 1
            if j < len(s) and s[j] == ":":
                val, j = _parse_flow(s, j + 1, line, anchors)
            else:
                val = Node(None, line)
            m[key] = val
            i = j
        return Node(m, line), i
    if c == "[":
        items: List[Node] = []
        i += 1
        while i < len(s):
            while i < len(s) and s[i] in " ,":
                i += 1
            if i >= len(s) or s[i] == "]":
                i += 1
                break
            if s[i] not in "[{":
                j = i
                while j < len(s) and s[j] not in ",]":
                    j += 1
                seg = s[i:j]
                if ":" in seg and not seg.strip().startswith(("\"", "'")):
                    # inline mapping inside a flow sequence: "- {..}" style or "a: b"
                    sub, _ = _parse_flow("{" + seg + "}", 0, line, anchors)
                    items.append(sub)
                else:
                    items.append(Node(_unquote(seg), line))
                i = j
            else:
                val, i = _parse_flow(s, i, line, anchors)
                items.append(val)
        return Node(items, line), i
    if c == "*":
        j = i + 1
        while j < len(s) and s[j] not in ",]} ":
            j += 1
        return anchors.get(s[i + 1:j], Node(None, line)), j
    if c in "\"'":
        j = i + 1
        while j < len(s) and s[j] != c:
            j += 2 if (c == '"' and s[j] == "\\") else 1
        return Node(_unquote(s[i:j + 1]), line), j + 1
    j = i
    while j < len(s) and s[j] not in ",]}":
        j += 1
    return Node(s[i:j].strip(), line), j


def load_documents(text: str) -> List[Node]:
    return Parser(text).documents()
