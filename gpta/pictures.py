"""Pictures for printing: fetched from the web, or uploaded from the console.

:func:`resolve` replaces the :class:`~gpta.blocks.PictureRef` blocks the
reader and Markdown leave in a list with :class:`~gpta.blocks.Picture`
blocks, fetching several at once through :func:`gpta.reader.fetch_picture`
(public addresses only) and dropping any that fail. :class:`Uploads` keeps
pictures added on the Instant tab, so a preview and its print use the same
picture without sending it again.
"""

from __future__ import annotations

import base64
import binascii
import io
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

from . import dither, reader
from .blocks import Element, Picture, PictureRef

#: Pictures fetched at once (more and sites start refusing with HTTP 429),
#: and the longest a page's pictures may take.
WORKERS = 3
#: Wait before the one retry of a picture a site refused as too many.
RETRY_SECONDS = 1.5
DEADLINE_SECONDS = 30.0
#: Fetched pictures kept, by URL, so previewing again is quick.
CACHE_SIZE = 64
#: Largest picture accepted from the console, decoded.
MAX_UPLOAD_BYTES = 768 * 1024

Fetcher = Callable[[str], bytes]


class PictureError(ValueError):
    pass


def load(raw: bytes) -> Picture:
    """A :class:`Picture` from the bytes of an image file."""
    try:
        image = Image.open(io.BytesIO(raw))
        if image.width * image.height > dither.MAX_SOURCE_PIXELS:
            raise PictureError("picture has too many pixels")
        image.seek(0)  # the first frame of an animation
        image.load()
        return Picture(dither.encode_picture(image))
    except PictureError:
        raise
    except Image.DecompressionBombError as exc:
        raise PictureError("picture has too many pixels") from exc
    except (UnidentifiedImageError, OSError, EOFError) as exc:
        raise PictureError("not a picture GPTA can read") from exc
    except ValueError as exc:  # too small, or too large, to print
        raise PictureError(str(exc)) from exc


def from_data_url(data: str, max_bytes: int = MAX_UPLOAD_BYTES) -> Picture:
    """A :class:`Picture` from a ``data:`` URL (or bare base64)."""
    if not isinstance(data, str) or not data:
        raise PictureError("no picture given")
    if data.startswith("data:"):
        data = data.partition(",")[2]
    if len(data) > max_bytes * 4 // 3 + 4:
        raise PictureError(f"picture is too large ({max_bytes // 1024} KB at most)")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PictureError("not a picture GPTA can read") from exc
    return load(raw)


@dataclass
class Stats:
    """How a :func:`resolve` went: pictures found, and how many printed."""

    found: int = 0
    loaded: int = 0

    @property
    def failed(self) -> int:
        return self.found - self.loaded


class _Cache:
    def __init__(self, size: int):
        self.size = size
        self.items: OrderedDict[str, Picture] = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key: str) -> Picture | None:
        with self.lock:
            if key in self.items:
                self.items.move_to_end(key)
            return self.items.get(key)

    def put(self, key: str, value: Picture) -> None:
        with self.lock:
            self.items[key] = value
            self.items.move_to_end(key)
            while len(self.items) > self.size:
                self.items.popitem(last=False)


_fetched = _Cache(CACHE_SIZE)


def _get(url: str, fetcher: Fetcher) -> Picture:
    cached = _fetched.get(url)
    if cached is not None:
        return cached
    if url.startswith("data:"):
        picture = from_data_url(url, reader.MAX_PICTURE_BYTES)
    else:
        try:
            try:
                raw = fetcher(url)
            except reader.ReaderError as exc:
                if exc.status != 429:
                    raise
                time.sleep(RETRY_SECONDS)
                raw = fetcher(url)
            picture = load(raw)
        except reader.ReaderError as exc:
            raise PictureError(str(exc)) from exc
    _fetched.put(url, picture)
    return picture


def resolve(
    elements: Sequence[Element | PictureRef],
    fetcher: Fetcher = reader.fetch_picture,
    *,
    deadline: float = DEADLINE_SECONDS,
    log: Callable[[str], None] | None = None,
) -> tuple[list[Element], Stats]:
    """``elements`` with every :class:`PictureRef` fetched into a
    :class:`Picture`, or dropped if it cannot be (too slow, too small, not a
    picture). Several are fetched at once."""
    refs = [item for item in elements if isinstance(item, PictureRef)]
    stats = Stats(found=len(refs))
    if not refs:
        return list(elements), stats
    results: dict[int, Picture] = {}
    started = time.monotonic()
    pool = ThreadPoolExecutor(max_workers=min(WORKERS, len(refs)))
    try:
        futures = {id(ref): pool.submit(_get, ref.url, fetcher) for ref in refs}
        for ref in refs:
            remaining = deadline - (time.monotonic() - started)
            try:
                picture = futures[id(ref)].result(timeout=max(0.0, remaining))
            except Exception as exc:  # noqa: BLE001 - any failure drops one picture
                if log:
                    log(
                        f"picture skipped: {ref.url[:120]}: {exc or type(exc).__name__}"
                    )
                continue
            results[id(ref)] = Picture(picture.data, ref.caption)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    out: list[Element] = []
    for item in elements:
        if isinstance(item, PictureRef):
            picture = results.get(id(item))
            if picture is None:
                continue
            stats.loaded += 1
            out.append(picture)
        else:
            out.append(item)
    return out, stats


class Uploads:
    """Pictures added on the Instant tab, by id, newest kept."""

    def __init__(self, size: int = 24):
        self._cache = _Cache(size)

    def add(self, data: str) -> tuple[str, Picture]:
        picture = from_data_url(data)
        key = secrets.token_hex(8)
        self._cache.put(key, picture)
        return key, picture

    def get(self, key: str) -> Picture:
        picture = self._cache.get(key) if isinstance(key, str) else None
        if picture is None:
            raise PictureError("a picture is no longer loaded; add it again")
        return picture
