import base64
import io
import unittest
from dataclasses import replace

from PIL import Image

from gpta import dither, markdown, pictures, reader, renderer
from gpta.blocks import Picture, PictureRef, Text, from_dict, size_of, to_dict
from gpta.renderer import Receipt, render_image, render_text


def image_bytes(size=(200, 100), colour="black", fmt="PNG", mode="RGB") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size, colour).save(buffer, fmt)
    return buffer.getvalue()


def data_url(raw: bytes, kind="png") -> str:
    return f"data:image/{kind};base64," + base64.b64encode(raw).decode()


class PictureBlockTests(unittest.TestCase):
    def test_encode_keeps_pictures_small_grey_and_upright(self):
        big = Image.new("RGBA", (2000, 1000), (255, 0, 0, 255))
        source = dither.decode_picture(dither.encode_picture(big))
        self.assertEqual((source.mode, source.size), ("L", (576, 288)))
        tall = Image.new("RGB", (600, 6000), "white")
        self.assertEqual(
            dither.decode_picture(dither.encode_picture(tall)).size, (230, 2300)
        )
        small = Image.new("RGB", (120, 80), "white")
        self.assertEqual(
            dither.decode_picture(dither.encode_picture(small)).size, (120, 80)
        )
        with self.assertRaisesRegex(ValueError, "too small"):
            dither.encode_picture(Image.new("RGB", (16, 300)))

    def test_json_roundtrip_and_size(self):
        picture = Picture(dither.encode_picture(Image.new("L", (100, 50))), "A cat")
        self.assertEqual(from_dict(to_dict(picture)), picture)
        self.assertEqual(size_of(picture), 5)
        for bad in ({"data": ""}, {"data": 5}, {"data": "x" * 2_000_001}):
            with self.subTest(bad), self.assertRaises(ValueError):
                from_dict({"kind": "picture", **bad})

    def test_renders_as_dots(self):
        black = Picture(dither.encode_picture(Image.new("L", (400, 200), 0)), "Night")
        receipt = Receipt("", (Text("Above"), black))
        image = render_image(receipt, 576)
        self.assertEqual(image.width, 576)
        # Fills the width less the margins, at its own shape, then the caption.
        self.assertGreater(image.height, 560 // 2)
        histogram = image.convert("L").histogram()
        self.assertGreater(histogram[0], 560 * 270)
        self.assertEqual(
            render_text(receipt, 32)[-2:], ["        [picture: Night]", ""]
        )

    def test_small_pictures_print_at_most_twice_their_size(self):
        source = Image.new("L", (100, 50))
        self.assertEqual(renderer.picture_width(source, 560), 200)
        self.assertEqual(renderer.picture_width(Image.new("L", (400, 50)), 560), 560)
        tall = Image.new("L", (100, 4000))
        self.assertEqual(renderer.picture_width(tall, 560), 60)  # 2400 dots tall

    def test_image_settings_apply(self):
        grey = Picture(dither.encode_picture(Image.new("L", (300, 150), 128)))
        receipt = Receipt("", (grey,))

        def black():
            return render_image(receipt, 576).convert("L").histogram()[0]

        saved = renderer.image_settings()
        try:
            renderer.set_image_settings(replace(saved, gamma=1.0))
            dark = black()
            renderer.set_image_settings(replace(saved, gamma=2.5))
            self.assertLess(black(), dark)
        finally:
            renderer.set_image_settings(saved)

    def test_unreadable_data_prints_a_placeholder(self):
        receipt = Receipt("", (Picture("bm90IGEgcGljdHVyZQ=="),))
        self.assertGreater(render_image(receipt, 576).height, 0)


class ResolveTests(unittest.TestCase):
    def setUp(self):
        pictures._fetched.items.clear()

    def test_fetches_drops_failures_and_keeps_order(self):
        calls = []

        def fetcher(url):
            calls.append(url)
            if url.endswith("bad"):
                raise reader.ReaderError("the site answered HTTP 404")
            if url.endswith("tiny"):
                return image_bytes((8, 8))
            if url.endswith("junk"):
                return b"not a picture"
            return image_bytes(fmt="JPEG")

        elements = [
            Text("one"),
            PictureRef("https://ex.com/a", "Caption"),
            PictureRef("https://ex.com/bad"),
            PictureRef("https://ex.com/tiny"),
            PictureRef("https://ex.com/junk"),
            PictureRef(data_url(image_bytes((64, 64)))),
            Text("two"),
        ]
        skipped = []
        out, stats = pictures.resolve(elements, fetcher, log=skipped.append)
        self.assertEqual(
            [type(item).__name__ for item in out],
            ["Text", "Picture", "Picture", "Text"],
        )
        self.assertEqual(out[1].caption, "Caption")
        self.assertEqual((stats.found, stats.loaded, stats.failed), (5, 2, 3))
        self.assertEqual(len(skipped), 3)
        # Fetched pictures are remembered, so a second preview is quick.
        pictures.resolve(elements[:2], fetcher)
        self.assertEqual(calls.count("https://ex.com/a"), 1)

    def test_too_many_requests_is_retried_once(self):
        from unittest.mock import patch

        answers = {"https://ex.com/busy": 1, "https://ex.com/full": 9}

        def fetcher(url):
            if answers[url]:
                answers[url] -= 1
                raise reader.ReaderError("the site answered HTTP 429", 429)
            return image_bytes()

        with patch.object(pictures, "RETRY_SECONDS", 0):
            _out, stats = pictures.resolve(
                [PictureRef("https://ex.com/busy"), PictureRef("https://ex.com/full")],
                fetcher,
            )
        self.assertEqual((stats.loaded, stats.failed), (1, 1))

    def test_slow_pictures_are_dropped_at_the_deadline(self):
        import threading

        release = threading.Event()

        def fetcher(url):
            release.wait(5)
            return image_bytes()

        try:
            out, stats = pictures.resolve(
                [PictureRef("https://ex.com/slow")], fetcher, deadline=0.2
            )
        finally:
            release.set()
        self.assertEqual((out, stats.loaded), ([], 0))

    def test_uploads(self):
        uploads = pictures.Uploads(size=2)
        key, picture = uploads.add(data_url(image_bytes()))
        self.assertEqual(uploads.get(key), picture)
        uploads.add(data_url(image_bytes()))
        uploads.add(data_url(image_bytes()))
        with self.assertRaisesRegex(pictures.PictureError, "no longer loaded"):
            uploads.get(key)
        for bad in ("", "data:image/png;base64,!!!", data_url(b"text")):
            with self.subTest(bad), self.assertRaises(pictures.PictureError):
                uploads.add(bad)


class SourceTests(unittest.TestCase):
    PAGE = """<html><body><article><h1>Post</h1>
    <p>An opening paragraph that is long enough to be the article's text.</p>
    <figure><img src="data:image/gif;base64,R0lGOD" data-src="/a.jpg" width="600">
      <figcaption>The <b>first</b> picture</figcaption></figure>
    <p><a href="/big.jpg"><img srcset="s.jpg 400w, https://cdn.ex/c,w_900/m.jpg 900w,
      l.jpg 2000w" src="s.jpg"></a></p>
    <p>Inline <img src="/icon.png" width="16" height="16"> icon and
      <img src="/logo.svg"> logo stay out.</p>
    </article></body></html>"""

    def test_reader_keeps_pictures_when_asked(self):
        body = reader.extract(self.PAGE, "https://ex.com/p/1", pictures=True).body
        refs = [block for block in body if isinstance(block, PictureRef)]
        self.assertEqual(
            refs,
            [
                PictureRef("https://ex.com/a.jpg", "The first picture"),
                PictureRef("https://cdn.ex/c,w_900/m.jpg"),
            ],
        )
        plain = reader.extract(self.PAGE, "https://ex.com/p/1").body
        self.assertFalse(any(isinstance(block, PictureRef) for block in plain))
        # The figure, the linked picture and the logo; not the 16 px icon.
        self.assertEqual(reader.extract(self.PAGE, "https://ex.com/p/1").media, 3)

    def test_reader_limits_pictures(self):
        many = "".join(f'<p><img src="/{n}.jpg"></p>' for n in range(50))
        html = f"<article><p>{'Some words here. ' * 5}</p>{many}</article>"
        body = reader.extract(html, "https://ex.com/", pictures=True).body
        refs = [block for block in body if isinstance(block, PictureRef)]
        self.assertEqual(len(refs), reader.MAX_PICTURES)

    def test_markdown_image_lines(self):
        text = (
            "Intro\n"
            '![cat](https://ex.com/cat.jpg "My cat")\n'
            "[![dog](https://ex.com/dog.png)](https://ex.com)\n"
            "inline ![bird](https://ex.com/b.png) here\n"
            "![local](cat.jpg)\n"
        )
        blocks = markdown.to_blocks(text, pictures=True)
        self.assertEqual(
            blocks[1:3],
            [
                PictureRef("https://ex.com/cat.jpg", "My cat"),
                PictureRef("https://ex.com/dog.png"),
            ],
        )
        self.assertEqual(blocks[3].text, "inline bird here local")
        self.assertFalse(
            any(isinstance(b, PictureRef) for b in markdown.to_blocks(text))
        )


class ModuleReaderTests(unittest.TestCase):
    def test_ctx_reader_fetches_pictures_only_when_asked(self):
        from types import SimpleNamespace

        from gpta.runner import PageReader

        pictures._fetched.items.clear()
        html = (
            "<article><p>A paragraph long enough to be the article's text.</p>"
            '<figure><img src="/a.png"><figcaption>Cap</figcaption></figure>'
            "</article>"
        )
        fetched = []
        runner = SimpleNamespace(
            page_fetcher=lambda url: reader.Page(url, html),
            picture_fetcher=lambda url: fetched.append(url) or image_bytes(),
        )
        page = PageReader(runner)
        plain = page.read("https://ex.com/post")
        self.assertFalse(any(isinstance(b, Picture) for b in plain.blocks))
        self.assertEqual(fetched, [])
        with_pictures = page.article("https://ex.com/post", pictures=True)
        self.assertEqual(
            [b.caption for b in with_pictures if isinstance(b, Picture)], ["Cap"]
        )
        self.assertEqual(fetched, ["https://ex.com/a.png"])
        self.assertEqual(plain.media, page.read("https://ex.com/post").media)


if __name__ == "__main__":
    unittest.main()
