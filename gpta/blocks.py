"""Receipt block kinds: the data a module returns from ``fetch()``.

Every kind is a small frozen dataclass that converts to and from plain JSON
(:func:`to_dict` / :func:`from_dict`), so receipts can be saved in the
database and, later, sent over IPC. New kinds are added by defining a
dataclass with a ``kind`` and registering it in :data:`KINDS`; the renderer
then needs a layout function for it.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from typing import Any, ClassVar

ALIGNS = ("left", "center", "right")
#: Deepest ``indent`` a block may have (levels, each drawn with a bar).
MAX_INDENT = 4


def _indent(value: Any, name: str) -> int:
    if type(value) is not int or not 0 <= value <= MAX_INDENT:
        raise ValueError(f"{name} must be a whole number from 0 to {MAX_INDENT}")
    return value


SIZES = ("small", "body", "large", "huge")

#: Page layouts: body text in one, two or three columns.
LAYOUTS = ("single", "double", "triple")
#: Print sizes for a whole receipt: the body text size in px on 80 mm paper.
#: Everything else on the receipt scales with it.
PRINT_SIZES = {
    "tiny": 12,
    "small": 16,
    "compact": 20,
    "body": 24,
    "large": 30,
    "huge": 36,
}


def _str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string, not {type(value).__name__}")
    return value


def _choice(value: Any, name: str, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise ValueError(f"{name} must be one of {', '.join(choices)}")
    return value


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    return value


@dataclass(frozen=True)
class Block:
    """A titled section: an optional heading over lines of body text."""

    kind: ClassVar[str] = "block"

    title: str
    lines: tuple[str, ...]
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _str(self.title, "Block.title")
        if isinstance(self.lines, str):
            raise TypeError("Block.lines must be a sequence of strings, not a string")
        object.__setattr__(self, "lines", tuple(self.lines))
        for line in self.lines:
            _str(line, "Block.lines[]")


@dataclass(frozen=True)
class Heading:
    """A large bold heading."""

    kind: ClassVar[str] = "heading"

    text: str

    def __post_init__(self) -> None:
        _str(self.text, "Heading.text")


@dataclass(frozen=True)
class Text:
    """A wrapped paragraph. ``size`` is small, body, large, or huge.

    ``bold_spans`` sets parts of the text in bold: ``(start, end)`` character
    ranges, end exclusive, like slices of ``text``. ``indent`` moves the
    text in by that many levels, each marked with a vertical bar down the
    left, for replies and other nested text.
    """

    kind: ClassVar[str] = "text"

    text: str
    size: str = "body"
    bold: bool = False
    align: str = "left"
    bold_spans: tuple[tuple[int, int], ...] = ()
    indent: int = 0

    def __post_init__(self) -> None:
        _str(self.text, "Text.text")
        _indent(self.indent, "Text.indent")
        _choice(self.size, "Text.size", SIZES)
        _choice(self.align, "Text.align", ALIGNS)
        if not isinstance(self.bold, bool):
            raise TypeError("Text.bold must be true or false")
        if isinstance(self.bold_spans, str):
            raise TypeError("Text.bold_spans must be a list of [start, end] pairs")
        spans = []
        for span in self.bold_spans:
            if (
                isinstance(span, str)
                or len(span) != 2
                or not all(type(n) is int for n in span)
            ):
                raise TypeError("Text.bold_spans must be a list of [start, end] pairs")
            start, end = span
            if not 0 <= start < end <= len(self.text):
                raise ValueError("Text.bold_spans must fall inside the text")
            spans.append((start, end))
        object.__setattr__(self, "bold_spans", tuple(spans))


@dataclass(frozen=True)
class Rule:
    """A horizontal line across the paper; ``heavy`` makes it thicker."""

    kind: ClassVar[str] = "rule"

    heavy: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.heavy, bool):
            raise TypeError("Rule.heavy must be true or false")


@dataclass(frozen=True)
class KeyValue:
    """One row: ``label`` on the left, ``value`` right-aligned."""

    kind: ClassVar[str] = "key_value"

    label: str
    value: str

    def __post_init__(self) -> None:
        _str(self.label, "KeyValue.label")
        _str(self.value, "KeyValue.value")


@dataclass(frozen=True)
class Checkbox:
    """A to-do row: a drawn box, ``text`` beside it, an optional right-aligned
    ``value`` (e.g. a due date), and an optional small ``note`` underneath."""

    kind: ClassVar[str] = "checkbox"

    text: str
    checked: bool = False
    value: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        _str(self.text, "Checkbox.text")
        _str(self.value, "Checkbox.value")
        _str(self.note, "Checkbox.note")
        if not isinstance(self.checked, bool):
            raise TypeError("Checkbox.checked must be true or false")


@dataclass(frozen=True)
class Bar:
    """One bar of a :class:`BarChart`. ``display`` overrides the value text."""

    label: str
    value: float
    display: str = ""

    def __post_init__(self) -> None:
        _str(self.label, "Bar.label")
        _number(self.value, "Bar.value")
        _str(self.display, "Bar.display")


@dataclass(frozen=True)
class BarChart:
    """Horizontal bars, longest = ``max_value`` (default: the largest value)."""

    kind: ClassVar[str] = "bar_chart"

    bars: tuple[Bar, ...]
    title: str = ""
    max_value: float | None = None

    def __post_init__(self) -> None:
        bars = tuple(
            bar if isinstance(bar, Bar) else Bar(*bar) for bar in self.bars or ()
        )
        object.__setattr__(self, "bars", bars)
        _str(self.title, "BarChart.title")
        if self.max_value is not None:
            _number(self.max_value, "BarChart.max_value")


#: Longest text a :class:`QrCode` may hold; long URLs still scan at this size.
QR_MAX_CHARS = 1000


@dataclass(frozen=True)
class QrCode:
    """A centred QR code for ``data``, usually a URL."""

    kind: ClassVar[str] = "qr"

    data: str

    def __post_init__(self) -> None:
        _str(self.data, "QrCode.data")
        if not self.data:
            raise ValueError("QrCode.data must not be empty")
        if len(self.data) > QR_MAX_CHARS:
            raise ValueError(f"QrCode.data must be at most {QR_MAX_CHARS} characters")


#: Which side of a :class:`QrItem` its code sits on.
QR_SIDES = ("left", "right")
#: :class:`QrItem` code widths, in dots at 203 dpi (about 15, 20 and 25 mm).
QR_SIZES = {"small": 120, "medium": 160, "large": 200}


@dataclass(frozen=True)
class QrItem:
    """One row of a list: text with a QR code for ``data`` beside it.

    ``title`` prints bold, with ``label`` (a number, say) before it and
    ``note`` in small text underneath. ``side`` is the code's side of the
    paper and ``qr`` its size, one of :data:`QR_SIZES`. ``indent`` is as for
    :class:`Text`.
    """

    kind: ClassVar[str] = "qr_item"

    data: str
    title: str
    note: str = ""
    label: str = ""
    side: str = "right"
    qr: str = "medium"
    indent: int = 0

    def __post_init__(self) -> None:
        _indent(self.indent, "QrItem.indent")
        _str(self.data, "QrItem.data")
        if not self.data:
            raise ValueError("QrItem.data must not be empty")
        if len(self.data) > QR_MAX_CHARS:
            raise ValueError(f"QrItem.data must be at most {QR_MAX_CHARS} characters")
        _str(self.title, "QrItem.title")
        _str(self.note, "QrItem.note")
        _str(self.label, "QrItem.label")
        _choice(self.side, "QrItem.side", QR_SIDES)
        _choice(self.qr, "QrItem.qr", tuple(QR_SIZES))


#: Longest :class:`Picture` data, in base64 characters (about 1.5 MB).
PICTURE_MAX_CHARS = 2_000_000


@dataclass(frozen=True)
class Picture:
    """A picture, printed in dots across the width (smaller pictures at up
    to twice their size), with an optional ``caption`` in small text under it.

    ``data`` is the picture as base64 JPEG or PNG. The host keeps it grey and
    at most 576 dots wide (``dither.encode_picture`` makes one from any
    image); it is dithered when the receipt is rendered, with the operator's
    image settings, so it prints at its best whatever the paper.
    """

    kind: ClassVar[str] = "picture"

    data: str
    caption: str = ""

    def __post_init__(self) -> None:
        _str(self.data, "Picture.data")
        _str(self.caption, "Picture.caption")
        if not self.data:
            raise ValueError("Picture.data must not be empty")
        if len(self.data) > PICTURE_MAX_CHARS:
            raise ValueError(
                f"Picture.data must be at most {PICTURE_MAX_CHARS} characters"
            )


@dataclass(frozen=True)
class PictureRef:
    """A picture still to be fetched from ``url``: made by the web page
    reader and Markdown, and replaced by a :class:`Picture` (or dropped)
    before rendering. Never saved or rendered itself."""

    url: str
    caption: str = ""


#: Everything a module may return from ``fetch()``.
Element = (
    Block
    | Heading
    | Text
    | Rule
    | KeyValue
    | Checkbox
    | BarChart
    | QrCode
    | QrItem
    | Picture
)

KINDS: dict[str, type] = {
    cls.kind: cls
    for cls in (
        Block,
        Heading,
        Text,
        Rule,
        KeyValue,
        Checkbox,
        BarChart,
        QrCode,
        QrItem,
        Picture,
    )
}


def lead_of(elements: Any) -> int:
    """How many leading elements form the header: everything up to and
    including the first heavy rule, or 0 if there is none."""
    for index, element in enumerate(elements):
        if isinstance(element, Rule) and element.heavy:
            return index + 1
    return 0


@dataclass(frozen=True)
class Document:
    """Blocks plus how to set them on the paper.

    ``fetch()`` may return one instead of a plain list. ``layout`` is one of
    :data:`LAYOUTS` and ``size`` one of :data:`PRINT_SIZES`; leave either as
    ``None`` to use the operator's default for module output. The operator
    can also override both per module. In a column layout the first ``lead``
    blocks stay full width, as do headings, rules, QR codes, QR items and
    centred text; by default (``None``) the lead is everything up to the first heavy
    rule.
    """

    elements: tuple[Element, ...]
    layout: str | None = None
    size: str | None = None
    lead: int | None = None

    def __post_init__(self) -> None:
        if isinstance(self.elements, (str, dict)) or not hasattr(
            self.elements, "__iter__"
        ):
            raise TypeError("Document.elements must be a list of blocks")
        object.__setattr__(self, "elements", tuple(self.elements))
        if self.layout is not None:
            _choice(self.layout, "Document.layout", LAYOUTS)
        if self.size is not None:
            _choice(self.size, "Document.size", tuple(PRINT_SIZES))
        if self.lead is not None and (type(self.lead) is not int or self.lead < 0):
            raise ValueError("Document.lead must be a whole number, 0 or more")


def text_of(element: Element) -> str:
    """The text an element prints."""
    if isinstance(element, Block):
        return element.title + "".join(element.lines)
    if isinstance(element, (Heading, Text)):
        return element.text
    if isinstance(element, KeyValue):
        return element.label + element.value
    if isinstance(element, Checkbox):
        return element.text + element.value + element.note
    if isinstance(element, BarChart):
        return element.title + "".join(bar.label for bar in element.bars)
    if isinstance(element, QrItem):
        return element.label + element.title + element.note
    if isinstance(element, Picture):
        return element.caption
    return ""


def size_of(element: Element) -> int:
    """What ``max_chars`` counts: the text, plus one per rule and per bar."""
    extra = 1 if isinstance(element, Rule) else 0
    if isinstance(element, BarChart):
        extra = len(element.bars)
    return len(text_of(element)) + extra


def _jsonable(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return {}


def to_dict(element: Element) -> dict[str, Any]:
    """Plain JSON for ``element``, tagged with its ``kind``."""
    if type(element) not in KINDS.values():
        raise TypeError(f"not a receipt block: {type(element).__name__}")
    data: dict[str, Any] = {"kind": element.kind}
    for item in fields(element):
        value = getattr(element, item.name)
        if item.name == "lines":
            value = list(value)
        elif item.name == "bars":
            value = [
                {"label": bar.label, "value": bar.value, "display": bar.display}
                for bar in value
            ]
        elif item.name == "meta":
            value = _jsonable(value)
        elif item.name == "bold_spans":
            if not value:
                continue  # plain text stays as it was saved before spans
            value = [list(span) for span in value]
        elif item.name == "indent" and not value:
            continue  # as blocks were saved before they could be indented
        data[item.name] = value
    return data


def _set_fields(value: Any) -> Any:
    """``value``'s fields that differ from their defaults, for hashing."""
    if not is_dataclass(value) or isinstance(value, type):
        return str(value)
    data: dict[str, Any] = {"": getattr(value, "kind", type(value).__name__)}
    for item in fields(value):
        current = getattr(value, item.name)
        if item.default is not MISSING:
            default = item.default
        elif item.default_factory is not MISSING:
            default = item.default_factory()
        else:
            default = MISSING
        if default is MISSING or current != default:
            data[item.name] = current
    return data


def fingerprint(elements: Any) -> str:
    """A hash of ``elements`` for telling whether content has changed.

    Only fields set to something other than their default count, so the
    hash of the same content stays the same when a later version gives a
    block kind a new optional field.
    """
    raw = json.dumps(
        [_set_fields(element) for element in elements],
        default=_set_fields,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def from_dict(data: Any) -> Element:
    """Rebuild an element from :func:`to_dict` output; raises ValueError."""
    if not isinstance(data, dict):
        raise ValueError("block must be an object")
    cls = KINDS.get(data.get("kind"))
    if cls is None:
        raise ValueError(f"unknown block kind: {data.get('kind')!r}")
    names = {item.name for item in fields(cls)}
    kwargs = {key: value for key, value in data.items() if key in names}
    try:
        if cls is Block:
            kwargs["lines"] = tuple(kwargs.get("lines") or ())
            if not isinstance(kwargs.get("meta", {}), dict):
                kwargs["meta"] = {}
        elif cls is BarChart:
            raw = kwargs.get("bars")
            if not isinstance(raw, list) or not all(isinstance(b, dict) for b in raw):
                raise ValueError("bar_chart.bars must be a list of objects")
            kwargs["bars"] = tuple(
                Bar(b.get("label"), b.get("value"), b.get("display", "")) for b in raw
            )
        return cls(**kwargs)
    except TypeError as exc:
        raise ValueError(str(exc)) from exc
