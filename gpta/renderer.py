"""Receipt layout shared by the simulator and the physical printer.

A run's blocks become a :class:`Receipt` (truncated to ``max_chars``), which
renders two ways: a 1-bit image the width of the paper, which is both the
console preview and what the printer prints, and plain text for copying and
debugging.
"""

from __future__ import annotations

import io
import math
import re
import struct
import textwrap
import threading
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import segno
from PIL import Image, ImageDraw, ImageFont, ImageOps

from . import dither
from .blocks import (
    KINDS,
    LAYOUTS,
    PRINT_SIZES,
    QR_SIZES,
    BarChart,
    Block,
    Checkbox,
    Document,
    Element,
    Heading,
    KeyValue,
    Picture,
    QrCode,
    QrItem,
    Rule,
    Text,
    from_dict,
    lead_of,
    size_of,
    to_dict,
)

FONT_DIR = Path(__file__).resolve().parent / "fonts"
FONT_FILES = {False: "DejaVuSansMono.ttf", True: "DejaVuSansMono-Bold.ttf"}
TRUNCATED = "[truncated]"
EMPTY_TOTAL = "No output from enabled modules."

# FreeType font objects are shared; rendering is quick, so serialise it.
_RENDER_LOCK = threading.Lock()


# -- text --------------------------------------------------------------
def _cmap(path: Path) -> frozenset[int]:
    """Code points a TrueType font has glyphs for (cmap format 4 or 12)."""
    data = path.read_bytes()
    (num_tables,) = struct.unpack_from(">H", data, 4)
    tables = {}
    for index in range(num_tables):
        tag, _sum, offset, _len = struct.unpack_from(">4sIII", data, 12 + 16 * index)
        tables[tag] = offset
    base = tables[b"cmap"]
    _version, count = struct.unpack_from(">HH", data, base)
    subtables = {}
    for index in range(count):
        platform, encoding, offset = struct.unpack_from(
            ">HHI", data, base + 4 + 8 * index
        )
        subtables[(platform, encoding)] = base + offset
    points: set[int] = set()
    if (3, 10) in subtables:
        start = subtables[(3, 10)]
        (groups,) = struct.unpack_from(">I", data, start + 12)
        for index in range(groups):
            first, last, _glyph = struct.unpack_from(
                ">III", data, start + 16 + 12 * index
            )
            points.update(range(first, last + 1))
        return frozenset(points)
    start = subtables.get((3, 1), subtables.get((0, 3)))
    if start is None:
        raise ValueError(f"{path.name} has no Unicode cmap")
    seg_count = struct.unpack_from(">H", data, start + 6)[0] // 2
    ends = struct.unpack_from(f">{seg_count}H", data, start + 14)
    starts_at = start + 16 + 2 * seg_count
    starts = struct.unpack_from(f">{seg_count}H", data, starts_at)
    deltas = struct.unpack_from(f">{seg_count}h", data, starts_at + 2 * seg_count)
    ranges_at = starts_at + 4 * seg_count
    ranges = struct.unpack_from(f">{seg_count}H", data, ranges_at)
    for seg in range(seg_count):
        for code in range(starts[seg], ends[seg] + 1):
            if code == 0xFFFF:
                continue
            if ranges[seg] == 0:
                glyph = (code + deltas[seg]) & 0xFFFF
            else:
                at = ranges_at + 2 * seg + ranges[seg] + 2 * (code - starts[seg])
                glyph = struct.unpack_from(">H", data, at)[0]
            if glyph:
                points.add(code)
    return frozenset(points)


@lru_cache(maxsize=1)
def _coverage() -> frozenset[int]:
    return _cmap(FONT_DIR / FONT_FILES[False]) & _cmap(FONT_DIR / FONT_FILES[True])


def clean_text(text: object) -> str:
    """Normalise text for printing.

    Keeps newlines; other control characters become spaces, and characters
    the receipt font has no glyph for become U+FFFD.
    """
    if text is None:
        return ""
    value = unicodedata.normalize("NFC", str(text))
    covered = _coverage()
    replacement = "�" if 0xFFFD in covered else "?"
    out = []
    for ch in value:
        if ch == "\n":
            out.append(ch)
        elif unicodedata.category(ch) in ("Cc", "Zl", "Zp"):
            out.append(" ")
        elif unicodedata.category(ch) in ("Cf", "Cs", "Co", "Cn"):
            continue
        elif ord(ch) in covered:
            out.append(ch)
        else:
            out.append(replacement)
    return "".join(out)


def _clean_spans(text: str, spans: Sequence[tuple[int, int]]) -> tuple[str, list[bool]]:
    """:func:`clean_text` of ``text``, with a bold flag per character of the
    result. Each stretch is cleaned on its own, since cleaning can change
    the length."""
    cuts = sorted({0, len(text), *(n for span in spans for n in span)})
    pieces, flags = [], []
    for a, b in zip(cuts, cuts[1:], strict=False):
        piece = clean_text(text[a:b])
        heavy = any(start <= a and b <= end for start, end in spans)
        pieces.append(piece)
        flags.extend([heavy] * len(piece))
    return "".join(pieces), flags


def wrap_text(text: object, width: int) -> list[str]:
    """Wrap to ``width`` characters, keeping blank lines between paragraphs."""
    width = max(1, int(width))
    lines: list[str] = []
    for paragraph in clean_text(text).split("\n"):
        if not paragraph.strip():
            lines.append("")
            continue
        wrapped = textwrap.wrap(
            paragraph, width=width, break_long_words=True, break_on_hyphens=False
        )
        lines.extend(wrapped or [""])
    return lines


# -- receipts ----------------------------------------------------------
@dataclass(frozen=True)
class Ruler:
    """Tick marks across the full paper width (test page only; not saved)."""


@dataclass(frozen=True)
class Receipt:
    """A module's receipt: header title, content, and footer timestamp.

    An empty ``title`` or ``stamp`` omits the header or footer. ``layout``
    (one of :data:`LAYOUTS`), ``size`` (one of :data:`PRINT_SIZES`) and
    ``lead`` (how many leading elements stay full width in columns) say how
    it is set on the paper; they are saved with it, so a receipt renders the
    same wherever it is rendered.
    """

    title: str
    elements: tuple[Any, ...]
    stamp: str = ""
    layout: str = "single"
    size: str = "body"
    lead: int = 0

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "title": self.title,
            "stamp": self.stamp,
            "blocks": [to_dict(element) for element in self.elements],
        }
        # Only what differs from the defaults, so plain receipts stay as
        # they were saved before receipts had a style.
        if self.layout != "single":
            data["layout"] = self.layout
        if self.size != "body":
            data["size"] = self.size
        if self.lead:
            data["lead"] = self.lead
        return data

    @classmethod
    def from_dict(cls, data: Any) -> Receipt:
        if not isinstance(data, dict):
            raise ValueError("receipt must be an object")
        title, stamp, blocks = data.get("title"), data.get("stamp"), data.get("blocks")
        if not isinstance(title, str) or not isinstance(stamp, str):
            raise ValueError("receipt title and stamp must be strings")
        if not isinstance(blocks, list):
            raise ValueError("receipt blocks must be a list")
        layout, size, lead = data.get("layout"), data.get("size"), data.get("lead")
        return cls(
            title,
            tuple(from_dict(block) for block in blocks),
            stamp,
            layout if layout in LAYOUTS else "single",
            size if size in PRINT_SIZES else "body",
            lead if type(lead) is int and lead > 0 else 0,
        )

    @classmethod
    def from_lines(cls, lines: Iterable[str]) -> Receipt:
        """A receipt from pre-rendered text lines (state files before images)."""
        return cls("", (Block("", tuple(lines)),))


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _cut(element: Element, budget: int) -> Element | None:
    """``element`` shortened to ``budget`` characters, or None to drop it."""
    if isinstance(element, Block):
        title = element.title[:budget]
        budget -= len(title)
        lines = []
        for line in element.lines:
            if budget <= 0:
                break
            lines.append(line[:budget])
            budget -= len(lines[-1])
        if not title and not lines:
            return None
        return Block(title, tuple(lines), element.meta)
    if isinstance(element, Heading):
        return Heading(element.text[:budget]) if budget else None
    if isinstance(element, Text):
        if not budget:
            return None
        spans = tuple(
            (start, min(end, budget))
            for start, end in element.bold_spans
            if start < budget
        )
        return Text(
            element.text[:budget],
            element.size,
            element.bold,
            element.align,
            spans,
            element.indent,
        )
    return None


def truncate(elements: Sequence[Element], max_chars: int | None) -> list[Element]:
    """Keep the first ``max_chars`` printed characters of ``elements``."""
    if max_chars is None:
        return list(elements)
    budget = max(0, int(max_chars))
    out: list[Element] = []
    for element in elements:
        size = size_of(element)
        if size <= budget:
            out.append(element)
            budget -= size
            continue
        part = _cut(element, budget)
        if part is not None:
            out.append(part)
        out.append(Text(TRUNCATED, size="small"))
        return out
    return out


def check_elements(elements: Any) -> list[Element]:
    """Validate what ``fetch()`` returned; raises TypeError on anything else."""
    if not isinstance(elements, (list, tuple)):
        raise TypeError(f"fetch() must return a list, not {type(elements).__name__}")
    known = tuple(KINDS.values())
    for element in elements:
        if not isinstance(element, known):
            raise TypeError(f"fetch() returned a {type(element).__name__}")
    return list(elements)


def build_receipt(
    module_name: str,
    content: Sequence[Element] | Document,
    max_chars: int | None = None,
    now: datetime | None = None,
) -> Receipt:
    """The receipt for what ``fetch()`` returned: a list of blocks, or a
    :class:`Document` that also carries the layout and print size."""
    document = content if isinstance(content, Document) else None
    elements = truncate(
        check_elements(document.elements if document else content), max_chars
    )
    lead = lead_of(elements)
    if document is not None and document.lead is not None:
        lead = min(document.lead, len(elements))
    return Receipt(
        title=module_name,
        elements=tuple(elements),
        stamp=_utc(now).strftime("%Y-%m-%d %H:%M UTC"),
        layout=(document.layout if document else None) or "single",
        size=(document.size if document else None) or "body",
        lead=lead,
    )


# -- plain text --------------------------------------------------------
def _number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _bar_text(bar) -> str:
    return bar.display or _number(bar.value)


def _bar_fraction(value: float, top: float) -> float:
    return 0.0 if top <= 0 else min(1.0, max(0.0, value / top))


def _chart_top(chart: BarChart) -> float:
    if chart.max_value is not None:
        return float(chart.max_value)
    return max((float(bar.value) for bar in chart.bars), default=0.0)


def _align(line: str, width: int, align: str) -> str:
    if align == "center":
        return line.center(width).rstrip()
    if align == "right":
        return line.rjust(width)
    return line


def _element_text(element: Any, width: int) -> list[str]:
    indent = getattr(element, "indent", 0)
    if indent:
        prefix = "| " * indent
        room = max(8, width - len(prefix))
        lines = _plain_text(element, room)
        return [(prefix + line).rstrip() for line in lines]
    return _plain_text(element, width)


def _plain_text(element: Any, width: int) -> list[str]:
    if isinstance(element, Block):
        lines = []
        if element.title:
            lines.extend(wrap_text(element.title.upper(), width) + [""])
        for item in element.lines or ("",):
            lines.extend(wrap_text(item, width))
        return lines + [""]
    if isinstance(element, Heading):
        return wrap_text(element.text.upper(), width)
    if isinstance(element, Text):
        wrapped = wrap_text(element.text, width)
        return [_align(line, width, element.align) for line in wrapped] + [""]
    if isinstance(element, Rule):
        return [("=" if element.heavy else "-") * width]
    if isinstance(element, QrCode):
        return [
            _align(line, width, "center")
            for line in wrap_text(f"[QR: {element.data}]", width)
        ] + [""]
    if isinstance(element, QrItem):
        head = f"{element.label} {element.title}".strip()
        lines = wrap_text(head, width)
        if element.note:
            lines += wrap_text(element.note, width)
        return lines + wrap_text(f"[QR: {element.data}]", width) + [""]
    if isinstance(element, KeyValue):
        label, value = clean_text(element.label), clean_text(element.value)
        if len(label) + len(value) + 1 <= width:
            return [label + value.rjust(width - len(label))]
        return wrap_text(label, width) + [
            line.rjust(width) for line in wrap_text(value, width)
        ]
    if isinstance(element, Checkbox):
        box = "[x] " if element.checked else "[ ] "
        value = clean_text(element.value)
        room = width - len(box) - (len(value) + 1 if value else 0)
        wrapped = wrap_text(element.text, max(1, room)) or [""]
        lines = [box + line for line in wrapped]
        if value:
            lines[0] = lines[0].ljust(width - len(value)) + value
        lines += ["    " + line for line in wrap_text(element.note, width - 4)]
        return [line.rstrip() for line in lines if line.strip()]
    if isinstance(element, BarChart):
        lines = wrap_text(element.title, width) if element.title else []
        top = _chart_top(element)
        values = [clean_text(_bar_text(bar)) for bar in element.bars]
        value_w = max((len(v) for v in values), default=0)
        label_w = min(
            max((len(clean_text(b.label)) for b in element.bars), default=0), width // 3
        )
        bar_w = max(1, width - label_w - value_w - 2)
        for bar, value in zip(element.bars, values, strict=True):
            label = clean_text(bar.label)[:label_w].ljust(label_w)
            fill = "#" * round(bar_w * _bar_fraction(bar.value, top))
            lines.append(f"{label} {fill.ljust(bar_w)} {value.rjust(value_w)}".rstrip())
        return lines + [""]
    if isinstance(element, Picture):
        label = f"[picture: {element.caption}]" if element.caption else "[picture]"
        return [_align(line, width, "center") for line in wrap_text(label, width)] + [
            ""
        ]
    if isinstance(element, Ruler):
        return ["".join("|" if i % 10 == 0 else "." for i in range(width))]
    raise TypeError(f"cannot render {type(element).__name__}")


def render_text(receipt: Receipt, width: int) -> list[str]:
    """``receipt`` as plain text lines, ``width`` characters wide."""
    width = max(1, int(width))
    lines: list[str] = []
    if receipt.title:
        lines.extend(
            line.center(width).rstrip()
            for line in wrap_text(receipt.title.upper(), width)
        )
        lines.extend(["-" * width, ""])
    for element in receipt.elements:
        lines.extend(_element_text(element, width))
    if receipt.stamp:
        lines.extend([receipt.stamp.center(width).rstrip(), "-" * width])
    return lines


def render_total(sections: Iterable[Sequence[str]], width: int) -> list[str]:
    """Join plain-text receipts with a separator line."""
    width = max(1, int(width))
    parts: list[str] = []
    for index, lines in enumerate(sections):
        if index:
            parts.extend(["", "=" * width, ""])
        parts.extend(str(line) for line in lines)
    return parts or [EMPTY_TOTAL]


# -- images ------------------------------------------------------------
@dataclass(frozen=True)
class Theme:
    """Font sizes (px) and spacing for one paper width."""

    small: int
    body: int
    large: int
    title: int
    margin: int


# 203 dpi: 24px body text is about 3 mm tall, 38 columns on 80 mm paper.
THEMES = {
    576: Theme(small=18, body=24, large=30, title=36, margin=8),
    384: Theme(small=16, body=20, large=24, title=28, margin=6),
}


# Smallest font drawn after scaling; below this, glyphs stop being legible.
MIN_FONT_PX = 11


def print_scale(size: str) -> float:
    """The scale factor for a :data:`PRINT_SIZES` name."""
    return PRINT_SIZES[size] / THEMES[576].body


def theme_for(width_px: int, scale: float = 1.0) -> Theme:
    theme = _base_theme(width_px)
    if scale == 1.0:
        return theme

    def px(value: int) -> int:
        return max(MIN_FONT_PX, round(value * scale))

    return Theme(
        small=px(theme.small),
        body=px(theme.body),
        large=px(theme.large),
        title=px(theme.title),
        margin=theme.margin,
    )


def _base_theme(width_px: int) -> Theme:
    fitting = [width for width in THEMES if width <= width_px]
    return THEMES[max(fitting) if fitting else min(THEMES)]


@lru_cache(maxsize=32)
def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(
        str(FONT_DIR / FONT_FILES[bold]), size, layout_engine=ImageFont.Layout.BASIC
    )


# The console's "margins" switch: blank space down both sides of the paper
# for handwritten notes. Process-wide, because it applies to everything
# rendered, whatever asked for it.
_wide_margins = False

# Half an inch (102 dots at 203 dpi) from each edge of the paper, less the
# strip the print head cannot reach (80 mm paper prints 72 mm, 58 prints 48).
WIDE_MARGIN_PX = {576: 70, 384: 62}


def set_wide_margins(on: bool) -> None:
    global _wide_margins
    _wide_margins = bool(on)


def wide_margins() -> bool:
    return _wide_margins


def side_margin(width_px: int) -> int:
    """Blank dots added on each side of a ``width_px`` image."""
    if not _wide_margins:
        return 0
    fitting = [width for width in WIDE_MARGIN_PX if width <= width_px]
    margin = WIDE_MARGIN_PX[max(fitting) if fitting else min(WIDE_MARGIN_PX)]
    # Never give the notes more than half the paper.
    return min(margin, width_px // 4)


# How pictures become dots: the operator's image settings, process-wide
# like the margins, set by the service at start and whenever they change.
_image_settings = dither.Settings()
#: Tallest a picture prints, in dots (about 30 cm); taller ones print
#: narrower so they fit.
PICTURE_MAX_HEIGHT = 2400


def set_image_settings(settings: dither.Settings) -> None:
    global _image_settings
    _image_settings = settings


def image_settings() -> dither.Settings:
    return _image_settings


@lru_cache(maxsize=16)
def _picture_source(data: str) -> Image.Image | None:
    try:
        return dither.decode_picture(data)
    except ValueError:
        return None


@lru_cache(maxsize=64)
def _picture_dots(data: str, width: int, settings: dither.Settings) -> Image.Image:
    """A picture dithered ``width`` dots wide, as a mask (255 = burn).
    Cached, since a preview and its print render the same pictures and
    error diffusion takes a while."""
    dots = dither.dither(_picture_source(data), width, settings)
    return ImageOps.invert(dots.convert("L"))


def picture_width(source: Image.Image, room: int) -> int:
    """How wide a picture prints in ``room`` dots: across the room, but
    small pictures at no more than twice their size, and none taller than
    :data:`PICTURE_MAX_HEIGHT`."""
    width = min(room, source.width * 2)
    if width * source.height > PICTURE_MAX_HEIGHT * source.width:
        width = PICTURE_MAX_HEIGHT * source.width // source.height
    return max(1, width)


def _line_height(face: ImageFont.FreeTypeFont) -> int:
    ascent, descent = face.getmetrics()
    return ascent + descent + max(2, face.size // 8)


def _wrap_px(text: str, face: ImageFont.FreeTypeFont, width: int) -> list[str]:
    """Wrap ``text`` (already cleaned) so each line fits ``width`` pixels."""
    return [_join(text, line) for line in _wrap_ranges(text, face, width)]


Ranges = list[tuple[int, int]]


def _join(text: str, ranges: Ranges) -> str:
    return " ".join(text[a:b] for a, b in ranges)


def _wrap_ranges(text: str, face: ImageFont.FreeTypeFont, width: int) -> list[Ranges]:
    """Wrapped lines of ``text`` as the ``(start, end)`` ranges of their
    words, printed joined by single spaces. A line's leading spaces stay
    with its first word, so indented text (such as code) keeps its shape."""
    lines: list[Ranges] = []
    base = 0
    for paragraph in text.split("\n"):
        words = [(m.start() + base, m.end() + base) for m in _WORD.finditer(paragraph)]
        if words and paragraph.startswith(" "):
            words[0] = (base, words[0][1])
        base += len(paragraph) + 1
        if not words:
            lines.append([])
            continue
        line: Ranges = []
        for a, b in words:
            if face.getlength(_join(text, [*line, (a, b)])) <= width:
                line.append((a, b))
                continue
            if line:
                lines.append(line)
            while face.getlength(text[a:b]) > width:
                cut = b - a
                while cut > 1 and face.getlength(text[a : a + cut]) > width:
                    cut -= 1
                lines.append([(a, a + cut)])
                a += cut
            line = [(a, b)]
        lines.append(line)
    return lines


_WORD = re.compile(r"\S+")


def _fit(text: str, face: ImageFont.FreeTypeFont, width: int) -> str:
    """``text`` cut with an ellipsis to fit ``width`` pixels."""
    if face.getlength(text) <= width:
        return text
    while text and face.getlength(text + "…") > width:
        text = text[:-1]
    return text + "…"


Paint = Callable[[ImageDraw.ImageDraw, int], None]
INDENT_BAR_PX = 2


class _Layout:
    """Stacks rows top to bottom, then paints them onto one image."""

    def __init__(
        self,
        width: int,
        scale: float = 1.0,
        *,
        theme: Theme | None = None,
        pad: bool = True,
    ):
        """``theme`` overrides the paper's sizes (columns use the full-width
        ones); ``pad`` adds the top and bottom margin."""
        self.width = width
        self.theme = theme or theme_for(width, scale)
        self.left = self.theme.margin
        self.right = width - self.theme.margin
        self.inner = self.right - self.left
        self.gap = self.theme.body // 2
        self.pad = self.theme.margin if pad else 0
        self.y = self.pad
        self.rows: list[tuple[int, Paint]] = []
        self._bars: tuple[int, ...] = ()  # x of each indent level's bar

    def add(self, height: int, paint: Paint | None = None) -> None:
        if self._bars and height > 0:
            paint = self._barred(height, paint)
        if paint is not None:
            self.rows.append((self.y, paint))
        self.y += height

    def _barred(self, height: int, inner: Paint | None) -> Paint:
        bars = self._bars

        def paint(draw, y):
            for x in bars:
                draw.rectangle([x, y, x + INDENT_BAR_PX - 1, y + height - 1], fill=0)
            if inner is not None:
                inner(draw, y)

        return paint

    @contextmanager
    def indented(self, levels: int) -> Iterator[None]:
        """Lay out what follows ``levels`` steps in from the left, with a
        bar down the left of each step, blank space included."""
        if levels <= 0:
            yield
            return
        step = max(INDENT_BAR_PX * 4, self.theme.body * 2 // 3)
        # Never squeeze the text below half the width.
        step = min(step, self.inner // (2 * levels))
        saved = self.left, self.inner, self._bars
        self._bars = tuple(self.left + step * level for level in range(levels))
        self.left += step * levels
        self.inner = self.right - self.left
        try:
            yield
        finally:
            self.left, self.inner, self._bars = saved

    def text(
        self,
        text: str,
        size: int,
        *,
        bold: bool = False,
        align: str = "left",
        spans: Sequence[tuple[int, int]] = (),
    ) -> None:
        """Wrapped ``text``; ``spans`` are character ranges set in bold."""
        face = font(size, bold)
        height = _line_height(face)
        if spans and not bold:
            cleaned, flags = _clean_spans(text, spans)
        else:
            cleaned, flags = clean_text(text), None
        for ranges in _wrap_ranges(cleaned, face, self.inner):
            line = _join(cleaned, ranges)
            if not line:
                self.add(height // 2)
                continue
            if flags is None:
                self.add(height, self._painter(line, face, align))
                continue
            line_flags: list[bool] = []
            for index, (a, b) in enumerate(ranges):
                if index:  # the joining space is bold inside a bold run
                    line_flags.append(flags[a - 1])
                line_flags.extend(flags[a:b])
            self.add(height, self._rich_painter(line, line_flags, size, align))

    def _rich_painter(
        self, line: str, flags: list[bool], size: int, align: str
    ) -> Paint:
        """Like :meth:`_painter`, switching to bold where ``flags`` say. The
        font is monospaced and its bold face has the same advance, so
        positions come from the regular face."""
        regular, heavy = font(size), font(size, True)
        x = self._painter_x(line, regular, align)
        runs: list[tuple[float, str, Any]] = []
        start = 0
        for index in range(1, len(line) + 1):
            if index == len(line) or flags[index] != flags[start]:
                face = heavy if flags[start] else regular
                runs.append(
                    (x + regular.getlength(line[:start]), line[start:index], face)
                )
                start = index

        def paint(draw, y):
            for left, piece, face in runs:
                draw.text((left, y), piece, font=face, fill=0)

        return paint

    def _painter(self, line: str, face, align: str) -> Paint:
        x = self._painter_x(line, face, align)
        return lambda draw, y: draw.text((x, y), line, font=face, fill=0)

    def _painter_x(self, line: str, face, align: str) -> float:
        length = face.getlength(line)
        if align == "center":
            return self.left + (self.inner - length) / 2
        if align == "right":
            return self.right - length
        return self.left

    def rule(self, thickness: int, *, full: bool = False) -> None:
        x0, x1 = (0, self.width - 1) if full else (self.left, self.right - 1)
        self.add(
            thickness,
            lambda draw, y: draw.rectangle([x0, y, x1, y + thickness - 1], fill=0),
        )

    def canvas(self) -> Image.Image:
        """The rows painted in grayscale ("L"), before thresholding."""
        canvas = Image.new("L", (self.width, max(1, self.y + self.pad)), 255)
        draw = ImageDraw.Draw(canvas)
        for y, paint in self.rows:
            paint(draw, y)
        return canvas

    def items(self) -> list[tuple[int, Paint]]:
        """Rows as ``(height, paint)``; a row's height runs to the next row,
        so blank space travels with the row above it."""
        out = []
        for index, (y, paint) in enumerate(self.rows):
            following = (
                self.rows[index + 1][0] if index + 1 < len(self.rows) else self.y
            )
            out.append((following - y, paint))
        return out

    def image(self) -> Image.Image:
        # A hard threshold keeps glyph edges crisp; dithering would speckle them.
        return self.canvas().convert("1", dither=Image.Dither.NONE)


def _layout_element(out: _Layout, element: Any) -> None:
    # The gap below belongs to the element, so an indent's bars run on
    # through it to the next block at that depth.
    with out.indented(getattr(element, "indent", 0)):
        _layout_block(out, element)
        out.add(out.gap)


def _layout_block(out: _Layout, element: Any) -> None:
    theme = out.theme
    if isinstance(element, Block):
        if element.title:
            out.text(element.title, theme.large, bold=True)
            out.add(out.gap // 2)
        for line in element.lines or ("",):
            out.text(line, theme.body)
    elif isinstance(element, Heading):
        out.text(element.text, theme.large, bold=True)
    elif isinstance(element, Text):
        size = {
            "small": theme.small,
            "body": theme.body,
            "large": theme.large,
            "huge": theme.title,
        }
        out.text(
            element.text,
            size[element.size],
            bold=element.bold,
            align=element.align,
            spans=element.bold_spans,
        )
    elif isinstance(element, Rule):
        out.rule(4 if element.heavy else 2)
    elif isinstance(element, KeyValue):
        _layout_key_value(out, element)
    elif isinstance(element, Checkbox):
        _layout_checkbox(out, element)
    elif isinstance(element, BarChart):
        _layout_bar_chart(out, element)
    elif isinstance(element, QrCode):
        _layout_qr(out, element)
    elif isinstance(element, QrItem):
        _layout_qr_item(out, element)
    elif isinstance(element, Picture):
        _layout_picture(out, element)
    elif isinstance(element, Ruler):
        _layout_ruler(out)
    else:
        raise TypeError(f"cannot render {type(element).__name__}")


def _layout_picture(out: _Layout, element: Picture) -> None:
    source = _picture_source(element.data)
    if source is None:  # unreadable data: say so rather than fail the receipt
        out.text("[picture]", out.theme.small, align="center")
    else:
        width = picture_width(source, out.inner)
        mask = _picture_dots(element.data, width, _image_settings)
        left = out.left + (out.inner - width) // 2
        out.add(mask.height, lambda draw, y: draw.bitmap((left, y), mask, fill=0))
    if element.caption:
        out.add(out.gap // 2)
        out.text(element.caption, out.theme.small, align="center")


# A QR code aims for about this wide (25 mm at 203 dpi) with modules of
# 2-6 dots, and never wider than the space it is in.
QR_TARGET_PX = 200
QR_QUIET_MODULES = 2


def _qr_painter(rows, module: int, left: int) -> Paint:
    """Paints a QR matrix with ``module``-dot modules, its quiet zone
    starting at ``left``."""
    quiet = QR_QUIET_MODULES * module

    def paint(draw, y):
        for r, row in enumerate(rows):
            top = y + quiet + r * module
            c = 0
            while c < len(row):  # one rectangle per run of dark modules
                if not row[c]:
                    c += 1
                    continue
                start = c
                while c < len(row) and row[c]:
                    c += 1
                x0 = left + quiet + start * module
                draw.rectangle(
                    [x0, top, x0 + (c - start) * module - 1, top + module - 1], fill=0
                )

    return paint


def _qr_matrix(data: str, target: int, room: int):
    """The QR matrix for ``data`` and its module size in dots: about
    ``target`` dots wide with its quiet zone, and never wider than ``room``."""
    rows = segno.make(data, error="m", micro=False).matrix
    count = len(rows) + 2 * QR_QUIET_MODULES
    module = max(2, min(6, round(target / count)))
    return rows, max(1, min(module, room // count)), count


def _layout_qr(out: _Layout, element: QrCode) -> None:
    rows, module, count = _qr_matrix(element.data, QR_TARGET_PX, out.inner)
    left = out.left + (out.inner - count * module) // 2
    out.add(count * module, _qr_painter(rows, module, left))


def _layout_qr_item(out: _Layout, element: QrItem) -> None:
    """The code on one side, the text wrapped in the space beside it and
    centred against it. Full width in column layouts, so codes line up."""
    theme = out.theme
    # The code takes at most half the width, so narrow paper keeps text.
    rows, module, count = _qr_matrix(element.data, QR_SIZES[element.qr], out.inner // 2)
    code = count * module
    gutter = theme.margin
    text_w = max(1, out.inner - code - gutter)
    if element.side == "left":
        code_x, text_x = out.left, out.left + code + gutter
    else:
        code_x, text_x = out.right - code, out.left

    bold, small = font(theme.body, True), font(theme.small)
    head = clean_text(f"{element.label} {element.title}".strip())
    lines = [(line, bold) for line in _wrap_px(head, bold, text_w)]
    lines += [
        (line, small) for line in _wrap_px(clean_text(element.note), small, text_w)
    ]
    lines = [(line, face) for line, face in lines if line]
    text_h = sum(_line_height(face) for _line, face in lines)
    height = max(code, text_h)
    paint_code = _qr_painter(rows, module, code_x)

    def paint(draw, y):
        paint_code(draw, y + (height - code) // 2)
        top = y + (height - text_h) // 2
        for line, face in lines:
            draw.text((text_x, top), line, font=face, fill=0)
            top += _line_height(face)

    out.add(height, paint)


def _layout_key_value(out: _Layout, element: KeyValue) -> None:
    regular, bold = font(out.theme.body), font(out.theme.body, True)
    label, value = clean_text(element.label), clean_text(element.value)
    space = regular.getlength(" ")
    if regular.getlength(label) + space + bold.getlength(value) <= out.inner:
        height = _line_height(regular)
        x_value = out.right - bold.getlength(value)

        def paint(draw, y):
            draw.text((out.left, y), label, font=regular, fill=0)
            draw.text((x_value, y), value, font=bold, fill=0)

        out.add(height, paint)
        return
    out.text(label, out.theme.body)
    out.text(value, out.theme.body, bold=True, align="right")


def _layout_checkbox(out: _Layout, element: Checkbox) -> None:
    regular, bold = font(out.theme.body), font(out.theme.body, True)
    ascent, _descent = regular.getmetrics()
    box = ascent * 4 // 5
    indent = box + round(regular.getlength(" ")) * 3 // 2
    value = clean_text(element.value)
    value_w = bold.getlength(value) + regular.getlength(" ") if value else 0
    width = max(1, int(out.inner - indent - value_w))
    lines = _wrap_px(clean_text(element.text), regular, width) or [""]
    height = _line_height(regular)
    for index, line in enumerate(lines):
        first = index == 0

        def paint(draw, y, line=line, first=first):
            x = out.left + indent
            draw.text((x, y), line, font=regular, fill=0)
            if not first:
                return
            top = y + ascent - box
            draw.rectangle(
                [out.left, top, out.left + box - 1, top + box - 1], outline=0, width=2
            )
            if element.checked:
                pad = max(3, box // 4)
                draw.rectangle(
                    [
                        out.left + pad,
                        top + pad,
                        out.left + box - 1 - pad,
                        top + box - 1 - pad,
                    ],
                    fill=0,
                )
            if value:
                draw.text(
                    (out.right - bold.getlength(value), y), value, font=bold, fill=0
                )

        out.add(height, paint)
    if element.note:
        small = font(out.theme.small)
        for line in _wrap_px(clean_text(element.note), small, out.inner - indent):
            out.add(
                _line_height(small),
                lambda draw, y, line=line: draw.text(
                    (out.left + indent, y), line, font=small, fill=0
                ),
            )


def _layout_bar_chart(out: _Layout, chart: BarChart) -> None:
    face = font(out.theme.body)
    if chart.title:
        out.text(chart.title, out.theme.body, bold=True)
    if not chart.bars:
        return
    top = _chart_top(chart)
    labels = [clean_text(bar.label) for bar in chart.bars]
    values = [clean_text(_bar_text(bar)) for bar in chart.bars]
    space = face.getlength(" ")
    value_w = max(face.getlength(v) for v in values)
    label_w = min(max(face.getlength(label) for label in labels), out.inner * 0.4)
    bar_x0 = out.left + label_w + space if label_w else out.left
    bar_x1 = out.right - value_w - space
    height = _line_height(face)
    ascent, descent = face.getmetrics()
    thickness = max(4, (ascent + descent) * 3 // 5)
    for label, value, bar in zip(labels, values, chart.bars, strict=True):
        length = (bar_x1 - bar_x0) * _bar_fraction(bar.value, top)
        shown = _fit(label, face, label_w)

        def paint(draw, y, shown=shown, value=value, length=length):
            if shown:
                draw.text((out.left, y), shown, font=face, fill=0)
            top_y = y + (ascent + descent - thickness) // 2
            end = bar_x0 + max(1, round(length)) - 1
            draw.rectangle([bar_x0, top_y, end, top_y + thickness - 1], fill=0)
            draw.text((out.right - face.getlength(value), y), value, font=face, fill=0)

        out.add(height, paint)


def _layout_ruler(out: _Layout) -> None:
    # Ticks every 8 dots (1 mm), long ones every 80 dots (10 mm), from the
    # very first to the very last dot, so the printable edges show.
    def paint(draw, y):
        draw.rectangle([0, y, out.width - 1, y + 1], fill=0)
        for x in range(0, out.width, 8):
            length = 30 if x % 80 == 0 else 14 if x % 40 == 0 else 8
            draw.rectangle([x, y, x + 1, y + length], fill=0)
        draw.rectangle([out.width - 2, y, out.width - 1, y + 30], fill=0)

    out.add(32, paint)


#: Columns per layout; only two columns get a dividing rule.
LAYOUT_COLUMNS = {"single": 1, "double": 2, "triple": 3}
# Tallest a column may grow before the text continues in a new band below,
# so a reader never has to travel far back up the paper (about 15 cm).
COLUMN_BAND_MAX_PX = 1200
COLUMN_RULE_PX = 2


def render_image(
    receipt: Receipt,
    width_px: int,
    scale: float | None = None,
    *,
    layout: str | None = None,
    lead: int | None = None,
) -> Image.Image:
    """``receipt`` as a 1-bit image ``width_px`` dots wide (0 = black).

    The receipt's own ``size``, ``layout`` and ``lead`` are used unless
    overridden here. ``scale`` multiplies every font size (see
    :func:`print_scale`). ``layout="double"`` or ``"triple"`` sets body text
    in two or three columns; the first ``lead`` elements (a header),
    headings, rules and centred text stay full width.
    """
    if scale is None:
        scale = print_scale(receipt.size)
    if lead is None:
        lead = receipt.lead
    columns = LAYOUT_COLUMNS[receipt.layout if layout is None else layout]
    paper = int(width_px)
    side = side_margin(paper)
    # Fonts follow the paper, not the narrower strip between the margins.
    theme = theme_for(paper, scale)
    with _RENDER_LOCK:
        image = _render(receipt, paper - 2 * side, theme, lead, columns)
    if not side:
        return image
    page = Image.new("1", (paper, image.height), 1)
    page.paste(image, (side, 0))
    return page


def _render(
    receipt: Receipt, width: int, theme: Theme, lead: int, columns: int
) -> Image.Image:
    """``receipt`` ``width`` dots wide, set in ``theme``'s sizes."""
    if columns > 1:
        return _render_columns(receipt, width, theme, lead, columns)
    out = _Layout(width, theme=theme)
    if receipt.title:
        out.text(receipt.title.upper(), theme.title, bold=True, align="center")
        out.add(out.gap // 2)
        out.rule(4)
        out.add(out.gap)
    for element in receipt.elements:
        _layout_element(out, element)
    if receipt.stamp:
        out.rule(2)
        out.add(out.gap // 2)
        out.text(receipt.stamp, theme.small, align="center")
    return out.image()


def _full_width(element: Any) -> bool:
    if isinstance(element, (Heading, Rule, Ruler, QrCode, QrItem, Picture)):
        return True
    return isinstance(element, Text) and element.align != "left"


def _render_columns(
    receipt: Receipt, width: int, theme: Theme, lead: int, columns: int
) -> Image.Image:
    """Column layout: full-width pieces stacked with column bands."""
    pieces: list[Image.Image] = []
    full = _Layout(width, theme=theme, pad=False)
    run: list[Element] = []

    def flush_full() -> None:
        nonlocal full
        if full.y:
            pieces.append(full.canvas())
        full = _Layout(width, theme=theme, pad=False)

    def flush_run() -> None:
        if run:
            flush_full()
            pieces.extend(_column_bands(run, width, theme, columns))
            run.clear()

    if receipt.title:
        full.text(receipt.title.upper(), theme.title, bold=True, align="center")
        full.add(full.gap // 2)
        full.rule(4)
        full.add(full.gap)
    for index, element in enumerate(receipt.elements):
        if index < lead or _full_width(element):
            flush_run()
            _layout_element(full, element)
        else:
            run.append(element)
    flush_run()
    if receipt.stamp:
        full.rule(2)
        full.add(full.gap // 2)
        full.text(receipt.stamp, theme.small, align="center")
    flush_full()

    margin = theme.margin
    height = margin * 2 + sum(piece.height for piece in pieces)
    canvas = Image.new("L", (width, max(1, height)), 255)
    y = margin
    for piece in pieces:
        canvas.paste(piece, (0, y))
        y += piece.height
    return canvas.convert("1", dither=Image.Dither.NONE)


def _column_bands(
    elements: list[Element], width: int, theme: Theme, columns: int
) -> list[Image.Image]:
    """Lay ``elements`` out in ``columns`` side-by-side columns, balanced.

    Text flows down each column and continues at the top of the next;
    splits fall between lines. Longer runs become several bands, each at
    most :data:`COLUMN_BAND_MAX_PX` tall, read one after the other.
    """
    gutter = theme.margin
    column_w = (width - gutter * (columns - 1)) // columns
    column = _Layout(column_w, theme=theme, pad=False)
    for element in elements:
        _layout_element(column, element)
    items = column.items()
    if not items:
        return []
    total = sum(height for height, _paint in items)
    bands = max(1, math.ceil(total / (columns * COLUMN_BAND_MAX_PX)))
    groups: list[list[tuple[int, Paint]]] = [[] for _ in range(bands)]
    used = 0
    for item in items:  # fill bands in order, each to an equal share
        index = min(bands - 1, int(used * bands / total))
        groups[index].append(item)
        used += item[0]
    out = []
    for number, group in enumerate(group for group in groups if group):
        if number:
            out.append(_band_break(width, theme))
        out.append(_band(group, width, column_w, columns))
    return out


def _split_columns(heights: list[int], columns: int) -> list[int]:
    """Cut points that split ``heights`` into ``columns`` runs in order.

    Each column, left to right, ends where the taller of it and the best
    split of what remains is shortest; ties go to the longer column, so
    earlier columns keep the extra lines when the runs cannot be equal.
    """
    cuts, start = [], 0
    for column in range(columns - 1):
        rest = columns - 1 - column
        best, best_cost, height = start, None, 0
        for end in range(start, len(heights) + 1):
            if end > start:
                height += heights[end - 1]
            cost = max(height, _tallest_column(heights[end:], rest))
            if best_cost is None or cost <= best_cost:
                best, best_cost = end, cost
            if height >= best_cost:
                break  # longer only gets taller
        cuts.append(best)
        start = best
    return cuts


def _tallest_column(heights: list[int], columns: int) -> int:
    """The shortest possible tallest column when ``heights`` is split in
    order into ``columns`` runs."""

    def fits(cap: int) -> bool:
        used, height = 1, 0
        for value in heights:
            if height + value > cap:
                used, height = used + 1, 0
            height += value
        return used <= columns

    low, high = max(heights, default=0), sum(heights)
    while low < high:
        mid = (low + high) // 2
        if fits(mid):
            high = mid
        else:
            low = mid + 1
    return low


def _band(
    items: list[tuple[int, Paint]], width: int, column_w: int, columns: int
) -> Image.Image:
    heights = [height for height, _paint in items]
    bounds = [0, *_split_columns(heights, columns), len(items)]
    groups = [items[a:b] for a, b in zip(bounds, bounds[1:], strict=False)]
    tallest = max(sum(height for height, _paint in group) for group in groups)
    band = Image.new("L", (width, max(1, tallest)), 255)
    step = (width - column_w) / (columns - 1)
    for number, group in enumerate(groups):
        column = Image.new("L", (column_w, band.height), 255)
        draw = ImageDraw.Draw(column)
        y = 0
        for height, paint in group:
            paint(draw, y)
            y += height
        band.paste(column, (round(number * step), 0))
    if columns == 2:
        mid = width // 2 - COLUMN_RULE_PX // 2
        ImageDraw.Draw(band).rectangle(
            [mid, 0, mid + COLUMN_RULE_PX - 1, band.height - 1], fill=0
        )
    return band


def _band_break(width: int, theme: Theme) -> Image.Image:
    """A dotted line between bands: read on below."""
    height = theme.body
    piece = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(piece)
    mid = height // 2
    for x in range(theme.margin, width - theme.margin, 8):
        draw.rectangle([x, mid - 1, x + 2, mid + 1], fill=0)
    return piece


SEPARATOR_HEIGHT = 48


def render_total_image(images: Sequence[Image.Image]) -> Image.Image | None:
    """Stack receipt images with a dashed cut line between them."""
    if not images:
        return None
    width = max(image.width for image in images)
    height = sum(image.height for image in images)
    height += SEPARATOR_HEIGHT * (len(images) - 1)
    total = Image.new("1", (width, height), 1)
    draw = ImageDraw.Draw(total)
    y = 0
    for index, image in enumerate(images):
        if index:
            mid = y + SEPARATOR_HEIGHT // 2
            for x in range(0, width, 24):
                draw.rectangle([x, mid - 1, x + 13, mid + 1], fill=0)
            y += SEPARATOR_HEIGHT
        total.paste(image, (0, y))
        y += image.height
    return total


def to_png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", dpi=(203, 203))
    return buffer.getvalue()


def test_receipt(now: datetime | None = None) -> Receipt:
    """The printer test page: fonts, a rule, a full-width ruler, and bars."""
    return Receipt(
        "GPTA printer test",
        (
            Heading("Fonts"),
            Text("Small: the quick brown fox jumps over the lazy dog.", size="small"),
            Text("Body: the quick brown fox jumps over the lazy dog."),
            Text("Bold body text", bold=True),
            Text("Large text", size="large"),
            Text("Unicode: café, naïve, 25°C, €5, — “quotes”"),
            Rule(),
            Text("Ruler: a tick every 1 mm, long every 10 mm.", size="small"),
            Ruler(),
            BarChart(
                (("one", 1), ("two", 2), ("three", 3), ("full", 4)),
                title="Bars",
            ),
            Text("If you can read this, printing works.", align="center"),
        ),
        _utc(now).strftime("%Y-%m-%d %H:%M UTC"),
    )
