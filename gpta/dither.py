"""Turn any picture into dots the thermal printer can print.

A thermal printer has two shades, burnt and not, at 203 dots per inch.
:func:`dither` takes an image in any mode (colour, grey, with or without
transparency) and returns a 1-bit image ``width`` dots wide, in this order:

1. Transparency is flattened onto white paper.
2. The picture is resized to its final size in dots *before* dithering, so
   every printed dot is placed on purpose.
3. Colour becomes grey (luma, ITU-R 601 weights), the way the eye ranks
   colours by lightness.
4. Tone: optional auto levels, then brightness, contrast and gamma, then
   optional sharpening (dithering softens edges; a little unsharp mask
   brings them back).
5. One of the :data:`ALGORITHMS` places the dots, in linear light: half
   the dots burnt reflects half the light, so the dots are counted against
   the light each grey reflects, not its encoded value (which would print
   midtones too light). The conversion is folded into the thresholds and
   the error-diffusion table, so no shadow detail is lost to rounding.

Gamma 1 burns exactly the share of dots each shade asks for. Thermal dots
spread a little as they burn (dot gain), so such a print comes out darker
than the preview, and a halftone's few shades crush the deepest shadows to
black. Gamma above 1 lightens the midtones and shadows to make up for both;
the default, 1.8, is a starting point, to be tuned with the test chart on
the actual printer and paper.

Ordered methods (``bayer``, ``halftone``, ``threshold``) run in Pillow's C
code. Error diffusion runs in Python: about a second for a full-width
picture, so callers should not dither large images on a request path that
must be quick.
"""

from __future__ import annotations

import base64
import binascii
import io
import math
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from PIL import Image, ImageChops, ImageFilter, ImageOps

#: Dither methods, in the order the console lists them.
ALGORITHMS: dict[str, str] = {
    "halftone": "Halftone dots",
    "bayer": "Ordered (Bayer 8x8)",
    "floyd_steinberg": "Floyd-Steinberg",
    "atkinson": "Atkinson",
    "stucki": "Stucki",
    "threshold": "Threshold (no dither)",
}

# Error-diffusion kernels: (dx, dy, weight) and the divisor. Atkinson
# passes on only 6/8 of the error, which keeps highlights and shadows clean
# at the cost of some tone in them.
KERNELS: dict[str, tuple[tuple[tuple[int, int, int], ...], int]] = {
    "floyd_steinberg": (((1, 0, 7), (-1, 1, 3), (0, 1, 5), (1, 1, 1)), 16),
    "atkinson": (
        ((1, 0, 1), (2, 0, 1), (-1, 1, 1), (0, 1, 1), (1, 1, 1), (0, 2, 1)),
        8,
    ),
    "stucki": (
        (
            (1, 0, 8), (2, 0, 4),
            (-2, 1, 2), (-1, 1, 4), (0, 1, 8), (1, 1, 4), (2, 1, 2),
            (-2, 2, 1), (-1, 2, 2), (0, 2, 4), (1, 2, 2), (2, 2, 1),
        ),
        42,
    ),
}  # fmt: skip

#: The settings :func:`dither` takes, as a config schema (see
#: ``gpta/config.py``). ``float`` fields accept integers too.
SETTINGS_SCHEMA: dict[str, dict[str, Any]] = {
    "algorithm": {
        "type": "select",
        "label": "Dithering",
        "choices": [{"value": key, "label": name} for key, name in ALGORITHMS.items()],
    },
    "auto_levels": {"type": "bool", "label": "Auto levels"},
    "brightness": {"type": "int", "label": "Brightness", "min": -100, "max": 100},
    "contrast": {"type": "int", "label": "Contrast", "min": -100, "max": 100},
    "gamma": {"type": "float", "label": "Gamma", "min": 0.3, "max": 3.0},
    "sharpen": {"type": "int", "label": "Sharpen (%)", "min": 0, "max": 300},
    "halftone_cell": {"type": "int", "label": "Dot cell (dots)", "min": 3, "max": 12},
    "halftone_angle": {
        "type": "select",
        "label": "Screen angle",
        "choices": [{"value": 45, "label": "45°"}, {"value": 0, "label": "0°"}],
    },
    "serpentine": {"type": "bool", "label": "Serpentine scan"},
    "diffusion": {"type": "int", "label": "Diffusion (%)", "min": 0, "max": 100},
    "threshold": {"type": "int", "label": "Threshold", "min": 1, "max": 254},
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "algorithm": "halftone",
    "auto_levels": True,
    "brightness": 0,
    "contrast": 0,
    "gamma": 1.8,
    "sharpen": 50,
    "halftone_cell": 4,
    "halftone_angle": 45,
    "serpentine": True,
    "diffusion": 100,
    "threshold": 128,
}

#: Pictures larger than this are refused before decoding them in full.
MAX_SOURCE_PIXELS = 40_000_000

DOTS_PER_INCH = 203


@dataclass(frozen=True)
class Settings:
    algorithm: str = "halftone"
    auto_levels: bool = True
    brightness: int = 0
    contrast: int = 0
    gamma: float = 1.8
    sharpen: int = 50
    halftone_cell: int = 4
    halftone_angle: int = 45
    serpentine: bool = True
    diffusion: int = 100
    threshold: int = 128

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Settings:
        """Settings from an already validated config section."""
        return cls(**{key: data[key] for key in DEFAULT_SETTINGS if key in data})


def screen_lpi(cell: int, angle: int) -> float:
    """Lines per inch of a halftone screen with ``cell``-dot cells."""
    spacing = cell * math.sqrt(2) if angle == 45 else cell
    return DOTS_PER_INCH / spacing


def screen_levels(cell: int, angle: int) -> int:
    """How many shades a halftone screen can show, white included. A 45°
    tile holds two dots that grow in turn, so it has twice the steps of
    either dot."""
    return (4 * cell * cell if angle == 45 else cell * cell) + 1


# -- preparing the grey image -------------------------------------------
def flatten(image: Image.Image) -> Image.Image:
    """``image`` as RGB, with any transparency composited onto white."""
    if image.mode == "P" and "transparency" in image.info:
        image = image.convert("RGBA")
    if "A" in image.getbands() or "a" in image.getbands():
        rgba = image.convert("RGBA")
        paper = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(paper, rgba).convert("RGB")
    if image.mode == "1":
        return image.convert("L").convert("RGB")
    if image.mode in ("I", "I;16", "I;16B", "I;16L", "F"):
        return ImageOps.autocontrast(image.convert("F").convert("L")).convert("RGB")
    return image.convert("RGB")


def resize(image: Image.Image, width: int) -> Image.Image:
    """``image`` scaled to ``width`` dots, keeping its shape."""
    width = max(1, int(width))
    height = max(1, round(image.height * width / image.width))
    if (width, height) == image.size:
        return image
    # Pillow's reduce() makes very large downscales fast and still sharp.
    factor = min(image.width // (2 * width), image.height // (2 * height))
    if factor >= 2:
        image = image.reduce(factor)
    return image.resize((width, height), Image.Resampling.LANCZOS)


def _tone_table(settings: Settings) -> list[int]:
    """Brightness, contrast and gamma as one 256-entry lookup table on
    encoded grey."""
    contrast = settings.contrast / 100
    # -100..100 maps to a slope of 0..~4 around mid grey.
    slope = math.tan((contrast + 1) * math.pi / 4) if contrast > -1 else 0.0
    gamma = max(0.05, float(settings.gamma))
    table = []
    for value in range(256):
        v = value / 255
        v = (v - 0.5) * slope + 0.5 + settings.brightness / 200
        v = min(1.0, max(0.0, v))
        table.append(round(v ** (1 / gamma) * 255))
    return table


def _linear(v: float) -> float:
    """sRGB decoding: encoded grey (0..1) to the share of light reflected."""
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def encode(v: float) -> float:
    """sRGB encoding: the share of light reflected (0..1) to encoded grey."""
    v = max(0.0, min(1.0, v))
    return v * 12.92 if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055


def prepare(image: Image.Image, width: int, settings: Settings) -> Image.Image:
    """Steps 1–4: ``image`` as grey (mode ``L``, encoded as usual),
    ``width`` dots wide, ready to dither."""
    if image.width * image.height > MAX_SOURCE_PIXELS:
        raise ValueError("picture is too large")
    grey = resize(flatten(image), width).convert("L")
    if settings.auto_levels:
        grey = ImageOps.autocontrast(grey, cutoff=0.5, preserve_tone=True)
    if settings.sharpen:
        grey = grey.filter(
            ImageFilter.UnsharpMask(radius=1.2, percent=settings.sharpen, threshold=2)
        )
    return grey.point(_tone_table(settings))


# -- pictures kept in receipts -------------------------------------------
#: Widest picture a receipt keeps: the widest paper. Narrower pictures are
#: kept as they are, so small ones are not blown up before they print.
PICTURE_MAX_WIDTH = 576
#: Tallest a kept picture may be, as a multiple of its width limit.
PICTURE_MAX_ASPECT = 4
#: Pictures smaller than this either way are icons, spacers or tracking
#: pixels, not content.
PICTURE_MIN_SIDE = 32


def encode_picture(image: Image.Image) -> str:
    """``image`` as :class:`~gpta.blocks.Picture` data: flattened onto
    white, grey, at most :data:`PICTURE_MAX_WIDTH` dots wide, as base64 JPEG.

    Raises ValueError for a picture too large to decode safely or too small
    to be content.
    """
    if image.width * image.height > MAX_SOURCE_PIXELS:
        raise ValueError("picture is too large")
    if min(image.size) < PICTURE_MIN_SIDE:
        raise ValueError("picture is too small")
    grey = flatten(image).convert("L")
    limit = PICTURE_MAX_WIDTH
    scale = min(1.0, limit / grey.width, limit * PICTURE_MAX_ASPECT / grey.height)
    if scale < 1:
        grey = resize(grey, round(grey.width * scale))
    buffer = io.BytesIO()
    # High quality: the dither sharpens what is there, artefacts included.
    grey.save(buffer, "JPEG", quality=92)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def decode_picture(data: str) -> Image.Image:
    """The image in :class:`~gpta.blocks.Picture` data; raises ValueError."""
    try:
        image = Image.open(io.BytesIO(base64.b64decode(data, validate=True)))
        if image.width * image.height > MAX_SOURCE_PIXELS:
            raise ValueError("picture is too large")
        image.load()
    except (binascii.Error, OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f"picture cannot be read: {exc}") from exc
    return image


# -- placing the dots ---------------------------------------------------
def dither(
    image: Image.Image, width: int, settings: Settings | None = None
) -> Image.Image:
    """``image`` as a 1-bit picture ``width`` dots wide (0 = burnt)."""
    settings = settings or Settings()
    return place_dots(prepare(image, width, settings), settings)


def place_dots(grey: Image.Image, settings: Settings) -> Image.Image:
    """Dither a grey image from :func:`prepare`."""
    algorithm = settings.algorithm
    if algorithm == "threshold":
        level = settings.threshold
        return grey.point(lambda v: 255 if v >= level else 0).convert("1")
    if algorithm == "bayer":
        return _ordered(grey, _bayer_tile(8))
    if algorithm == "halftone":
        return _ordered(
            grey, _halftone_tile(settings.halftone_cell, settings.halftone_angle)
        )
    if algorithm in KERNELS:
        return _diffuse(grey, algorithm, settings.serpentine, settings.diffusion)
    raise ValueError(f"unknown dither algorithm: {algorithm}")


def _ordered(grey: Image.Image, tile: Image.Image) -> Image.Image:
    """Compare ``grey`` with a threshold ``tile`` repeated across it: a dot
    stays white where grey is above its threshold."""
    thresholds = Image.new("L", grey.size)
    for y in range(0, grey.height, tile.height):
        for x in range(0, grey.width, tile.width):
            thresholds.paste(tile, (x, y))
    lighter = ImageChops.subtract(grey, thresholds)  # 0 where grey <= threshold
    return lighter.point(lambda v: 255 if v else 0).convert("1")


def _tile_from_ranks(order: list[list[int]], size: tuple[int, int]) -> Image.Image:
    """A threshold tile from a darkening order: the cell ranked first burns
    at the lightest grey. ``n`` cells give ``n + 1`` shades, evenly spaced
    in reflected light."""
    count = size[0] * size[1]
    tile = Image.new("L", size)
    pixels = []
    for row in order:
        for rank in row:
            # A dot stays white while its grey reflects more light than
            # this share; as encoded grey that is "grey > threshold".
            light = (count - rank) / (count + 1)
            pixels.append(min(254, math.floor(encode(light) * 255)))
    tile.putdata(pixels)
    return tile


@lru_cache(maxsize=4)
def _bayer_tile(size: int) -> Image.Image:
    matrix = [[0]]
    while len(matrix) < size:
        n = len(matrix)
        matrix = [
            [4 * matrix[y % n][x % n] + (0, 2, 3, 1)[(y // n) * 2 + (x // n)]
             for x in range(2 * n)]
            for y in range(2 * n)
        ]  # fmt: skip
    # Bayer index 0 is the first to stay white; reverse to a darkening order.
    count = size * size
    order = [[count - 1 - value for value in row] for row in matrix]
    return _tile_from_ranks(order, (size, size))


def _spot(x: float, y: float) -> float:
    """Euclidean spot function on a cell from -1 to 1: round dots that meet
    at 50% and become round holes, so midtones stay even."""
    ax, ay = abs(x), abs(y)
    if ax + ay <= 1:
        return 1 - (x * x + y * y)
    return (ax - 1) ** 2 + (ay - 1) ** 2 - 1


@lru_cache(maxsize=16)
def _halftone_tile(cell: int, angle: int) -> Image.Image:
    """A clustered-dot threshold tile.

    At 0° the tile is one ``cell``-square dot. At 45° it is ``2 * cell``
    square and holds two dots (one centred, one at the corners), the
    rotated screen printers use because diagonal patterns are the least
    visible. Dots grow from their centres in spot-function order, and the
    two dots of a 45° tile take turns, so they stay the same size.
    """
    if angle == 45:
        side = 2 * cell
        scored = []
        for y in range(side):
            for x in range(side):
                # Rotate by 45° and scale so each dot spans -1..1.
                u = (x + 0.5 - cell + y + 0.5 - cell) / cell
                v = (x + 0.5 - cell - (y + 0.5 - cell)) / cell
                fu = (u + 1) % 2 - 1
                fv = (v + 1) % 2 - 1
                # Which of the two dots this dot belongs to.
                which = (math.floor((u + 1) / 2) + math.floor((v + 1) / 2)) % 2
                scored.append((-_spot(fu, fv), which, y, x))
    else:
        side = cell
        scored = []
        for y in range(side):
            for x in range(side):
                fu = (x + 0.5) / cell * 2 - 1
                fv = (y + 0.5) / cell * 2 - 1
                scored.append((-_spot(fu, fv), 0, y, x))
    ranks = _interleave(scored)
    order = [[0] * side for _ in range(side)]
    for rank, (_score, _which, y, x) in enumerate(ranks):
        order[y][x] = rank
    return _tile_from_ranks(order, (side, side))


def _interleave(scored: list[tuple[float, int, int, int]]) -> list:
    """Rank cells by spot value, alternating between the tile's dots."""
    groups: dict[int, list] = {}
    for item in sorted(scored):
        groups.setdefault(item[1], []).append(item)
    out = []
    queues = list(groups.values())
    while any(queues):
        for queue in queues:
            if queue:
                out.append(queue.pop(0))
    return out


def _diffuse(
    grey: Image.Image, algorithm: str, serpentine: bool, diffusion: int
) -> Image.Image:
    """Error diffusion: each dot's rounding error is shared with the dots
    not yet placed, so the average shade over an area comes out right."""
    kernel, divisor = KERNELS[algorithm]
    divisor = divisor * 100
    weights = [(dx, dy, w * diffusion) for dx, dy, w in kernel]
    reach = max(dy for _dx, dy, _w in kernel)
    width, height = grey.size
    pad = 2
    data = grey.tobytes()
    # Light reflected by each grey, 0..255, scaled by divisor so the error
    # arithmetic stays in integers without losing the shadows.
    full = 255 * divisor
    light = [round(_linear(v / 255) * full) for v in range(256)]
    rows = [
        [0] * pad + [light[v] for v in data[y * width : (y + 1) * width]] + [0] * pad
        for y in range(min(reach + 1, height))
    ]
    out = bytearray(width * height)
    half = full // 2
    for y in range(height):
        row = rows[0]
        flip = serpentine and y % 2 == 1
        xs: Iterable[int] = range(width - 1, -1, -1) if flip else range(width)
        taps = [(-dx if flip else dx, dy, w) for dx, dy, w in weights]
        base = y * width
        for x in xs:
            value = row[x + pad]
            if value >= half:
                out[base + x] = 255
                error = value - full
            else:
                error = value
            if error:
                at = x + pad
                for dx, dy, w in taps:
                    if dy < len(rows):
                        rows[dy][at + dx] += error * w // divisor
        rows.pop(0)
        nxt = y + len(rows) + 1
        if nxt < height:
            rows.append(
                [0] * pad
                + [light[v] for v in data[nxt * width : (nxt + 1) * width]]
                + [0] * pad
            )
    return Image.frombytes("L", (width, height), bytes(out)).convert("1")


def describe(settings: Settings) -> list[tuple[str, str]]:
    """The settings that shaped a picture, as (label, value) pairs."""
    rows = [("Dithering", ALGORITHMS[settings.algorithm])]
    if settings.algorithm == "halftone":
        lpi = screen_lpi(settings.halftone_cell, settings.halftone_angle)
        levels = screen_levels(settings.halftone_cell, settings.halftone_angle)
        rows.append(
            (
                "Screen",
                f"{settings.halftone_cell} dots, {settings.halftone_angle}°, "
                f"{lpi:.0f} lpi, {levels} shades",
            )
        )
    elif settings.algorithm in KERNELS:
        rows.append(
            (
                "Diffusion",
                f"{settings.diffusion}%"
                + (", serpentine" if settings.serpentine else ""),
            )
        )
    elif settings.algorithm == "threshold":
        rows.append(("Threshold", str(settings.threshold)))
    tone = [f"gamma {settings.gamma:g}"]
    if settings.brightness:
        tone.append(f"brightness {settings.brightness:+d}")
    if settings.contrast:
        tone.append(f"contrast {settings.contrast:+d}")
    if settings.auto_levels:
        tone.append("auto levels")
    tone.append(f"sharpen {settings.sharpen}%" if settings.sharpen else "no sharpen")
    rows.append(("Tone", ", ".join(tone)))
    return rows
