"""Unit: a thumbnail is a view of a file, never a second copy of it.

The picture an image row shows is drawn on the request that shows it and
remembered in the process only, so what these tests pin is the properties
that make that safe rather than merely cheap:

- the bytes are the identity. Two names for one picture draw once; a rewrite
  of one name draws the NEW picture, never the old version's view (the
  ETag moves with the sha, so a revalidating client cannot be told the old
  version is still current either). One version MAY wear two names at once —
  the sha, and its size+mtime while that hash is in flight — and both must
  revalidate, or the sha landing costs a client a second full picture;
- nothing is pinned. A view of a session's bytes is revalidated, never held
  for a max-age, so no thumbnail outlives the session on a disk nobody can
  tell to drop;
- the gate is the download's. A thumbnail reaches exactly the files the
  download would serve — a foreign inode, a planted link, an escaping path
  are a 404, never a picture of somebody else's bytes;
- a file with no picture is not a failure: 406 and the row keeps its
  meters, and the file is still downloadable whole; and a picture past the
  decode ceiling says so rather than passing itself off as a corrupt file;
- the app's own work is bounded (one decode per remembered version, a cache
  with an end) while the agent's file is not: a big picture still downloads
  whole.
"""
from __future__ import annotations

import io
import os
import time
from pathlib import Path

import pytest
from PIL import Image

from unit._filesapp import make_client, slot_identity, upload
from app.delivery import thumbs

FOREIGN_UID = 0xFFFFFFFF  # no file in a test tree can be owned by this

RED = (200, 20, 20)
BLUE = (20, 20, 200)


def _shows(px, color) -> bool:
    """Does this pixel show ``color``? A thumbnail is a lossy view, so the
    comparison carries JPEG's rounding rather than demanding an exact match."""
    return all(abs(a - b) <= 4 for a, b in zip(px[:3], color))


@pytest.fixture(autouse=True)
def _fresh_thumb_cache(monkeypatch):
    """The thumb cache is process-global and keyed by BYTES, so two tests
    drawing the same picture would share one entry and any decode count would
    measure the neighbour. Every test starts with an empty cache."""
    from collections import OrderedDict

    monkeypatch.setattr(thumbs, "_THUMBS", OrderedDict())


def _png(color=RED, size=(640, 480)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _write(root: Path, rel: str, body: bytes) -> None:
    """An artifact in the session's outbox, with an mtime that cannot collide
    with a previous version's (the version key is size+mtime)."""
    p = root / "outbox" / "s1" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(body)
    os.utime(p, ns=(time.time_ns(), time.time_ns() + 1_000_000))


def _settle(timeout: float = 10.0) -> None:
    """Wait for the store's background pass: a row's sha is null until it
    lands, and the sha is what names a thumbnail."""
    import app.delivery.store as store_mod

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not store_mod._SHA_PENDING:
            return
        time.sleep(0.02)
    pytest.fail("the store's background pass never drained")


def _thumb(c, rel: str, **kw):
    return c.get(f"/api/v1/sessions/s1/thumbs/outbox/{rel}", **kw)


# ---------------------------------------------------------------------- #
# the picture
# ---------------------------------------------------------------------- #


def test_a_picture_row_gets_a_thumbnail(tmp_path):
    c, _state, root = make_client(tmp_path)
    _write(root, "shot.png", _png())
    c.get("/api/v1/sessions/s1/files")  # the listing drives the hash+sniff pass
    _settle()
    sha = c.get("/api/v1/sessions/s1/files").json()["outbox"][0]["sha256"]

    r = _thumb(c, "shot.png")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    # the sha names it: the client revalidates by it, so an unchanged version
    # costs a 304 instead of a picture
    assert r.headers["etag"] == f'"{sha}"'

    out = Image.open(io.BytesIO(r.content))
    assert out.format == "JPEG"
    assert max(out.size) <= thumbs.THUMB_MAX_EDGE
    # and it is this picture, not a placeholder
    assert _shows(out.getpixel((out.width // 2, out.height // 2)), RED)


def test_no_version_is_pinned(tmp_path):
    """A thumbnail is a view of another session's bytes, so the client must
    ask before showing it again: no max-age, no `immutable`, ever. Revalidating
    is what makes the durable tier the disk the FILE is on and not a copy of
    the view."""
    c, _state, root = make_client(tmp_path)
    _write(root, "shot.png", _png())
    c.get("/api/v1/sessions/s1/files")
    _settle()
    r = _thumb(c, "shot.png")
    assert r.status_code == 200
    cc = r.headers["cache-control"]
    assert cc == "private, no-cache"
    assert "max-age" not in cc and "immutable" not in cc


def test_a_known_version_revalidates_without_bytes(tmp_path):
    c, _state, root = make_client(tmp_path)
    _write(root, "shot.png", _png())
    c.get("/api/v1/sessions/s1/files")
    _settle()
    first = _thumb(c, "shot.png")
    again = _thumb(c, "shot.png", headers={"if-none-match": first.headers["etag"]})
    assert again.status_code == 304
    assert again.content == b""


def test_the_sha_landing_does_not_cost_a_second_picture(tmp_path):
    """One version, two names. A version drawn while its sha is still in
    flight is filed under its own size+mtime; when the hash lands, the client
    holding THAT name must still get a 304 — the transition is the store's
    business, not the phone's.

    The ask comes before any listing on purpose: a listing queues the hash,
    so list-then-thumb races the pass and would pass by luck when the hash
    wins. Asking first reaches the same state deterministically — nothing has
    hashed this version yet — which is the state a fast client races into.
    """
    c, _state, root = make_client(tmp_path)
    _write(root, "shot.png", _png())

    early = _thumb(c, "shot.png")
    assert early.status_code == 200

    c.get("/api/v1/sessions/s1/files")  # now the background pass runs
    _settle()
    sha = c.get("/api/v1/sessions/s1/files").json()["outbox"][0]["sha256"]
    assert early.headers["etag"] != f'"{sha}"'  # the version's own name

    again = _thumb(c, "shot.png", headers={"if-none-match": early.headers["etag"]})
    assert again.status_code == 304
    assert again.content == b""
    # and the answer names the bytes the strong way, so the next ask is by sha
    assert again.headers["etag"] == f'"{sha}"'


def test_a_validator_the_rfc_allows_still_revalidates(tmp_path):
    """`*`, a weak validator and a comma-separated list are all lawful
    `If-None-Match`, and all of them naming this entity are a revalidation —
    a string compare would make each one cost the whole picture again."""
    c, _state, root = make_client(tmp_path)
    _write(root, "shot.png", _png())
    c.get("/api/v1/sessions/s1/files")
    _settle()
    etag = _thumb(c, "shot.png").headers["etag"]
    for asked in ("*", f"W/{etag}", f'"unrelated", {etag}', f'  {etag}  '):
        r = _thumb(c, "shot.png", headers={"if-none-match": asked})
        assert r.status_code == 304, asked
    # and a validator that names nothing is a fresh fetch
    assert _thumb(c, "shot.png", headers={"if-none-match": '"nope"'}).status_code == 200


def test_a_rewrite_draws_the_new_version(tmp_path):
    """The one way a cache could lie: the same name, different bytes. The
    sha moves, so the ETag moves and the picture is the new one."""
    c, _state, root = make_client(tmp_path)
    _write(root, "shot.png", _png(RED))
    c.get("/api/v1/sessions/s1/files")
    _settle()
    old = _thumb(c, "shot.png")

    _write(root, "shot.png", _png(BLUE, size=(300, 900)))
    c.get("/api/v1/sessions/s1/files")
    _settle()
    new = _thumb(c, "shot.png")

    assert new.headers["etag"] != old.headers["etag"]
    out = Image.open(io.BytesIO(new.content))
    assert _shows(out.getpixel((out.width // 2, out.height // 2)), BLUE)
    # portrait stays portrait: the aspect is drawn, not squared away
    assert out.height > out.width


def test_a_transparent_picture_is_laid_on_white(tmp_path):
    """Dropping the alpha would render it black — a different picture."""
    buf = io.BytesIO()
    Image.new("RGBA", (400, 400), (0, 0, 0, 0)).save(buf, "PNG")
    p = tmp_path / "t.png"
    p.write_bytes(buf.getvalue())
    out = Image.open(io.BytesIO(thumbs.render(str(p), 128)))
    assert out.getpixel((2, 2)) == (255, 255, 255)


# ---------------------------------------------------------------------- #
# a file with no picture is not an error
# ---------------------------------------------------------------------- #


def test_a_text_file_has_no_picture(tmp_path):
    c, _state, root = make_client(tmp_path)
    _write(root, "report.md", b"# hi\n")
    r = _thumb(c, "report.md")
    # 406 and not 415: the request carries no payload to be unsupported
    assert r.status_code == 406
    assert r.json()["detail"] == "not a picture"
    # the file itself is untouched and still served whole
    assert c.get("/api/v1/sessions/s1/files/outbox/report.md").status_code == 200


def test_an_image_the_build_cannot_decode_is_a_406_not_a_500(tmp_path):
    """An SVG is an image MIME with no raster decoder behind it: the row keeps
    its meters and the app stays up."""
    c, _state, root = make_client(tmp_path)
    _write(root, "logo.svg", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
    r = _thumb(c, "logo.svg")
    assert r.status_code == 406
    assert r.json()["detail"] == "no picture to draw"


def test_a_truncated_picture_is_a_406(tmp_path):
    c, _state, root = make_client(tmp_path)
    body = _png()
    _write(root, "cut.png", body[: len(body) // 2])
    assert _thumb(c, "cut.png").status_code == 406


def test_a_picture_past_the_decode_ceiling_says_so(tmp_path, monkeypatch):
    """A real picture the process will not allocate for is NOT a corrupt file:
    the ceiling is a bound this build chose, so it gets its own detail and the
    row's absence is not read as the agent having written garbage."""
    from PIL import Image as PILImage

    monkeypatch.setattr(PILImage, "MAX_IMAGE_PIXELS", 100)  # 200 px is a bomb
    c, _state, root = make_client(tmp_path)
    _write(root, "wide.png", _png(size=(32, 32)))
    r = _thumb(c, "wide.png")
    assert r.status_code == 406
    assert r.json()["detail"] == "picture is too large to draw"


# ---------------------------------------------------------------------- #
# the gate is the download's
# ---------------------------------------------------------------------- #


def test_a_foreign_file_gets_no_thumbnail(tmp_path, monkeypatch):
    """A planted hardlink's inode belongs to somebody else: root must not draw
    it, any more than it would download it."""
    c, _state, root = make_client(
        tmp_path,
        slot=FOREIGN_UID,
        slot_ident=slot_identity(FOREIGN_UID),
        monkeypatch=monkeypatch,
    )
    _write(root, "shot.png", _png())
    assert _thumb(c, "shot.png").status_code == 404


def test_a_planted_link_gets_no_thumbnail(tmp_path):
    c, _state, root = make_client(tmp_path)
    victim = root / "elsewhere" / "secret.png"
    victim.parent.mkdir(parents=True, exist_ok=True)
    victim.write_bytes(_png())
    (root / "outbox" / "s1").mkdir(parents=True, exist_ok=True)
    os.symlink(victim, root / "outbox" / "s1" / "link.png")
    assert _thumb(c, "link.png").status_code == 404


def test_a_thumbnail_cannot_name_another_session(tmp_path):
    """The leaf is session-scoped: there is no path from one session's route
    to another's bytes (the prefix is the session, not the file)."""
    c, _state, root = make_client(tmp_path)
    _write(root, "shot.png", _png())
    assert c.get("/api/v1/sessions/s2/thumbs/outbox/shot.png").status_code == 404


def test_the_route_answers_only_the_two_file_namespaces(tmp_path):
    """A path with no namespace is not a file: the same 404 shape the download
    gives, never a guess at where it lives."""
    c, _state, root = make_client(tmp_path)
    _write(root, "shot.png", _png())
    assert c.get("/api/v1/sessions/s1/thumbs/shot.png").status_code == 404
    assert c.get("/api/v1/sessions/s1/thumbs/lib/shot.png").status_code == 404


# ---------------------------------------------------------------------- #
# uploads: the same picture, the manifest's identity
# ---------------------------------------------------------------------- #


def test_an_upload_picture_gets_a_thumbnail(tmp_path):
    c, _state, _root = make_client(tmp_path)
    assert upload(c, "photo.png", _png()).status_code == 201
    r = c.get("/api/v1/sessions/s1/thumbs/uploads/photo.png")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    listing = c.get("/api/v1/sessions/s1/files").json()["uploads"]
    assert r.headers["etag"] == f'"{listing[0]["sha256"]}"'


def test_an_upload_that_is_not_a_picture_has_no_thumbnail(tmp_path):
    c, _state, _root = make_client(tmp_path)
    assert upload(c, "notes.md", b"# hi\n").status_code == 201
    assert c.get("/api/v1/sessions/s1/thumbs/uploads/notes.md").status_code == 406


def test_an_upload_reads_the_manifest_once(tmp_path, monkeypatch):
    """The sha AND the mime come off one entry, so one request must not pay
    for reading and parsing ``files.json`` twice."""
    import app.delivery.store as store_mod

    reads = []
    real = store_mod.SessionFiles.read_manifest

    def counting(self):
        reads.append(self.manifest_path)
        return real(self)

    monkeypatch.setattr(store_mod.SessionFiles, "read_manifest", counting)
    c, _state, _root = make_client(tmp_path)
    assert upload(c, "photo.png", _png()).status_code == 201
    reads.clear()
    assert c.get("/api/v1/sessions/s1/thumbs/uploads/photo.png").status_code == 200
    assert len(reads) == 1, f"the thumb route read the manifest {len(reads)} times"


# ---------------------------------------------------------------------- #
# the app's own work is bounded; the agent's file is not
# ---------------------------------------------------------------------- #


def test_one_picture_under_two_names_draws_once(tmp_path, monkeypatch):
    """The cache is keyed on the BYTES: a copy in the same outbox, a rename,
    a keep — anything that puts one version under a second name — draws once.
    """
    calls = []
    real = thumbs.render

    def counting(*a, **kw):
        calls.append(a[0])
        return real(*a, **kw)

    monkeypatch.setattr(thumbs, "render", counting)
    c, _s, root = make_client(tmp_path)
    _write(root, "shot.png", _png())
    _write(root, "copy.png", _png())  # the same bytes under a second name
    c.get("/api/v1/sessions/s1/files")
    _settle()

    first = _thumb(c, "shot.png")
    assert len(calls) == 1, "the first name pays for the decode"
    second = _thumb(c, "copy.png")
    assert len(calls) == 1, "one version, one decode — the name is not the key"
    assert first.content == second.content
    assert _thumb(c, "shot.png").status_code == 200
    assert len(calls) == 1


def test_the_thumb_cache_has_an_end(monkeypatch):
    monkeypatch.setattr(thumbs, "_THUMB_CACHE_MAX", 4)
    for i in range(10):
        thumbs.remember((f"k{i}", 256), b"x" * i)
    assert len(thumbs._THUMBS) <= 4
    assert thumbs.thumb_cached(("k9", 256)) is not None
    assert thumbs.thumb_cached(("k0", 256)) is None, "the oldest went first"


def test_a_late_sha_does_not_redraw_the_same_version(tmp_path, monkeypatch):
    """A thumb drawn while the sha was still in flight is remembered under
    the version's size+mtime; when the sha lands, the SAME bytes are still
    one lookup away — the key moving must not cost a second decode, and the
    alias is re-filed under the sha so later requests stop consulting it."""
    calls = []
    real = thumbs.render

    def counting(*a, **kw):
        calls.append(a[0])
        return real(*a, **kw)

    monkeypatch.setattr(thumbs, "render", counting)
    c, _s, root = make_client(tmp_path)
    _write(root, "shot.png", _png())
    first = _thumb(c, "shot.png")  # no listing yet: no sha, fallback ident
    assert first.status_code == 200
    assert len(calls) == 1
    c.get("/api/v1/sessions/s1/files")
    _settle()
    sha = c.get("/api/v1/sessions/s1/files").json()["outbox"][0]["sha256"]
    second = _thumb(c, "shot.png")
    assert second.status_code == 200
    assert second.headers["etag"] == f'"{sha}"'
    assert second.content == first.content
    assert len(calls) == 1, "the sha landing redraws nothing"
    # the hit was re-filed under the sha, so the alias is consulted once
    assert thumbs.thumb_cached((sha, thumbs.THUMB_MAX_EDGE)) is not None


def test_a_big_picture_still_draws_and_still_downloads_whole(tmp_path):
    """The DRAW is bounded; the agent's file never is."""
    c, _state, root = make_client(tmp_path)
    body = _png(size=(2400, 1600))
    _write(root, "wide.png", body)
    r = _thumb(c, "wide.png")
    assert r.status_code == 200
    assert max(Image.open(io.BytesIO(r.content)).size) <= thumbs.THUMB_MAX_EDGE
    full = c.get("/api/v1/sessions/s1/files/outbox/wide.png")
    assert full.status_code == 200
    assert full.content == body
