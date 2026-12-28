from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fieldguide import books
from fieldguide.books import EPUB, FB2, BookError, book_pages, book_text
from fieldguide.ingest import IngestError, build_index
from fieldguide.search import search_index
from fieldguide.store import PackStore
from test_multiformat_ingest import BOOKS, FIXTURE, add_book

PACKAGE = (
    '<opf:package xmlns:opf="x"><opf:metadata><dc:title>T</dc:title></opf:metadata><opf:manifest>'
    '<opf:item id="c" href="a%20b.html" media-type="application/xhtml+xml"/><opf:item id="x" href="t.ncx" media-type="application/x-dtbncx+xml"/>'
    '</opf:manifest><opf:spine toc="x"><opf:itemref idref="c"/></opf:spine></opf:package>')
CONTAINER = ('<container><rootfiles><rootfile full-path="a.pdf" media-type="application/pdf"/>'
             '<rootfile full-path="O/p.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
NCX = {"O/t.ncx": (
    '<ncx><navMap><navPoint><navLabel><text>One</text></navLabel><content src="a%20b.html#p1"/>'
    '<navPoint><navLabel><text>Two</text></navLabel><content src="a%20b.html#p2"/></navPoint></navPoint>'
    '<navPoint><navLabel><text>Lost</text></navLabel><content src="a%20b.html#nowhere"/></navPoint></navMap></ncx>')}
ENCRYPTION = ('<encryption><EncryptedData><EncryptionMethod Algorithm="{}"/><CipherData>'
              '<CipherReference URI="O/a%20b.html"/></CipherData></EncryptedData></encryption>')


def archive(files: dict[str, str | bytes]) -> bytes:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as target:
        for name, data in files.items():
            target.writestr(name, data)
    return raw.getvalue()


def epub(body: str, more: dict[str, str] | None = None) -> bytes:
    return archive({"META-INF/container.xml": CONTAINER, "O/p.opf": PACKAGE, "O/a b.html": body, **(more or {})})


def fb2(body: str, encoding: str = "utf-8") -> str:
    return f'<?xml version="1.0" encoding="{encoding}"?><FictionBook><body>{body}</body></FictionBook>'


class BookDecoderTests(unittest.TestCase):
    def test_text_is_the_same_as_in_dataclerk(self) -> None:
        # The .txt files were written by the decoder of DataClerk.
        for name, media_type, expected in (
            ("handbook.epub", EPUB, "handbook.txt"), ("camp.fb2", FB2, "camp.txt"), ("camp-packed.fb2.zip", FB2, "camp.txt"),
        ):
            with self.subTest(name):
                self.assertEqual(book_text((BOOKS / name).read_bytes(), media_type), (BOOKS / expected).read_text(encoding="utf-8"))

    def test_pages_are_chapters(self) -> None:
        pages = book_pages((BOOKS / "camp.fb2").read_bytes(), FB2)
        self.assertEqual([label for label, _ in pages],
                         ["Зимний лагерь", "Глава 1 Место", "Глава 1 Место / Печь", "Глава 2", "Примечания"])
        self.assertEqual(pages[2][1], "## Глава 1 Место / Печь\nДрова сушат у печи.\nОгонь горит,\nи снег не страшен.")

    def test_long_chapters_and_labels(self) -> None:
        part, chapter = "Очень длинное название части " * 3, "Глава с именем"
        paragraph = "слово " * 1500
        raw = fb2(f"<section><title><p>{part}</p></title><section><title><p>{chapter}</p></title>"
                  f"<p>{paragraph}</p><p>{paragraph}</p><p>{paragraph}</p><p>{'ы' * 45_000}</p></section></section>").encode()
        pages = book_pages(raw, FB2)[1:]
        self.assertEqual(len(pages), 5)
        self.assertTrue(all(len(label) <= 80 and label.startswith("…") for label, _ in pages))
        self.assertTrue(pages[0][0].endswith(f"/ {chapter}"))
        self.assertTrue(pages[1][0].endswith(f"/ {chapter} (2)"))
        text = "".join(text for _, text in pages)
        self.assertEqual((text.count("слово"), text.count("ы")), (4500, 45_000))

    def test_epub_of_many_kinds(self) -> None:
        for name, body, more, expected in (
            ("headings make chapters", "<body><h1>A</h1><p>x<p>y &amp; z &lt; 1<h2>B</h2>t<h1>C</h1>u</body>", None,
             "## A\nx\ny & z < 1\n\n\n## A / B\nt\n\n\n## C\nu"),
            ("NCX with fragments", '<body><p id="p1">one</p><div><h3><a id="p2"></a>two</h3><p>end 2 < 3</p></div></body>', NCX,
             "## Lost\n\n\n## One\none\n\n\n## One / Two\nend 2 < 3"),
            ("mark after the words", '<body><h3>before<a id="p2"/>after</h3></body>', NCX, "## One\n\n\n## Lost\nbefore\n\n\n## One / Two\nafter"),
            ("frame and table", "<body><h1>A</h1><table><tr><td><p>a</p><p>b</p></td></tr></table>"
             "<table>note<caption>C</caption><tbody><tr><td>1</td><td></td><td>3</td></tr></tbody></table></body>", None,
             "## A\na\nb\nnote\nC\n1 |  | 3"),
            ("small characters", '<body><h1>A</h1><p>10<sup>6</sup> a<sup>x</sup> H<sub>2</sub>O<sup><a href="#n">[2]</a></sup> '
             '<ruby>漢<rp>(</rp><rt>kan</rt></ruby> <math alttext="x=1"><mi>x</mi></math><img alt="Схема"/><img alt="a.png"/></p></body>', None,
             "## A\n10^6 ax H2O[2] 漢(kan) x=1 [Image: Схема]"),
            ("preformatted text", "<body><h1>A</h1><pre>## a\n  b<br/>c</pre></body>", None, "## A\n\\## a\n  b\nc"),
        ):
            with self.subTest(name):
                self.assertEqual(book_text(epub(body, more), EPUB).split("\n\n\n", 1)[1], expected)
        seen = book_text(epub('<head><title/><script src="a"/></head><body><!-- <p>no</p> --><script>if (a<b) {"</p>"}</script>'
                              '<p title="a>b">seen<![CDATA[ <raw>]]></p></body>'), EPUB)
        self.assertEqual(seen, "## T\nTitle: T\nseen <raw>")
        long = ("слово " * 80).strip()
        self.assertIn(f"…\n### {long}\nx", book_text(epub(f"<body><h1>{long}</h1><p>x</p></body>"), EPUB))

    def test_epub_metadata(self) -> None:
        package = PACKAGE.replace("<dc:title>T</dc:title>", (
            '<dc-metadata><dc:title>Книга</dc:title><dc:creator>Автор</dc:creator></dc-metadata><meta name="calibre:series" content="Ряд"/>'
            '<meta name="calibre:series_index" content="3"/><meta property="other">z</meta><dc:identifier opf:scheme="ISBN">978-5</dc:identifier>'
            '<dc:identifier>uuid</dc:identifier><dc:description>&lt;p&gt;О &lt;b&gt;книге&lt;/b&gt;&lt;/p&gt;</dc:description>'))
        text = book_text(epub("<body><p>x</p></body>", {"O/p.opf": package}), EPUB)
        self.assertEqual(text, "## Книга\nTitle: Книга\nAuthor: Автор\nSeries: Ряд, 3\nISBN: 978-5\nAbout: О книге\nx")

    def test_encodings(self) -> None:
        for encoding, raw in {
            "utf-16": b"\xff\xfe" + fb2("<p>Мир</p>").encode("utf-16-le"),
            "utf-16 big-endian": b"\xfe\xff" + fb2("<p>Мир</p>").encode("utf-16-be"),
            "utf-8 with a mark": b"\xef\xbb\xbf" + fb2("<p>Мир</p>").encode(),
            "koi8-r": fb2("<p>Мир</p>", "KOI8-R").encode("koi8-r"),
            "windows-1251": fb2("<p>Мир</p>", "Windows-1251").encode("cp1251"),
            "a wrong old declaration": fb2("<p>Мир</p>", "windows-1251").encode(),
        }.items():
            with self.subTest(encoding):
                self.assertEqual(book_text(raw, FB2), "## Book\nМир")
        spoiled = fb2("<p>Мир" + "x" * 100 + "</p>").encode().replace("М".encode(), b"\xff")
        self.assertIn("\ufffdир", book_text(spoiled, FB2))

    def test_fb2_of_many_kinds(self) -> None:
        text = book_text(fb2(
            "<section><title><p>A</p></title><section><title><p>B</p></title><epigraph><p>e</p><text-author>F</text-author></epigraph>"
            '<subtitle>s</subtitle><image alt="Карта"/><table><tr><td>1</td><td>2</td></tr></table><poem><title><p>t</p></title></poem></section>'
            "<empty-line/><section><p>a</p></section></section>").encode(), FB2)
        self.assertTrue(text.endswith("## A / B\ne\nF\n### s\n[Image: Карта]\n1 | 2\n### t\n\n\n## A\na"), text)
        notes = book_text((fb2("<p>x</p>").replace("</FictionBook>", (
            '<body name="notes"><p>intro</p><section><title><p>G</p></title><section><title><p>1</p></title><p>n</p></section></section></body>'
            "</FictionBook>"))).encode(), FB2)
        self.assertTrue(notes.endswith("## Notes\nintro\n### G\n[1] n"), notes)

    def test_refusals(self) -> None:
        protected = ENCRYPTION.format("http://www.w3.org/2001/04/xmlenc#aes128-cbc")
        broken_zip = bytearray(epub("<p>text</p>" * 50))
        broken_zip[broken_zip.index(b"O/a b.html") + 12] ^= 0xFF
        locked = epub("<p>x</p>")
        position = locked.rindex(b"PK\x01\x02")  # the last central entry is the chapter
        locked = locked[:position + 8] + b"\x01" + locked[position + 9:]
        svg = PACKAGE.replace('href="a%20b.html" media-type="application/xhtml+xml"', 'href="a%20b.html" media-type="{}"')
        for name, raw, media_type, message in (
            ("not a ZIP", b"x", EPUB, "not a complete ZIP"),
            ("another ZIP", archive({"a.txt": "x"}), EPUB, "not an EPUB"),
            ("no package", archive({"META-INF/container.xml": "<container/>"}), EPUB, "does not name its package"),
            ("package is missing", archive({"META-INF/container.xml": CONTAINER}), EPUB, "p.opf is missing"),
            ("no spine", epub("", {"O/p.opf": "<package><manifest/></package>"}), EPUB, "no list of chapters"),
            ("unknown chapter", epub("", {"O/p.opf": PACKAGE.replace('idref="c"', 'idref="z"')}), EPUB, "not in its list"),
            ("unknown type", epub("", {"O/p.opf": svg.format("application/pdf")}), EPUB, "unknown type"),
            ("only pictures", epub("", {"O/p.opf": svg.format("image/png")}), EPUB, "pages may be pictures"),
            ("DRM", epub("<p>x</p>", {"META-INF/encryption.xml": protected}), EPUB, "DRM"),
            ("DRM on the package", epub("<p>x</p>", {"META-INF/encryption.xml": protected.replace("a%20b.html", "p.opf")}), EPUB, "DRM"),
            ("password", locked, EPUB, "password"),
            ("damaged chapter", bytes(broken_zip), EPUB, "cannot be read"),
            ("deep nesting", epub("<div>" * 500), EPUB, "nested too deep"),
            ("no text", epub('<img alt="1.jpg"/>'), EPUB, "pages may be pictures"),
            ("cut off", fb2("<p>x</p>").encode()[:70], FB2, "end is missing"),
            ("another XML", b"<html>x</html>", FB2, "not a FictionBook"),
            ("wrong encoding", fb2("<p>" + "Мир " * 50 + "</p>").encode("cp1251"), FB2, "not in the encoding"),
            ("unknown encoding", fb2("<p>Мир</p>", "x-other").encode("cp1251"), FB2, "not supported"),
            ("several books", archive({"1.fb2": "x", "2.fb2": "y"}), FB2, "exactly one"),
            ("cut ZIP", archive({"1.fb2": "x"})[:-10], FB2, "cannot be read"),
            ("another format", b"x", "text/plain", "unsupported"),
        ):
            with self.subTest(name), self.assertRaisesRegex(BookError, message):
                book_text(raw, media_type)
        self.assertIn("x", book_text(epub("<p>x</p>", {"META-INF/encryption.xml": ENCRYPTION.format("http://www.idpf.org/2008/embedding")}), EPUB))
        for limit, value in (("MAX_NODES", 5), ("MAX_ENTRY_BYTES", 5), ("MAX_BOOK_BYTES", 300), ("MAX_TEXT_BYTES", 5), ("MAX_ENTRIES", 1)):
            with self.subTest(limit), mock.patch.object(books, limit, value), self.assertRaises(BookError):
                book_text(epub("<p>text</p>"), EPUB)

    def test_hostile_markup_ends_quickly(self) -> None:
        for piece, count in (("<", 200_000), ('<a "', 50_000), ("<!DOCTYPE [", 20_000), ("<table><tr><td>", 60), ("<table><tr><td>x</td><td>", 60), ("<li>", 100_000)):
            with self.subTest(piece), contextlib.suppress(BookError):
                book_text(epub(piece * count), EPUB)
                book_text(fb2(piece * count).encode(), FB2)


class BookPackTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        shutil.copytree(FIXTURE, self.source)
        self.manifest = json.loads((self.source / "manifest.json").read_text(encoding="utf-8"))
        self.store = PackStore(self.root / "store")
        self.index = self.root / "pages.jsonl"

    def build(self) -> str:
        (self.source / "manifest.json").write_text(json.dumps(self.manifest, ensure_ascii=False), encoding="utf-8")
        self.store.install_and_activate(self.source)
        return build_index(self.store, "synthetic-pack", self.index)[1]

    def test_citation_names_the_chapter(self) -> None:
        add_book(self.source, self.manifest, "camp-packed.fb2.zip", (BOOKS / "camp-packed.fb2.zip").read_bytes(), FB2)
        add_book(self.source, self.manifest, "handbook.epub", (BOOKS / "handbook.epub").read_bytes(), EPUB)
        digest = self.build()
        for query, citation, label in (
            ("картридж", "handbook.epub#p3", "Часть первая. Сборы / Вода"), ("дрова", "camp-packed.fb2.zip#p3", "Глава 1 Место / Печь"),
        ):
            found = search_index(self.store, "synthetic-pack", self.index, digest, query, region="ZZ-TEST", risk="reference")
            self.assertEqual([(hit.citation_id, hit.page_label) for hit in found.citations],
                             [(f"synthetic-pack@0.1.0:content/{citation}", label)])

    def test_manifest_must_describe_the_book(self) -> None:
        for change, message in (
            (lambda pages: pages.pop(), "has 4 pages, the manifest declares 3"),
            (lambda pages: pages[1].update(label="Глава 9"), "p2 is 'Часть первая. Сборы'"),
        ):
            with self.subTest(message):
                self.setUp()
                add_book(self.source, self.manifest, "handbook.epub", (BOOKS / "handbook.epub").read_bytes(), EPUB)
                change(self.manifest["files"][-1]["pages"])
                with self.assertRaisesRegex(IngestError, message):
                    self.build()
                self.assertFalse(self.index.exists())

    def test_damaged_book_is_refused(self) -> None:
        raw = (BOOKS / "camp.fb2").read_bytes()
        add_book(self.source, self.manifest, "camp.fb2", raw, FB2)
        cut = raw[:-20]
        (self.source / "content" / "camp.fb2").write_bytes(cut)
        self.manifest["files"][-1].update(bytes=len(cut), sha256=hashlib.sha256(cut).hexdigest())
        with self.assertRaisesRegex(IngestError, "end is missing"):
            self.build()


class BookCommandTests(unittest.TestCase):
    def run_main(self, path: Path) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch("sys.argv", ["books", str(path)]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                books.main()
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_prints_pages_for_the_manifest(self) -> None:
        code, out, _ = self.run_main(BOOKS / "camp-packed.fb2.zip")
        entry = json.loads(out)
        self.assertEqual((code, entry["media_type"], entry["pages"][1]), (0, FB2, {"index": 2, "label": "Глава 1 Место", "ref": "p2"}))

    def test_says_what_is_wrong(self) -> None:
        code, out, err = self.run_main(BOOKS / "camp.txt")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("must end with .epub", err)


if __name__ == "__main__":
    unittest.main()
