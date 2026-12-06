"""Test prints for the image settings: a chart, a comparison, or a picture.

The chart is drawn here, so it needs no file and has no licence: a smooth
ramp, an 11-step wedge, a shaded sphere (soft photographic shading), a
colour field (hue across, lightness down, to show how colours turn grey)
and a zone plate (fine rings, to show how much detail survives).
"""

from __future__ import annotations

import base64
import binascii
import io
import math
from dataclasses import replace
from datetime import datetime
from functools import lru_cache

from PIL import Image, ImageDraw, UnidentifiedImageError

from . import dither
from .blocks import KeyValue, Text
from .renderer import Receipt, font, render_image, side_margin

#: Largest picture accepted from the console, in bytes once decoded. The
#: request carrying it is limited to 1 MB of base64.
MAX_UPLOAD_BYTES = 768 * 1024
KINDS = ("chart", "compare", "upload")
GAP = 12


class ImageTestError(ValueError):
    pass


def page(
    kind: str,
    settings: dither.Settings,
    width_px: int,
    now: datetime,
    upload: str | None = None,
) -> Image.Image:
    """The test print ``kind`` (one of :data:`KINDS`) as a 1-bit image."""
    side = side_margin(width_px)
    inner = width_px - 2 * side
    rows = dither.describe(settings)
    if kind == "chart":
        title, body = "Image test", _chart_page(settings, inner)
    elif kind == "compare":
        title, body = "Dither comparison", _compare_page(settings, inner)
        rows = [row for row in rows if row[0] == "Tone"]
    elif kind == "upload":
        title, body = (
            "Image test",
            dither.dither(decode_upload(upload), inner, settings),
        )
    else:
        raise ImageTestError(f"image must be one of {', '.join(KINDS)}")
    header = render_image(
        Receipt(title, tuple(KeyValue(k, v) for k, v in rows)), width_px
    )
    footer = render_image(
        Receipt("", (Text(now.strftime("%Y-%m-%d %H:%M UTC"), align="center"),)),
        width_px,
    )
    sheet = Image.new("1", (width_px, header.height + body.height + footer.height), 1)
    sheet.paste(header, (0, 0))
    sheet.paste(body, (side, header.height))
    sheet.paste(footer, (0, header.height + body.height))
    return sheet


def decode_upload(data: str | None) -> Image.Image:
    """A picture sent by the console, as a ``data:`` URL or bare base64."""
    if not isinstance(data, str) or not data:
        raise ImageTestError("choose a picture first")
    if data.startswith("data:"):
        data = data.partition(",")[2]
    if len(data) > MAX_UPLOAD_BYTES * 4 // 3 + 4:
        raise ImageTestError("picture is too large (768 KB at most)")
    try:
        raw = base64.b64decode(data, validate=True)
        image = Image.open(io.BytesIO(raw))
        if image.width * image.height > dither.MAX_SOURCE_PIXELS:
            raise ImageTestError("picture has too many pixels")
        image.load()
    except (binascii.Error, UnidentifiedImageError, OSError) as exc:
        raise ImageTestError("that file is not a picture GPTA can read") from exc
    except Image.DecompressionBombError as exc:
        raise ImageTestError("picture has too many pixels") from exc
    return image


# -- the chart ----------------------------------------------------------
def _chart_page(settings: dither.Settings, width: int) -> Image.Image:
    small = font(16)
    parts: list[Image.Image] = []

    def caption(text: str) -> None:
        strip = Image.new("1", (width, 24), 1)
        ImageDraw.Draw(strip).text((0, 2), text, font=small, fill=0)
        parts.append(strip)

    caption("Smooth ramp")
    parts.append(dither.dither(_ramp(width, 56), width, settings))
    caption("Steps, % black")
    wedge = dither.dither(_wedge(width, 56), width, settings)
    labels = Image.new("1", (width, 22), 1)
    draw = ImageDraw.Draw(labels)
    for step in range(11):
        x0, x1 = _step_span(width, step)
        text = str(step * 10)
        left = (x0 + x1 - draw.textlength(text, font=small)) / 2
        draw.text((left, 2), text, font=small, fill=0)
    parts += [wedge, labels]
    caption("Shading and colour")
    half = (width - GAP) // 2
    pair = Image.new("1", (width, half), 1)
    pair.paste(dither.dither(_sphere(half), half, settings), (0, 0))
    pair.paste(dither.dither(_colours(half), half, settings), (width - half, 0))
    parts.append(pair)
    caption("Fine detail")
    parts.append(dither.dither(_zone_plate(width, 150), width, settings))
    return _stack(parts, gap=4)


def _compare_page(settings: dither.Settings, width: int) -> Image.Image:
    """The same sample under every algorithm, labelled."""
    sample = _comparison_sample(width)
    label = font(20, bold=True)
    small = font(16)
    parts = []
    for algorithm, name in dither.ALGORITHMS.items():
        chosen = replace(settings, algorithm=algorithm)
        detail = [value for key, value in dither.describe(chosen) if key != "Tone"]
        strip = Image.new("1", (width, 30), 1)
        draw = ImageDraw.Draw(strip)
        draw.text((0, 4), name, font=label, fill=0)
        if detail[1:]:
            note = detail[1]
            draw.text(
                (width - draw.textlength(note, font=small), 8), note, font=small, fill=0
            )
        parts += [strip, dither.dither(sample, width, chosen)]
    return _stack(parts, gap=GAP)


def _stack(parts: list[Image.Image], gap: int) -> Image.Image:
    width = max(part.width for part in parts)
    height = sum(part.height for part in parts) + gap * (len(parts) + 1)
    sheet = Image.new("1", (width, height), 1)
    y = gap
    for part in parts:
        sheet.paste(part, (0, y))
        y += part.height + gap
    return sheet


def _step_span(width: int, step: int) -> tuple[int, int]:
    return step * width // 11, (step + 1) * width // 11


def _encoded(share_of_light: float) -> int:
    """The encoded grey (0..255) that reflects ``share_of_light``."""
    return round(dither.encode(share_of_light) * 255)


@lru_cache(maxsize=4)
def _ramp(width: int, height: int) -> Image.Image:
    row = Image.linear_gradient("L").rotate(90).resize((width, 1))
    return row.resize((width, height)).convert("RGB")


@lru_cache(maxsize=4)
def _wedge(width: int, height: int) -> Image.Image:
    """Steps of 0%..100% black by area: the grey that reflects 100%..0% of
    the light, so with gamma 1 each step should print that share of dots."""
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    for step in range(11):
        x0, x1 = _step_span(width, step)
        draw.rectangle((x0, 0, x1 - 1, height - 1), fill=_encoded(1 - step / 10))
    return image.convert("RGB")


@lru_cache(maxsize=4)
def _sphere(size: int) -> Image.Image:
    """A matte ball lit from the upper left, with its shadow, on a soft
    backdrop: smooth tones from highlight to deep shadow."""
    pixels = []
    radius = size * 0.36
    cx, cy = size * 0.44, size * 0.42
    light = (-0.5, -0.6, 0.62)
    norm = math.sqrt(sum(c * c for c in light))
    lx, ly, lz = (c / norm for c in light)
    for y in range(size):
        for x in range(size):
            dx, dy = (x - cx) / radius, (y - cy) / radius
            d2 = dx * dx + dy * dy
            if d2 <= 1:
                nz = math.sqrt(1 - d2)
                lambert = max(0.0, dx * lx + dy * ly + nz * lz)
                shine = max(0.0, lambert) ** 40 * 0.5
                value = 0.04 + 0.86 * lambert + shine
            else:
                backdrop = 0.55 + 0.35 * (y / size)
                sx, sy = (
                    (x - cx - radius * 0.55) / (radius * 1.2),
                    (y - cy - radius * 0.95) / (radius * 0.35),
                )
                shadow = math.exp(-(sx * sx + sy * sy) * 1.6)
                value = backdrop * (1 - 0.7 * shadow)
            pixels.append(_encoded(min(1.0, value) ** 2.2))
    image = Image.new("L", (size, size))
    image.putdata(pixels)
    return image.convert("RGB")


@lru_cache(maxsize=4)
def _colours(size: int) -> Image.Image:
    """Hue across, lightness from white at the top to black at the bottom."""
    image = Image.new("HSV", (size, size))
    pixels = []
    for y in range(size):
        lightness = 1 - y / (size - 1)
        for x in range(size):
            hue = round(x / size * 255)
            # HSL lightness from HSV: full colour at mid height.
            if lightness >= 0.5:
                sat, val = (2 - 2 * lightness), 1.0
            else:
                sat, val = 1.0, 2 * lightness
            pixels.append((hue, round(sat * 255), round(val * 255)))
    image.putdata(pixels)
    return image.convert("RGB")


@lru_cache(maxsize=4)
def _zone_plate(width: int, height: int) -> Image.Image:
    """Rings that get finer towards the edges, up to the printer's limit."""
    pixels = []
    cx, cy = width / 2, height / 2
    k = math.pi / (2 * max(cx, cy))  # two dots per ring at the far edge
    for y in range(height):
        for x in range(width):
            r2 = (x - cx) ** 2 + (y - cy) ** 2
            pixels.append(round(127.5 + 127.5 * math.cos(k * r2)))
    image = Image.new("L", (width, height))
    image.putdata(pixels)
    return image.convert("RGB")


@lru_cache(maxsize=4)
def _comparison_sample(width: int) -> Image.Image:
    """A ramp beside the sphere and colours, for side-by-side comparison."""
    third = width // 3
    sample = Image.new("RGB", (width, third + 40), "white")
    sample.paste(_sphere(third), (0, 0))
    sample.paste(_colours(third), (width - third, 0))
    sample.paste(_zone_plate(width - 2 * third - 2 * GAP, third), (third + GAP, 0))
    sample.paste(_ramp(width, 32), (0, third + 8))
    return sample
