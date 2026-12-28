"""Text and chapters of EPUB and FictionBook files.

This is the decoder of the DataClerk module (internal/upstream/markup.go and
books.go there) in Python: both give the same text for the same book, so that a
citation means the same in both modules. Change them together.

The text starts with what the book says about itself and its contents. Every
chapter begins with a line "## Part / Chapter".
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import zipfile
import zlib
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from posixpath import dirname, normpath, splitext
from urllib.parse import unquote

EPUB = "application/epub+zip"
FB2 = "application/x-fictionbook+xml"
MEDIA_TYPES = (EPUB, FB2)

MAX_DEPTH = 200
MAX_NODES = 5_000_000
MAX_ENTRY_BYTES = 16 << 20
MAX_BOOK_BYTES = 128 << 20
MAX_TEXT_BYTES = 16 << 20
MAX_ENTRIES = 50_000
MAX_LABEL = 300
# A chapter longer than this is cut between paragraphs: "Chapter (2)".
MAX_PAGE_CHARS = 20_000
PAGE_LABEL_CHARS = 80


class BookError(ValueError):
    """A book cannot be read in full."""


# --- markup -----------------------------------------------------------------

class Node:
    __slots__ = ("name", "text", "attrs", "children")

    def __init__(self, name: str = "", text: str = "", attrs: dict[str, str] | None = None) -> None:
        self.name, self.text, self.attrs = name, text, attrs or {}
        self.children: list[Node] = []

    def attr(self, name: str) -> str:
        """The attribute by its full name or by the name after the prefix."""
        if name in self.attrs:
            return self.attrs[name]
        return next((value for key, value in self.attrs.items() if key.partition(":")[2] == name), "")

    def child(self, name: str) -> Node | None:
        return next((node for node in self.children if node.name == name), None)

    def all(self, name: str) -> list[Node]:
        return [node for node in self.children if node.name == name]

    def find(self, fits: Callable[[Node], bool]) -> Node | None:
        for node in self.children:
            if not node.name:
                continue
            if fits(node):
                return node
            found = node.find(fits)
            if found is not None:
                return found
        return None

    def named(self, name: str) -> Node | None:
        return self.find(lambda node: node.name == name)


def _plain(node: Node | None) -> str:
    """The text inside in one line."""
    if node is None:
        return ""
    parts: list[str] = []

    def add(node: Node) -> None:
        if not node.name:
            parts.append(node.text)
        if node.name in ("br", "p"):
            parts.append(" ")
        for child in node.children:
            add(child)

    add(node)
    return _one_line(_clean("".join(parts)))


def _one_line(text: str) -> str:
    return " ".join(text.split())


# Soft hyphens and invisible characters break the search for a word.
_CLEAN = {
    **{code: None for code in (*range(32), 0x7F, 0xAD, 0x200B, 0x2060, 0xFEFF) if code not in (9, 10, 13)},
    **{code: " " for code in (0xA0, 0x202F, 0x2009)},
}


def _clean(text: str) -> str:
    return text.translate(_CLEAN)


VOID = set("br img hr meta link input col area base wbr param source track embed".split())
# A new element of these closes an open one of the same kind.
REPEATS = {"p", "li", "dt", "dd", "option"}
_TAG = re.compile(r"<(?=[!?/_A-Za-z])")
# Quoted values may hold ">".
_TAG_END = re.compile(r"""(?:[^"'>]|"[^"]*"|'[^']*')*+>""")
_DOCTYPE_TOKEN = re.compile(r"""["'\[\]>]""")
_ATTRIBUTE = re.compile(r"""([^\s=<>"'/]+)\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+)""")


def _doctype_end(text: str, start: int) -> int:
    position, subset = start + 1, 0
    while match := _DOCTYPE_TOKEN.search(text, position):
        token, position = match.group(), match.end()
        if token in "\"'":
            position = text.find(token, position) + 1
            if position == 0:
                break
        elif token == "[":
            subset += 1
        elif token == "]":
            subset -= 1
        elif subset <= 0:
            return position - 1
    end = text.find(">", start)
    return len(text) if end < 0 else end


def _tag_end(text: str, start: int) -> int:
    if text.startswith("<!", start):
        return _doctype_end(text, start)
    match = _TAG_END.match(text, start)
    if match:
        return match.end() - 1
    end = text.find(">", start)  # an open quote
    return len(text) if end < 0 else end


def _name(name: str) -> str:
    return (name.partition(":")[2] if ":" in name else name).lower()


def _attributes(tag: str) -> dict[str, str]:
    if "=" not in tag:
        return {}
    return {match.group(1).lower(): html.unescape(match.group(2).strip("\"'")) for match in _ATTRIBUTE.finditer(tag)}


def parse_markup(text: str, is_html: bool) -> Node:
    """The tree of XHTML or FictionBook. Never stops at a wrong tag: books in
    the wild are often not well formed, and what is not a tag stays text."""
    root = Node()
    stack = [root]
    count = position = 0

    def add(node: Node) -> None:
        nonlocal count
        count += 1
        if count > MAX_NODES:
            raise BookError("the book has too many elements")
        stack[-1].children.append(node)

    while position < len(text):
        match = _TAG.search(text, position)
        start = match.start() if match else len(text)
        if start > position:
            add(Node(text=html.unescape(text[position:start])))
        if not match:
            break
        if text.startswith("<!--", start):
            end = text.find("-->", start + 4)
            position = len(text) if end < 0 else end + 3
            continue
        if text.startswith("<![CDATA[", start):
            end = text.find("]]>", start + 9)
            value = text[start + 9:] if end < 0 else text[start + 9:end]
            position = len(text) if end < 0 else end + 3
            if value:
                add(Node(text=value))
            continue
        end = _tag_end(text, start)
        tag, position = text[start + 1:end], end + 1
        if tag[:1] in ("!", "?"):
            continue
        if tag.startswith("/"):
            name = _name(tag[1:].strip())
            for index in range(len(stack) - 1, 0, -1):
                if stack[index].name == name:
                    del stack[index:]
                    break
            continue
        closed = tag.endswith("/")
        if closed:
            tag = tag[:-1]
        name = re.match(r"\S*", tag).group()
        node = Node(_name(name), attrs=_attributes(tag[len(name):]))
        if is_html and node.name in REPEATS and stack[-1].name == node.name:
            stack.pop()
        add(node)
        if closed or is_html and node.name in VOID:
            continue
        if is_html and node.name in ("script", "style"):
            finish = re.compile(rf"</{node.name}[^>]*(?:>|\Z)", re.I).search(text, position)
            position = finish.end() if finish else len(text)
            continue
        if len(stack) >= MAX_DEPTH:
            raise BookError("the elements of the book are nested too deep")
        stack.append(node)
    return root


_ENCODING = re.compile(rb"""(?:encoding|charset)\s*=\s*["']?\s*([a-z0-9_:.-]+)""", re.I)
_CODECS = {
    "windows-1251": "cp1251", "cp1251": "cp1251", "win-1251": "cp1251", "x-cp1251": "cp1251",
    "koi8-r": "koi8-r", "koi8r": "koi8-r", "koi8": "koi8-r", "koi8-u": "koi8-u",
    "ibm866": "cp866", "cp866": "cp866", "866": "cp866", "dos-866": "cp866",
    "windows-1252": "cp1252", "cp1252": "cp1252", "iso-8859-1": "cp1252", "latin1": "cp1252", "iso8859-1": "cp1252",
    "iso-8859-5": "iso8859-5",
}


def decode_markup(data: bytes) -> str:
    """Text by the byte order mark or by the encoding that the file declares."""
    if data[:2] == b"\xff\xfe" or data[:2] == b"<\0":
        return data[:len(data) & ~1].decode("utf-16-le", "replace").removeprefix("\ufeff")
    if data[:2] == b"\xfe\xff" or data[:2] == b"\0<":
        return data[:len(data) & ~1].decode("utf-16-be", "replace").removeprefix("\ufeff")
    data = data.removeprefix(b"\xef\xbb\xbf")
    try:
        # Converters leave the old declaration in the file. Text in a one-byte
        # encoding is not valid UTF-8 by chance.
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    declared = _ENCODING.search(data[:1024])
    name = declared.group(1).decode("ascii").lower() if declared else "utf-8"
    if name in ("utf-8", "utf8", "us-ascii", "ascii"):
        text = data.decode("utf-8", "replace")
        broken = text.count("\ufffd") - data.count("\ufffd".encode())
        if broken > 3 and broken > len(data) // 2000:
            raise BookError("the text is not in the encoding that the file declares")
        return text
    if name not in _CODECS:
        raise BookError(f"the text encoding {name!r} is not supported")
    return data.decode(_CODECS[name], "replace")


# --- output -----------------------------------------------------------------

class Entry:
    """A line of the contents."""

    def __init__(self, title: str = "", target: tuple[str, str] | None = None, inner: list[Entry] | None = None) -> None:
        self.title, self.target, self.inner = title, target, inner or []


class Metadata:
    def __init__(self) -> None:
        self.title = ""
        self.fields: list[str] = []

    def add(self, name: str, values: list[str]) -> None:
        kept = [value for value in dict.fromkeys(_one_line(_clean(value)) for value in values) if value]
        if kept:
            self.fields.append(f"{name}: {'; '.join(kept)}")


class Writer:
    """Puts the text together, one paragraph per line."""

    def __init__(self) -> None:
        self.output: list[str] = []
        self.size = 0
        self.chapter = ""
        self.title = ""  # the last part of the chapter, while nothing follows it
        self.has_text = False

    def write(self, value: str) -> None:
        self.size += len(value.encode("utf-8", "replace"))
        if self.size > MAX_TEXT_BYTES:
            raise BookError("the text of the book exceeds 16 MiB")
        self.output.append(value)

    def seen(self, text: str) -> None:
        self.has_text = self.has_text or any(char.isalnum() for char in text)

    def header(self, metadata: Metadata, contents: list[Entry]) -> None:
        self.chapter = _one_line(metadata.title) or "Book"
        self.write(f"## {self.chapter}\n")
        for field in metadata.fields:
            self.write(field + "\n")
        if not contents:
            return
        self.write("Contents:\n")

        def lines(entries: list[Entry], indent: str) -> None:
            for entry in entries:
                if entry.title:
                    self.write(f"{indent}- {entry.title}\n")
                lines(entry.inner, indent + "  ")

        lines(contents, "")

    def begin(self, parts: list[str]) -> None:
        """Start a chapter. The parts above it are in the line, so that a
        citation names the place without a look at the contents."""
        label, long = " / ".join(parts), ""
        self.title = parts[-1]
        if len(label) > MAX_LABEL:
            label = self.title
            if len(label) > MAX_LABEL:
                long, label = label, label[:MAX_LABEL] + "…"
        self.chapter = label
        self.write(f"\n\n## {label}\n")
        if long:
            self.write(f"### {long}\n")

    def heading(self, text: str) -> None:
        text = _one_line(text)
        if not text:
            return
        if self.title and text.casefold() == self.title.casefold():
            self.title = ""
            self.seen(text)
            return
        self.line("### " + text)

    def line(self, text: str) -> None:
        if not text.strip():
            return
        for line in text.rstrip(" \t\r\n").split("\n"):
            if not line.strip():
                continue
            if line.startswith("## "):
                line = "\\" + line  # a line of the book, not a chapter
            self.seen(line)
            self.write(line + "\n")
        self.title = ""

    def result(self) -> str:
        if not self.has_text:
            raise BookError("the book has no text: its pages may be pictures")
        return "".join(self.output).strip()


SMALL_NUMBER = re.compile(r"[-+−–]?[0-9][0-9.,/]*\Z")
IMAGE_NAME = re.compile(r"\.(jpe?g|png|gif|svg|webp|bmp)\Z", re.I)


def _note_mark(text: str) -> str:
    text = text.strip("[](){} ")
    return f"[{text}]" if text else ""


def _inline_mark(node: Node) -> str | None:
    """Small characters must not join the word before: a note becomes "[1]", a
    power "10^6"."""
    if node.name == "math":
        formula = _one_line(node.attr("alttext"))
        return f" {formula} " if formula else None
    if node.name not in ("rt", "a", "sup"):
        return None
    text = _plain(node)
    if node.name == "rt":
        return f"({text})" if text else ""
    if node.name == "a":
        kind = node.attrs.get("epub:type", "") + node.attrs.get("role", "") + node.attrs.get("type", "")
        if "noteref" in kind or kind == "note" or node.child("sup") is not None and len(text) <= 5:
            return _note_mark(text)
        return None
    if node.named("a") is not None:
        return _note_mark(text)
    return "^" + text if SMALL_NUMBER.match(text) else None


def _is_table(node: Node) -> bool:
    """A frame around ordinary text has one filled cell in every row."""
    for child in node.children:
        if child.name in ("thead", "tbody", "tfoot"):
            if _is_table(child):
                return True
        elif child.name == "tr":
            if sum(item.name in ("td", "th") and bool(_plain(item)) for item in child.children) > 1:
                return True
    return False


def _table(node: Node, cell: Callable[[Node], str]) -> list[str]:
    caption: list[str] = []
    rows: list[str] = []

    def walk(node: Node) -> None:
        for child in node.children:
            if child.name == "tr":
                cells = [cell(item) for item in child.children if item.name in ("td", "th")]
                if any(cells):
                    rows.append(" | ".join(cells).rstrip(" |"))
            elif child.name in ("thead", "tbody", "tfoot"):
                walk(child)
            else:
                text = cell(child) if child.name else _one_line(child.text)
                if text:
                    caption.append(text)

    walk(node)
    return caption + rows


# --- EPUB -------------------------------------------------------------------

HTML_TYPES = ("application/xhtml+xml", "text/html", "text/x-oeb1-document", "application/x-dtbook+xml")
PROTECTED = "the book is protected against copying (DRM) and cannot be read"
# Fonts scrambled for the format's own reasons carry no text.
FONT_SCRAMBLING = ("http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC")


def _read_entry(archive: zipfile.ZipFile, entry: zipfile.ZipInfo, limit: int) -> bytes:
    if entry.flag_bits & 1:
        raise BookError("the book is protected with a password")
    try:
        with archive.open(entry) as stream:
            data = stream.read(limit + 1)
    except (OSError, EOFError, ValueError, NotImplementedError, RuntimeError, zipfile.BadZipFile, zlib.error) as exc:
        raise BookError(f"the book is damaged: {entry.filename} cannot be read") from exc
    if len(data) > limit:
        raise BookError(f"the book is too large: {entry.filename}")
    return data


def _target(base: str, link: str) -> tuple[str, str]:
    """The name of the file and the fragment that a link points to."""
    path, _, fragment = link.strip().partition("#")
    path, fragment = unquote(path), unquote(fragment)
    if not path:
        return base, fragment
    joined = path if not dirname(base) else f"{dirname(base)}/{path}"
    return normpath(joined).lstrip("/"), fragment


class Epub:
    def __init__(self, raw: bytes) -> None:
        try:
            self.archive = zipfile.ZipFile(BytesIO(raw))
        except (zipfile.BadZipFile, ValueError, OSError, NotImplementedError) as exc:
            raise BookError("the EPUB file is damaged: it is not a complete ZIP archive") from exc
        entries = self.archive.infolist()
        if len(entries) > MAX_ENTRIES:
            raise BookError("the EPUB file holds too many files")
        self.files = {entry.filename: entry for entry in entries}
        self.lower = {entry.filename.lower(): entry for entry in entries}
        self.size = 0

    def file(self, name: str) -> zipfile.ZipInfo | None:
        return self.files.get(name) or self.lower.get(name.lower())

    def markup(self, name: str, is_html: bool) -> Node:
        entry = self.file(name)
        if entry is None:
            raise BookError(f"the book is damaged: {name} is missing")
        data = _read_entry(self.archive, entry, MAX_ENTRY_BYTES)
        self.size += len(data)
        if self.size > MAX_BOOK_BYTES:
            raise BookError("the book is too large")
        return parse_markup(decode_markup(data), is_html)

    def encrypted(self) -> set[str]:
        found: set[str] = set()
        if self.file("META-INF/encryption.xml") is None:
            return found

        def walk(node: Node) -> None:
            if node.name != "encrypteddata":
                for child in node.children:
                    walk(child)
                return
            method, reference = node.named("encryptionmethod"), node.named("cipherreference")
            if reference is not None and (method is None or method.attr("algorithm") not in FONT_SCRAMBLING):
                found.add(_target("", reference.attr("uri"))[0])

        walk(self.markup("META-INF/encryption.xml", False))
        return found

    def navigation(self, name: str) -> list[Entry]:
        nav = self.markup(name, True).find(
            lambda node: node.name == "nav" and "toc " in f" {node.attrs.get('epub:type', '')} {node.attrs.get('role', '')} ")

        def entries(node: Node) -> list[Entry]:
            found = []
            for item in node.all("li"):
                inner, label = item.child("ol"), Node()
                label.children = [child for child in item.children if child.name != "ol"]
                link = label.named("a")
                target = _target(name, link.attr("href")) if link is not None and link.attr("href") else None
                found.append(Entry(_plain(label), target, entries(inner) if inner is not None else []))
            return found

        top = nav.named("ol") if nav is not None else None
        return entries(top) if top is not None else []

    def ncx(self, name: str) -> list[Entry]:
        def entries(node: Node) -> list[Entry]:
            found = []
            for point in node.all("navpoint"):
                content = point.child("content")
                target = _target(name, content.attr("src")) if content is not None and content.attr("src") else None
                found.append(Entry(_plain(point.child("navlabel")), target, entries(point)))
            return found

        top = self.markup(name, False).named("navmap")
        return entries(top) if top is not None else []


def _epub_metadata(node: Node | None) -> Metadata:
    metadata = Metadata()
    if node is None:
        return metadata
    children = list(node.children)
    if (inner := node.child("dc-metadata")) is not None:  # the oldest books
        children += inner.children
    node = Node("metadata")
    node.children = children

    def values(name: str) -> list[str]:
        return [_plain(child) for child in node.all(name)]

    def named(name: str) -> list[str]:
        found = []
        for child in node.all("meta"):
            if child.attrs.get("property") == name:
                found.append(_plain(child))
            elif child.attrs.get("name") == name:
                found.append(child.attrs.get("content", ""))
        return found

    titles = values("title")
    if titles:
        metadata.title = titles[0]
        metadata.add("Title", titles)
    metadata.add("Author", values("creator"))
    metadata.add("Contributor", values("contributor"))
    series = named("belongs-to-collection") + named("calibre:series")
    number = named("group-position") + named("calibre:series_index")
    metadata.add("Series", [f"{series[0]}, {number[0]}"] if series and number else series)
    for label, name in (("Publisher", "publisher"), ("Date", "date"), ("Language", "language"), ("Subject", "subject")):
        metadata.add(label, values(name))
    metadata.add("ISBN", [
        _plain(child).rpartition(":")[2] for child in node.all("identifier")
        if child.attr("scheme").lower() == "isbn" or "isbn" in _plain(child).lower()
    ])
    metadata.add("Rights", values("rights"))
    metadata.add("About", [_plain(parse_markup(value, True)) for value in values("description")])
    return metadata


BLOCKS = set(
    "p div section article aside header footer main figure figcaption blockquote address ul ol dl dt dd li body nav hr center "
    "caption table tbody thead tfoot tr td th details summary form fieldset pre title text h1 h2 h3 h4 h5 h6".split())
SKIPPED = {"script", "style", "head", "template", "rp", "annotation", "annotation-xml"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


def _identifiers(node: Node) -> list[str]:
    found = [node.attrs["id"]] if node.attrs.get("id") else []
    if node.name == "a" and node.attrs.get("name"):
        found.append(node.attrs["name"])
    return found


def _all_identifiers(node: Node, found: set[str]) -> set[str]:
    found.update(_identifiers(node))
    for child in node.children:
        _all_identifiers(child, found)
    return found


class HtmlReader:
    """Turns a page into lines."""

    def __init__(self, writer: Writer, places: dict[str, list[list[str]]] | None = None, headings: bool = False) -> None:
        self.writer = writer
        self.places = places if places is not None else {}  # fragments where chapters begin
        self.headings = headings  # no contents: chapters begin at headings
        self.path: list[str] = []
        self.text: list[str] = []
        self.prefix = ""
        self.lists = 0
        self.raw = False

    def flush(self) -> None:
        text = "".join(self.text)
        self.text.clear()
        if not self.raw:
            text = "\n".join(_one_line(line) for line in text.split("\0")).strip()  # line breaks inside a paragraph
        if text.strip():
            self.writer.line(self.prefix + text)
            self.prefix = ""

    def starts_chapter(self, node: Node) -> bool:
        return bool(self.places) and not self.places.keys().isdisjoint(_all_identifiers(node, set()))

    def mark_is_first(self, node: Node) -> bool:
        """The mark of a chapter comes before the first word."""
        if any(name in self.places for name in _identifiers(node)):
            return True
        for child in node.children:
            if child.name:
                return self.mark_is_first(child)
            if child.text.strip():
                return False
        return False

    def children(self, node: Node) -> None:
        for child in node.children:
            self.element(child)

    def element(self, node: Node) -> None:
        if not node.name and not node.children:
            self.text.append(_clean(node.text))
            return
        for name in _identifiers(node):
            parts = self.places.pop(name, None)
            if parts:
                self.flush()
                for part in parts:
                    self.writer.begin(part)
        if node.name in SKIPPED:
            return
        if node.name == "br":
            self.text.append("\n" if self.raw else "\0")
            return
        if node.name in ("img", "image"):
            alt = _one_line(_clean(node.attr("alt")))
            if alt and not IMAGE_NAME.search(alt):
                self.text.append(f" [Image: {alt}] ")
            return
        mark = _inline_mark(node)
        if mark is not None:
            self.text.append(mark)
            return
        if node.name in HEADINGS and (not self.starts_chapter(node) or self.mark_is_first(node)):
            self.heading(node)
            return
        if node.name in ("ul", "ol"):
            self.flush()
            self.lists += 1
            self.children(node)
            self.flush()
            self.lists -= 1
            return
        if node.name == "table" and _is_table(node) and not self.starts_chapter(node):
            self.flush()
            for row in _table(node, self.cell):
                self.writer.line(row)
            return
        if node.name == "pre":
            self.flush()
            self.raw = True
            self.children(node)
            self.flush()
            self.raw = False
            return
        block = node.name in BLOCKS
        if block:
            self.flush()
        if node.name == "li":
            self.prefix = "  " * max(0, min(self.lists, 10) - 1) + "- "
        self.children(node)
        if block:
            self.flush()
            if node.name == "li":
                self.prefix = ""

    def heading(self, node: Node) -> None:
        self.flush()
        inner = HtmlReader(self.writer, self.places)
        inner.children(node)
        text = _one_line("".join(inner.text).replace("\0", " "))
        level = int(node.name[1])
        if self.headings and level <= 2 and text:
            self.path = [*self.path[:level - 1], text]
            self.writer.begin(self.path)
            return
        self.writer.heading(text)

    @staticmethod
    def cell(node: Node) -> str:
        writer = Writer()
        inner = HtmlReader(writer)
        inner.children(node)
        inner.flush()
        return _one_line("".join(writer.output))


def _epub_text(raw: bytes) -> str:
    book = Epub(raw)
    if book.file("META-INF/container.xml") is None:
        raise BookError("the file is an archive, not an EPUB book")
    container = book.markup("META-INF/container.xml", False)
    root = container.find(lambda node: node.name == "rootfile" and node.attr("media-type") == "application/oebps-package+xml")
    root = root or container.named("rootfile")
    if root is None:
        raise BookError("the EPUB file is damaged: it does not name its package")
    package_name = root.attr("full-path").removeprefix("/")
    encrypted = book.encrypted()
    if package_name in encrypted:
        raise BookError(PROTECTED)
    package = book.markup(package_name, False)
    manifest, spine = package.named("manifest"), package.named("spine")
    if manifest is None or spine is None:
        raise BookError("the EPUB file is damaged: its package has no list of chapters")
    items: dict[str, tuple[str, str]] = {}
    order: list[tuple[str, str]] = []
    navigation = ncx = ""
    for node in manifest.all("item"):
        item = (_target(package_name, node.attr("href"))[0], node.attr("media-type").lower())
        items[node.attr("id")] = item
        order.append(item)
        if "nav" in node.attr("properties").split():
            navigation = item[0]
        if item[1] == "application/x-dtbncx+xml" and not ncx:
            ncx = item[0]
    if spine.attr("toc") in items:
        ncx = items[spine.attr("toc")][0]
    contents: list[Entry] = []
    if navigation and book.file(navigation) and navigation not in encrypted:
        contents = book.navigation(navigation)
    if not contents:
        navigation = ""
        if ncx and book.file(ncx) and ncx not in encrypted:
            contents = book.ncx(ncx)

    chapters: list[tuple[str, str]] = []
    taken = {navigation}  # its text is the list of contents
    for node in spine.all("itemref"):
        if node.attr("idref") not in items:
            raise BookError(f"the EPUB file is damaged: chapter {node.attr('idref')!r} is not in its list of files")
        item = items[node.attr("idref")]
        if item[0] not in taken:
            taken.add(item[0])
            chapters.append(item)
    for item in order:  # notes that the reading order leaves out
        if item[0] not in taken and item[1] in HTML_TYPES and book.file(item[0]):
            taken.add(item[0])
            chapters.append(item)

    writer = Writer()
    writer.header(_epub_metadata(package.named("metadata")), contents)
    places: dict[str, dict[str, list[list[str]]]] = {}  # file, fragment, chapters

    def collect(entries: list[Entry], above: list[str]) -> None:
        for entry in entries:
            parts = [*above, entry.title] if entry.title else above
            if entry.title and entry.target:
                places.setdefault(entry.target[0].lower(), {}).setdefault(entry.target[1], []).append(parts)
            collect(entry.inner, parts)

    collect(contents, [])
    for name, media_type in chapters:
        if name in encrypted:
            raise BookError(PROTECTED)
        if media_type not in HTML_TYPES and media_type != "image/svg+xml":
            if media_type.startswith("image/"):
                continue
            raise BookError(f"chapter {name} is of the unknown type {media_type!r}")
        page = book.markup(name, True)
        page = page.named("body") or page
        here = dict(places.get(name.lower(), {}))
        present = _all_identifiers(page, set())
        # The place is the file itself, or a fragment that does not exist.
        for fragment in ("", *(fragment for fragment in here if fragment and fragment not in present)):
            for parts in here.pop(fragment, []):
                writer.begin(parts)
        reader = HtmlReader(writer, here, headings=not contents)
        reader.element(page)
        reader.flush()
    return writer.result()


# --- FictionBook ------------------------------------------------------------

def _fb2_bytes(raw: bytes) -> bytes:
    """The book itself, also from a ZIP file with one book in it."""
    if not raw.startswith(b"PK\x03\x04"):
        return raw
    try:
        archive = zipfile.ZipFile(BytesIO(raw))
    except (zipfile.BadZipFile, ValueError, OSError, NotImplementedError) as exc:
        raise BookError("the book is damaged: its ZIP file cannot be read") from exc
    entries = [entry for entry in archive.infolist() if splitext(entry.filename)[1].lower() == ".fb2" and not entry.is_dir()]
    if len(entries) != 1:
        raise BookError("the ZIP file must hold exactly one .fb2 book")
    return _read_entry(archive, entries[0], MAX_BOOK_BYTES)


def _fb2_inline(node: Node) -> str:
    parts: list[str] = []

    def add(node: Node) -> None:
        if not node.name:
            parts.append(_clean(node.text))
            for child in node.children:
                add(child)
            return
        mark = _inline_mark(node)
        if mark is not None:
            parts.append(mark)
        elif node.name == "image":
            if alt := _one_line(_clean(node.attr("alt"))):
                parts.append(f" [Image: {alt}] ")
        else:
            for child in node.children:
                add(child)

    add(node)
    return _one_line("".join(parts))


def _fb2_title(node: Node | None) -> str:
    return "" if node is None else _one_line(" ".join(_fb2_inline(line) for line in node.children))


def _is_notes(body: Node) -> bool:
    return body.attrs.get("name", "").lower() in ("notes", "comments", "footnotes")


def _notes_title(body: Node) -> str:
    return _fb2_title(body.child("title")) or "Notes"


def _fb2_contents(node: Node) -> list[Entry]:
    entries: list[Entry] = []
    for section in node.all("section"):
        title, inner = _fb2_title(section.child("title")), _fb2_contents(section)
        entries += [Entry(title, inner=inner)] if title else inner
    return entries


def _text_follows(nodes: list[Node], start: int) -> bool:
    """The next element does not begin a chapter of its own."""
    for index in range(start, len(nodes)):
        node = nodes[index]
        if not node.name and not node.text.strip() or node.name == "empty-line":
            continue
        return node.name != "section" or node.child("title") is None
    return False


class Fb2Reader:
    def __init__(self, writer: Writer) -> None:
        self.writer = writer

    def blocks(self, node: Node, above: list[str]) -> None:
        """A body, a section, an epigraph, a poem or a quotation."""
        writer = self.writer
        place = writer.chapter
        for index, child in enumerate(node.children):
            if not child.name:
                writer.line(_one_line(_clean(child.text)))  # text outside of a paragraph
            elif child.name == "section":
                title = _fb2_title(child.child("title"))
                parts = [*above, title] if title else above
                if title:
                    writer.begin(parts)
                    writer.title = ""
                    writer.seen(title)
                self.blocks(child, parts)
                if writer.chapter != place and above and _text_follows(node.children, index + 1):
                    writer.begin(above)  # what follows belongs to this section again
            elif child.name == "title":
                if node.name not in ("section", "body"):
                    writer.heading(_fb2_title(child))
            elif child.name == "subtitle":
                writer.heading(_fb2_inline(child))
            elif child.name in ("epigraph", "cite", "poem", "stanza", "annotation"):
                self.blocks(child, above)
            elif child.name == "table":
                for row in _table(child, _fb2_inline):
                    writer.line(row)
            elif child.name != "empty-line":  # p, v, text-author, date, image
                writer.line(_fb2_inline(child))

    def notes(self, body: Node) -> None:
        """The notes stay together, each in one line after its number."""
        self.writer.begin([_notes_title(body)])
        self.writer.title = ""
        self.note_list(body)

    def note_list(self, node: Node) -> None:
        for child in node.children:
            if child.name == "title":
                continue
            if child.name == "section" and child.child("section") is not None:  # a group of notes
                self.writer.heading(_fb2_title(child.child("title")))
                self.note_list(child)
            elif child.name == "section":
                writer = Writer()
                Fb2Reader(writer).blocks(child, [])
                mark = _note_mark(_fb2_title(child.child("title")))
                self.writer.line(f"{mark} {_one_line(''.join(writer.output))}".strip())
            else:
                single = Node("body")
                single.children = [child]
                self.blocks(single, [])


def _fb2_metadata(node: Node | None) -> Metadata:
    metadata = Metadata()
    if node is None:
        return metadata
    title, publish = node.child("title-info") or Node(), node.child("publish-info") or Node()

    def values(node: Node, name: str) -> list[str]:
        return [_plain(child) for child in node.all(name)]

    def people(name: str) -> list[str]:
        return [
            _one_line(" ".join(_plain(person.child(part)) for part in ("first-name", "middle-name", "last-name")))
            or _plain(person.child("nickname")) for person in title.all(name)
        ]

    metadata.title = _plain(title.child("book-title"))
    metadata.add("Title", [metadata.title])
    metadata.add("Author", people("author"))
    metadata.add("Translator", people("translator"))
    series = []
    for sequence in title.all("sequence") + publish.all("sequence"):
        name, number = sequence.attr("name"), sequence.attr("number")
        series.append(f"{name}, {number}" if name and number and number != "0" else name)
    metadata.add("Series", series)
    metadata.add("Publisher", values(publish, "publisher"))
    metadata.add("City", values(publish, "city"))
    metadata.add("Year", values(publish, "year"))
    metadata.add("Date", values(title, "date"))
    metadata.add("Language", values(title, "lang"))
    metadata.add("Subject", values(title, "genre") + values(title, "keywords"))
    metadata.add("ISBN", values(publish, "isbn"))
    metadata.add("About", values(title, "annotation"))
    return metadata


def _fb2_text(raw: bytes) -> str:
    text = decode_markup(_fb2_bytes(raw))
    book = parse_markup(text, False).child("fictionbook")
    if book is None:
        raise BookError("the file is not a FictionBook in spite of its name")
    if not re.search(r"</(\w+:)?fictionbook\s*>", text[-4096:], re.I):
        raise BookError("the book is damaged: its end is missing")
    bodies = book.all("body")
    contents: list[Entry] = []
    for body in bodies:
        contents += [Entry(_notes_title(body))] if _is_notes(body) else _fb2_contents(body)
    writer = Writer()
    writer.header(_fb2_metadata(book.child("description")), contents)
    reader = Fb2Reader(writer)
    for body in bodies:
        if _is_notes(body):
            reader.notes(body)
            continue
        writer.heading(_fb2_title(body.child("title")))
        reader.blocks(body, [])
    return writer.result()


# --- pages ------------------------------------------------------------------

def book_text(raw: bytes, media_type: str) -> str:
    """The whole text, the same as DataClerk stores for this book."""
    if media_type == EPUB:
        return _epub_text(raw)
    if media_type == FB2:
        return _fb2_text(raw)
    raise BookError("unsupported book format")


def _page_label(label: str, part: int) -> str:
    """At most 80 characters. The end of the path names the place better than
    its start."""
    suffix = f" ({part})" if part > 1 else ""
    room = PAGE_LABEL_CHARS - len(suffix)
    return (label if len(label) <= room else "…" + label[len(label) - room + 1:].lstrip()) + suffix


def book_pages(raw: bytes, media_type: str) -> list[tuple[str, str]]:
    """Citable pages in reading order: a label and a text. A page is a chapter
    or a part of a long one."""
    chapters: list[tuple[str, list[str]]] = []
    for line in book_text(raw, media_type).split("\n"):
        if line.startswith("## "):
            chapters.append((line[3:], []))
        else:
            chapters[-1][1].append(line)
    pages: list[tuple[str, str]] = []
    for label, lines in chapters:
        if not any(line.strip() for line in lines):
            continue  # a part that is only a title: it is in the names of its chapters
        parts, size = [[f"## {label}"]], 0
        for line in lines:
            for start in range(0, max(len(line), 1), MAX_PAGE_CHARS):
                piece = line[start:start + MAX_PAGE_CHARS]
                if size and size + len(piece) > MAX_PAGE_CHARS:
                    parts.append([f"## {label}"])
                    size = 0
                parts[-1].append(piece)
                size += len(piece) + 1
        pages += [(_page_label(label, number), "\n".join(part).strip()) for number, part in enumerate(parts, 1)]
    return pages


def main() -> None:
    parser = argparse.ArgumentParser(description='Print the "media_type" and "pages" of a book for a pack manifest')
    parser.add_argument("book", type=Path)
    args = parser.parse_args()
    name = args.book.name.lower()
    try:
        if not name.endswith((".epub", ".fb2", ".fb2.zip", ".fbz")):
            raise BookError("the file name must end with .epub, .fb2, .fb2.zip or .fbz")
        media_type = EPUB if name.endswith(".epub") else FB2
        pages = book_pages(args.book.read_bytes(), media_type)
    except (BookError, OSError) as exc:
        print(f"invalid book: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps({"media_type": media_type, "pages": [
        {"index": index, "label": label, "ref": f"p{index}"} for index, (label, _) in enumerate(pages, 1)
    ]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
