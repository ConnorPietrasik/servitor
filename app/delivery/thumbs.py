"""Thumbnails — a derived, disposable view of a picture a session produced.

A thumbnail is NOT stored content. It is drawn from bytes the app already
gates and already hashes, on the one request that shows it, and remembered in
this process only. So there is no thumb to GC, nothing new on the state
volume, and no second copy of a byte the blob store holds.

What the browser keeps is a CACHE, never a store: every answer is ETag'd and
revalidated, nothing is pinned, so a thumb cannot outlive the file it came
from by more than the one request in flight.

The route's gate is the download's gate (:meth:`SessionFiles.outbox_path`,
:meth:`SessionFiles.upload_path`) and never a softer one — a thumbnail is a
read of session bytes on the human's behalf, so root reads only the inodes
the session owns (DESIGN.md, "Root reads a session file only if the session
owns it"). Nothing here resolves a path: the caller hands over a file the
gate already admitted.

What is bounded here bounds the APP, not the agent: one small picture per
request, a remembered-view cache with an end, and the decode ceiling below.
The agent's file is still listed, downloaded, kept and zipped whole — this
module draws a view of it (DESIGN.md, "No caps").
"""
from __future__ import annotations

import io
import threading
from collections import OrderedDict

from PIL import Image, ImageOps

#: The longest edge, in pixels. A thumb is a thumb: the row shows it small and
#: the tap serves the FULL bytes through the download route, so drawing it
#: small costs nothing. Presentation, not policy.
THUMB_MAX_EDGE = 256

_THUMB_QUALITY = 78

#: How many thumbs this process remembers — a cache bound in the same breath
#: as the sha/MIME caches (``app.delivery.store``). An evicted thumb's bytes
#: are still on disk and one decode away, and the browser revalidates rather
#: than pinning, so the bound costs a re-decode and nothing else.
_THUMB_CACHE_MAX = 64

_THUMBS: "OrderedDict[tuple[str, int], bytes]" = OrderedDict()
_THUMB_LOCK = threading.Lock()


class ThumbError(RuntimeError):
    """This file has no picture to draw: not something Pillow can read (an
    SVG, a HEIC with no decoder behind it, a truncated or corrupt file). The
    route answers 406 and the row keeps its meters — a file with no thumbnail
    is not a file the app failed to serve."""


# The decode ceiling is Pillow's own (``MAX_IMAGE_PIXELS``, and twice that for
# the hard error), and it is the APP's memory bound: a source declaring 400 MP
# is a gigabyte of RAM however small the file on disk is. It gets its own case
# rather than folding into "not a picture" — a decoder that arrives might draw
# a source past the ceiling, and a corrupt file never will.
class TooLarge(ThumbError):
    """A picture this process will not allocate for: real, but past the decode
    ceiling. Reported apart from its base because the two have different
    remedies — this one is a bound this build chose and a decoder or a raised
    ceiling could lift it, the other is a file that will never draw."""


def thumb_cached(key: tuple[str, int]) -> bytes | None:
    """A remembered thumb, read-only. The key is ``(bytes-identity,
    max_edge)``: the drawn size is part of the answer."""
    with _THUMB_LOCK:
        return _THUMBS.get(key)


def remember(key: tuple[str, int], data: bytes) -> None:
    with _THUMB_LOCK:
        _THUMBS[key] = data
        _THUMBS.move_to_end(key)
        while len(_THUMBS) > _THUMB_CACHE_MAX:
            _THUMBS.popitem(last=False)  # FIFO: the least recently drawn first


def thumb_for(
    path: str, key: str, alias: str | None = None, max_edge: int = THUMB_MAX_EDGE
) -> bytes:
    """The picture's thumbnail: remembered bytes, or ONE decode of ``path``.

    ``key`` names the BYTES (the sha256 the listing computed, or the version's
    size+mtime while that hash is still in flight). Keying on the bytes and
    not the path is the point: the same picture under two names is drawn
    once, and a rewrite of one name never serves the other version's view.
    The cache entry is ``(key, max_edge)`` — two ceilings never share one.

    ``alias`` is a name these same bytes were filed under by an earlier
    lookup — the version's size+mtime, while its sha was still in flight. A
    hit there is re-filed under ``key``, so the sha landing costs no second
    decode. The alias entry is LEFT in place on purpose: a request racing the
    hash still asks by the old name, and dropping it would make that one pay
    for a decode the process has already done.
    """
    ck = (key, max_edge)
    hit = thumb_cached(ck)
    if hit is not None:
        return hit
    if alias:
        hit = thumb_cached((alias, max_edge))
        if hit is not None:
            remember(ck, hit)
            return hit
    data = render(path, max_edge)
    remember(ck, data)
    return data


def render(path: str, max_edge: int = THUMB_MAX_EDGE) -> bytes:
    """One decode of ``path`` into a small JPEG.

    Every output is a JPEG on white whatever went in, so the route has one
    media type and the UI one shape to lay out; a format with no decoder here
    raises :class:`ThumbError` rather than answering something wrong.
    """
    try:
        with Image.open(path) as im:
            # draft() scales inside the decoder (1/2, 1/4, 1/8 of the source),
            # so a 12 MP photo costs a fraction of a full decode. A no-op for
            # every other format, which pays for the picture once either way.
            im.draft("RGB", (max_edge, max_edge))
            # a phone photo's orientation is metadata: draw it the way the
            # pixels are meant to be seen, not the way they are stored
            im = ImageOps.exif_transpose(im)
            im.thumbnail((max_edge, max_edge))
            buf = io.BytesIO()
            _flatten(im).save(buf, "JPEG", quality=_THUMB_QUALITY, optimize=True)
            return buf.getvalue()
    except Image.DecompressionBombError as e:
        # the ceiling, not a verdict on the file — see :class:`TooLarge`
        raise TooLarge(str(e)) from e
    except (OSError, ValueError) as e:
        # an unreadable file is an OSError (UnidentifiedImageError included);
        # a broken palette or mode is a ValueError
        raise ThumbError(str(e)) from e


def _flatten(im: Image.Image) -> Image.Image:
    """RGB with transparency laid on WHITE — what a viewer shows behind a
    transparent PNG. Dropping the alpha instead would render it black, which
    is a different picture."""
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        flat = Image.new("RGB", rgba.size, (255, 255, 255))
        flat.paste(rgba, mask=rgba.getchannel("A"))
        return flat
    return im.convert("RGB")
