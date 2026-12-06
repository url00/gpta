import unittest
from dataclasses import replace
from datetime import UTC, datetime

from PIL import Image

from gpta import dither, imagetest

ALL = list(dither.ALGORITHMS)
SPREAD = [name for name in ALL if name != "threshold"]
PLAIN = dither.Settings(auto_levels=False, sharpen=0, gamma=1.0)


def black_share(image: Image.Image) -> float:
    histogram = image.convert("L").histogram()
    return histogram[0] / (image.width * image.height)


def grey(level: int, size=(240, 120)) -> Image.Image:
    return Image.new("RGB", size, (level, level, level))


class DitherTests(unittest.TestCase):
    def test_every_algorithm_makes_a_1_bit_picture_of_the_width(self):
        source = Image.linear_gradient("L").resize((400, 300))
        for algorithm in ALL:
            with self.subTest(algorithm):
                out = dither.dither(source, 200, dither.Settings(algorithm=algorithm))
                self.assertEqual((out.mode, out.size), ("1", (200, 150)))

    def test_black_and_white_stay_solid(self):
        for algorithm in ALL:
            with self.subTest(algorithm):
                settings = replace(PLAIN, algorithm=algorithm)
                self.assertEqual(black_share(dither.dither(grey(0), 240, settings)), 1)
                self.assertEqual(
                    black_share(dither.dither(grey(255), 240, settings)), 0
                )

    def test_dots_follow_reflected_light(self):
        # Encoded grey 188 reflects half the light, so at gamma 1 half the
        # dots burn; grey 128 reflects about 22%, so about 78% burn.
        for algorithm in SPREAD:
            with self.subTest(algorithm):
                settings = replace(PLAIN, algorithm=algorithm)
                half = black_share(dither.dither(grey(188), 240, settings))
                dark = black_share(dither.dither(grey(128), 240, settings))
                # Atkinson drops a quarter of the error, so it drifts most.
                slack = 0.08 if algorithm == "atkinson" else 0.035
                self.assertAlmostEqual(half, 0.5, delta=slack)
                self.assertAlmostEqual(dark, 0.78, delta=slack)

    def test_gamma_lightens_and_tone_controls_move_the_right_way(self):
        def share(**changes):
            settings = replace(PLAIN, algorithm="bayer", **changes)
            return black_share(dither.dither(grey(128), 240, settings))

        base = share()
        self.assertLess(share(gamma=1.8), base)
        self.assertLess(share(brightness=40), base)
        self.assertGreater(share(brightness=-40), base)
        self.assertGreater(share(gamma=0.6), base)

    def test_halftone_tiles_give_one_shade_per_dot(self):
        for cell, angle in ((4, 45), (3, 0), (6, 45)):
            tile = dither._halftone_tile(cell, angle)
            cells = tile.width * tile.height
            self.assertEqual(cells + 1, dither.screen_levels(cell, angle))
            # Large cells have more steps than 8-bit grey can tell apart in
            # the highlights; a few neighbouring thresholds may coincide.
            self.assertGreaterEqual(len(set(tile.tobytes())), cells * 0.95)
            if cells <= 64:
                self.assertEqual(len(set(tile.tobytes())), cells)
        self.assertEqual(round(dither.screen_lpi(4, 45)), 36)
        self.assertEqual(len(set(dither._bayer_tile(8).tobytes())), 64)

    def test_halftone_dots_cluster(self):
        # At 10% black, every burnt dot of a halftone touches another one.
        out = dither.dither(grey(235), 96, replace(PLAIN, algorithm="halftone"))
        px = out.load()
        lonely = 0
        for y in range(1, out.height - 1):
            for x in range(1, out.width - 1):
                if px[x, y] == 0 and all(
                    px[x + dx, y + dy] for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))
                ):
                    lonely += 1
        self.assertEqual(lonely, 0)

    def test_transparency_prints_as_paper(self):
        clear = Image.new("RGBA", (50, 50), (0, 0, 0, 0))
        self.assertEqual(black_share(dither.dither(clear, 50, PLAIN)), 0)
        solid = Image.new("LA", (50, 50), (0, 255))
        self.assertEqual(black_share(dither.dither(solid, 50, PLAIN)), 1)
        palette = Image.new("P", (50, 50), 0)
        palette.info["transparency"] = 0
        self.assertEqual(black_share(dither.dither(palette, 50, PLAIN)), 0)

    def test_colour_turns_grey_by_lightness(self):
        settings = replace(PLAIN, algorithm="floyd_steinberg")
        yellow = black_share(
            dither.dither(Image.new("RGB", (120, 60), "yellow"), 120, settings)
        )
        blue = black_share(
            dither.dither(Image.new("RGB", (120, 60), "blue"), 120, settings)
        )
        self.assertLess(yellow, 0.3)  # luma 89%: reflects 76% of the light
        self.assertGreater(blue, 0.95)

    def test_huge_pictures_are_refused(self):
        with self.assertRaises(ValueError):
            dither.dither(Image.new("1", (8000, 6000)), 100)

    def test_describe(self):
        rows = dict(dither.describe(dither.Settings()))
        self.assertEqual(rows["Dithering"], "Halftone dots")
        self.assertIn("36 lpi", rows["Screen"])
        rows = dict(dither.describe(dither.Settings(algorithm="atkinson")))
        self.assertEqual(rows["Diffusion"], "100%, serpentine")


class ImageTestPageTests(unittest.TestCase):
    NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)

    def test_pages(self):
        chart = imagetest.page("chart", dither.Settings(), 576, self.NOW)
        compare = imagetest.page("compare", dither.Settings(), 384, self.NOW)
        self.assertEqual((chart.mode, chart.width), ("1", 576))
        self.assertEqual(compare.width, 384)
        self.assertGreater(compare.height, chart.height)
        with self.assertRaises(imagetest.ImageTestError):
            imagetest.page("poster", dither.Settings(), 576, self.NOW)

    def test_uploads(self):
        import base64
        import io

        buffer = io.BytesIO()
        Image.new("RGB", (100, 50), "red").save(buffer, "PNG")
        data = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
        page = imagetest.page("upload", dither.Settings(), 576, self.NOW, data)
        self.assertEqual(page.width, 576)
        for bad, message in (
            (None, "choose a picture"),
            ("data:image/png;base64,bm90IGFuIGltYWdl", "not a picture"),
            ("!!!", "not a picture"),
            ("A" * (imagetest.MAX_UPLOAD_BYTES * 2), "too large"),
        ):
            with (
                self.subTest(message),
                self.assertRaisesRegex(imagetest.ImageTestError, message),
            ):
                imagetest.decode_upload(bad)


if __name__ == "__main__":
    unittest.main()
