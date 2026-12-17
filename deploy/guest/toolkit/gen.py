#!/usr/bin/env python3
"""Media gen CLI — pictures, video, picture edits, and image-model sweeps via
the panel's gen service (the panel-api machine gen surface).

It runs under the session's own python — the image's, not a venv — whose
libraries are the stdlib plus Arch packages and nothing pip installed, so
nothing here may import outside that set.

Config (env, fail closed — both ride the pi subprocess env, never argv):
  SERVITOR_GEN_BASE_URL  the machine surface base (…/machine/gen)
  OMNISSIAH_API_KEY      bearer for the machine door (the LLM router key)

Contract points (kept in lockstep with panel-api/gen_jobs.py — the cheap
doors are mirrored locally to fail fast; the server is the authority):
  - purpose keys image/video/edit are the ONLY model names; the operator's
    Gen settings resolve them server-side (this CLI never sees a model);
  - enhance is ALWAYS on (explicit true: the server 400s loudly when the
    resolved model has no enhance prompt configured);
  - the fast default size is 512x512 for image and video; an edit sends no
    size (it follows the source picture);
  - `video --mode` conditions a render on media — the per-mode picture/clip
    counts are mirrored (VIDEO_MODE_MEDIA): a wrong count fails here, not
    as a server 400; pictures ride `images` in role order, clips `clips`;
  - a keyframe mode (i2v/fl2v) with no --size frames at the first picture's
    own aspect at the default area (a landscape keyframe is not squashed);
  - a job takes at most 10 pictures (16 MiB each) and 3 clips (32 MiB each),
    mirrored;
  - `sweep` fans ONE text-to-image prompt out to every image model the fleet
    hosts (`shots` samples each, default 2 — the server's): no media, no
    video, no edit — a sweep compares models at ONE frame, so it takes no
    pictures and never names a model. The server's answer is a row per
    (model, shot): a refused model is that row's error while the rest queue,
    and a sweep that queued nothing is the server's 400;
  - the default destination is the session workdir's outbox/ (this file's
    grandparent — the toolkit is the workdir's RO lower), never the cwd:
    a scratch-subdir cwd would divert the artifact off the delivery outbox;
  - jobs SURVIVE this process (the queue lives in panel-api): the id
    printed at submit is the re-attach handle — `gen wait <id>` works after
    a killed wait, an app crash, or a VM reboot. There is deliberately no
    timeout of our own: the session's bash has no default timeout, and a
    job's clock is server-side.

Exit codes: 0 every artifact saved · 1 local error (env, files, shape, bad
args) · 2 server error (create rejected, job failed/canceled, auth,
unreachable) — a sweep or a batch `wait` exits nonzero when ANY row
failed, even where the rest saved: 2 if any failure was server-side,
else 1. argparse's own usage errors exit 1, not its default 2: 2 is
the server's code, and a typo is a local failure like any other.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import mimetypes
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import NoReturn

DEFAULT_SIDE = 512  # the fast default square (image + video); an edit: no size
DEFAULT_SIZE = f"{DEFAULT_SIDE}x{DEFAULT_SIDE}"
DEFAULT_AREA = DEFAULT_SIDE * DEFAULT_SIDE  # the keyframe fit keeps this area
DEFAULT_SHOTS = 2  # a sweep's samples per model — the server's own default
POLL_SECS = 5.0  # the engine ticks at ≤5 s; the job's clock is server-side
BLIP_REANNOUNCE = 12  # a poll stuck on one error re-announces ~a minute, never silently
REQ_TIMEOUT = 30  # per-request socket timeout — a transport hang guard, never a job timeout
TERMINAL = ("completed", "failed", "canceled")
SIZE_RE = re.compile(r"^\d{2,4}x\d{2,4}$")  # the server's shape (WIDTHxHEIGHT)
# mirrored server doors (panel-api/gen_jobs.py) — same facts, earlier
# failure. Format is deliberately NOT one: the server decodes the bytes
# and owns that door (mirroring it client-side would over-reject — an
# unknown extension is not a bad picture)
MAX_IMAGES = 10
MAX_IMAGE_BYTES = 16 * 1024 * 1024
MAX_CLIP_BYTES = 32 * 1024 * 1024
MEDIA_CAPS = {"picture": MAX_IMAGE_BYTES, "clip": MAX_CLIP_BYTES,
              "mask": MAX_IMAGE_BYTES}  # a mask rides the picture cap
# the media a mode reads as (pictures, clips) min–max ranges —
# mirrored (gen_jobs.VIDEO_MODE_MEDIA)
VIDEO_MODE_MEDIA = {
    "t2v": ((0, 0), (0, 0)),
    "i2v": ((1, 1), (0, 0)),
    "fl2v": ((2, 2), (0, 0)),
    "ref2v": ((1, 9), (0, 0)),
    "v2v": ((0, 9), (1, 3)),
}
VIDEO_MODES = tuple(VIDEO_MODE_MEDIA)
VIDEO_MODE_HELP = {
    "t2v": "the prompt alone",
    "i2v": "1 picture, pinned as the first frame",
    "fl2v": "2 pictures: the clip runs from the first frame to the last",
    "ref2v": "1-9 reference pictures (subjects and style; nothing pinned)",
    "v2v": "1-3 source clips, re-rendered (reference pictures optional)",
}
KEYFRAME_MODES = ("i2v", "fl2v")  # the modes that pin a picture
SIZE_MULT = 32  # frame sides snap down to multiples of this
MAX_ASPECT = 4.0  # fitted frames are capped at 4:1; beyond, the default stands


class GenError(Exception):
    """A failure with a ready message. code: 1 local, 2 server-side;
    status: the HTTP status behind a server error (None = transport)."""

    def __init__(self, message: str, code: int = 2, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class _Parser(argparse.ArgumentParser):
    """argparse exits its own usage errors with 2 — the contract reserves
    2 for the server, so a typo is a local (1) failure like every other
    bad arg. Subparsers inherit this class (add_subparsers' default)."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        raise GenError(f"error: {message}", 1)


def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise GenError(
            f"{name} is not set — media generation is unavailable on this "
            "session (a config gap, not a retry)",
            1,
        )
    return value


def _http(method: str, base: str, path: str, payload: dict | None = None):
    """One request to the machine surface → (status, bytes, content-type).

    The bearer is re-read from the env per request and NEVER printed (this
    CLI's stderr lands in the transcript). HTTP errors become GenError (2)
    carrying the server's detail — the server's 400s are user-ready."""
    headers = {"Authorization": f"Bearer {_env('OMNISSIAH_API_KEY')}"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=REQ_TIMEOUT) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise GenError(
                "the gen service rejected the key (401) — OMNISSIAH_API_KEY "
                "does not match the panel's machine door",
                2, status=401,
            ) from None
        detail = ""
        try:
            body = json.loads(e.read())
            detail = body.get("detail", "") if isinstance(body, dict) else str(body)
        except Exception:
            pass
        raise GenError(f"{e.code} on {method} {path}: {detail or e.reason}", 2, status=e.code) from None
    except urllib.error.URLError as e:
        raise GenError(f"cannot reach the gen service at {base}: {e.reason}", 2) from None
    except (ValueError, TimeoutError, OSError) as e:
        raise GenError(f"the gen service request failed: {e}", 2) from None


def _read_media(path: str, word: str) -> tuple[bytes, str]:
    cap = MEDIA_CAPS[word]
    if not os.path.isfile(path):
        raise GenError(f"{word} not found: {path}", 1)
    with open(path, "rb") as f:
        blob = f.read()
    if len(blob) > cap:
        raise GenError(
            f"{path} is {len(blob)} bytes — the gen service takes at most "
            f"{cap // (1024 * 1024)} MiB per {word}",
            1,
        )
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return blob, mime


def _data_url(media: tuple[bytes, str]) -> str:
    blob, mime = media
    return f"data:{mime};base64," + base64.b64encode(blob).decode()


def _picture_size(blob: bytes) -> tuple[int, int] | None:
    """(w, h) from the header, or None when unreadable — the plain default
    stands, never a refusal."""
    try:
        if blob[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", blob[16:24])
            return (w, h) if w and h else None
        if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
            if len(blob) < 30:
                return None
            chunk = blob[12:16]
            if chunk == b"VP8 ":  # lossy: frame tag + start code, then 14-bit w/h
                w = int.from_bytes(blob[26:28], "little") & 0x3FFF
                h = int.from_bytes(blob[28:30], "little") & 0x3FFF
            elif chunk == b"VP8L":  # lossless: 0x2f, then 14-bit (w-1)/(h-1)
                bits = int.from_bytes(blob[21:25], "little")
                return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
            elif chunk == b"VP8X":  # extended: 24-bit (w-1) / 24-bit (h-1)
                w = int.from_bytes(blob[24:27], "little") + 1
                h = int.from_bytes(blob[27:30], "little") + 1
            else:
                return None
            return (w, h) if w and h else None
        if blob[:2] == b"\xff\xd8":  # jpeg: walk markers to the first SOFn
            i, n = 2, len(blob)
            while i + 4 <= n:
                while i < n and blob[i] == 0xFF:
                    i += 1
                if i >= n:
                    return None
                marker = blob[i]
                i += 1
                if marker == 0xD9 or marker == 0x01 or 0xD0 <= marker <= 0xD8:
                    continue  # EOI / TEM / RSTn / SOI — no length segment
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC9, 0xCB, 0xCC, 0xCD, 0xCE, 0xCF):
                    if i + 7 > len(blob):
                        return None
                    h = int.from_bytes(blob[i + 3 : i + 5], "big")
                    w = int.from_bytes(blob[i + 5 : i + 7], "big")
                    return (w, h) if w and h else None
                seglen = int.from_bytes(blob[i : i + 2], "big")
                if seglen < 2:
                    return None
                i += seglen
            return None
    except (IndexError, struct.error, ValueError):
        return None
    return None


def _keyframe_size(blob: bytes) -> str | None:
    dims = _picture_size(blob)
    if not dims:
        return None
    w0, h0 = dims
    a = w0 / h0
    if not 1 / MAX_ASPECT <= a <= MAX_ASPECT:
        return None
    w = int(math.sqrt(DEFAULT_AREA * a) // SIZE_MULT) * SIZE_MULT
    h = int(math.sqrt(DEFAULT_AREA / a) // SIZE_MULT) * SIZE_MULT
    return f"{w}x{h}"


def _media_door(mode: str, pictures: int, clips: int) -> None:
    (p_lo, p_hi), (c_lo, c_hi) = VIDEO_MODE_MEDIA[mode]
    if p_lo <= pictures <= p_hi and c_lo <= clips <= c_hi:
        return

    def want(lo: int, hi: int, one: str, many: str) -> str:
        if lo == 0 and hi == 0:
            return f"no {many}"
        if lo != hi:
            return f"{lo}-{hi} {many}" if lo else f"up to {hi} {many}"
        return one if lo == 1 else f"{lo} {many}"

    # a CLI caller who never typed --mode is told what they ran, not a flag
    subject = f"--mode {mode}" if mode != "t2v" else "a plain video (--mode t2v, the default)"
    raise GenError(
        f"{subject} takes "
        f"{want(p_lo, p_hi, '1 picture', 'pictures')}, and "
        f"{want(c_lo, c_hi, '1 clip', 'clips')} — got {pictures} picture(s) "
        f"and {clips} clip(s)",
        1,
    )


def _submit(base: str, kind: str, prompt: str, size: str | None,
            seconds: float | None, images: list[str], mask: str | None,
            mode: str | None = None, clips: list[str] | None = None) -> dict:
    if kind in ("image", "video") and size is not None and not SIZE_RE.match(size):
        raise GenError(f"--size: want WxH like 1344x768 (got {size!r})", 1)
    if seconds is not None and not seconds > 0:
        raise GenError("--seconds: want a positive number of seconds", 1)
    if kind == "video":
        _media_door(mode or "t2v", len(images), len(clips or []))
    if len(images) > MAX_IMAGES:
        raise GenError(f"a job takes at most {MAX_IMAGES} pictures", 1)
    if mask and not images:
        raise GenError("a mask belongs to the first picture — send that picture too", 1)
    params: dict = {}
    if kind in ("image", "video"):
        params["size"] = size or DEFAULT_SIZE  # the fast default
    if seconds is not None:
        params["seconds"] = seconds
    body: dict = {
        "model": kind,  # a purpose key — this CLI never names a model
        "prompt": prompt,
        "enhance": True,  # always: a loud 400 if unconfigured, never a silent flat prompt
        "params": params,
    }
    if images:
        body["images"] = images
    if mask:
        body["mask"] = mask
    if mode:
        body["mode"] = mode  # absent → the server's t2v
    if clips:
        body["clips"] = clips
    _status, blob, _ctype = _http("POST", base, "/jobs", body)
    try:
        job = json.loads(blob)
    except json.JSONDecodeError:
        raise GenError("the create returned no job record", 2) from None
    if not isinstance(job, dict) or not job.get("id"):
        raise GenError("the create returned a malformed job record", 2)
    return job


def _sweep_submit(base: str, prompt: str, size: str | None, shots: int) -> dict:
    """POST /sweep — one job's ask fanned out. No model (the fleet's own
    image list decides), no media (a sweep is text to image; edits are not
    swept), and ONE typed frame that rides to every row — a per-model frame
    would answer "which size" instead of "which model". The answer is a row
    per (model, shot): a queued job, or a model's refusal as that row's
    error. A sweep that queued NOTHING is a 400 — _http raises it."""
    if size is not None and not SIZE_RE.match(size):
        raise GenError(f"--size: want WxH like 1344x768 (got {size!r})", 1)
    if shots < 1:
        raise GenError("--shots: want at least 1 (no samples, no sweep)", 1)
    body = {
        "prompt": prompt,
        "enhance": True,  # always: a loud 400 if unconfigured, never a silent flat prompt
        "params": {"size": size or DEFAULT_SIZE},  # the fast default, ONE frame for all
        "models": [],  # empty = every image model the fleet hosts
        "shots": shots,
    }
    _status, blob, _ctype = _http("POST", base, "/sweep", body)
    try:
        out = json.loads(blob)
    except json.JSONDecodeError:
        raise GenError("the sweep returned a malformed answer", 2) from None
    if not isinstance(out, dict) or not out.get("sweep") or not isinstance(out.get("results"), list):
        raise GenError("the sweep returned a malformed answer", 2) from None
    if not out["results"]:
        raise GenError("the sweep queued nothing — no rows to compare", 2)
    return out


def _job(base: str, jid: str) -> dict:
    _status, blob, _ctype = _http("GET", base, f"/jobs/{urllib.parse.quote(jid)}")
    try:
        job = json.loads(blob)
    except json.JSONDecodeError:
        raise GenError("the job record is malformed", 2) from None
    if not isinstance(job, dict) or not job.get("id"):
        raise GenError(f"no such job: {jid}", 2)
    return job


def _await_all(base: str, jobs: dict[str, dict]) -> dict[str, dict]:
    """Walk records to terminal — ONE POLL PASS over every job per tick, so a
    batch never serializes the clock. A handle may carry NO record yet (a
    blipped seed fetch): its first GET supplies one. There is deliberately no
    timeout of our own (the job's clock is server-side), and a transport blip
    is not the job's failure either: the job keeps its handle and the next
    pass retries, so only a definite answer (401 the key, 404 the record) ends
    a job here; a poll stuck on one error re-announces every BLIP_REANNOUNCE
    passes, never silently. A killed wait re-attaches with `gen wait <id>`;
    the jobs keep running. Returns one record per id — the last seen, terminal
    or failed."""
    pending = dict(jobs)
    finals: dict[str, dict] = {}
    marks: dict[str, tuple] = {}
    blips: dict[str, int] = {}  # consecutive poll failures per job

    def report(jid: str, job: dict) -> None:
        state = job.get("state")
        mark = (state, job.get("progress"))
        if marks.get(jid) == mark:
            return
        line = f"job={jid} state={state}"
        if job.get("progress") is not None:
            line += f" progress={job['progress']}"
        if state == "queued" and job.get("error"):
            line += f" — {job['error']}"  # a QUEUED job's error is its wait reason
        print(line, file=sys.stderr, flush=True)
        marks[jid] = mark

    while pending:
        for jid in list(pending):
            rec = pending[jid]
            if "state" in rec:  # a record-less handle has nothing to report — the GET below is its first look
                report(jid, rec)
                if rec.get("state") in TERMINAL:
                    finals[jid] = rec
                    del pending[jid]
                    continue
            try:
                job = _job(base, jid)
            except GenError as e:
                if e.status in (401, 404):
                    finals[jid] = {"id": jid, "state": "poll failed", "error": str(e)}
                    del pending[jid]
                    continue
                blips[jid] = n = blips.get(jid, 0) + 1
                if n == 1 or n % BLIP_REANNOUNCE == 0:
                    note = "" if n == 1 else f" ({n} in a row)"
                    print(f"job={jid} — poll failed{note}, the job keeps running: {e}",
                          file=sys.stderr, flush=True)
                continue
            blips.pop(jid, None)
            pending[jid] = job
            report(jid, job)  # the fresh record is seen THIS pass, not a tick late
            if job.get("state") in TERMINAL:
                finals[jid] = job
                del pending[jid]
        if pending:
            time.sleep(POLL_SECS)
    return finals


def _sniff_ext(blob: bytes, ctype: str) -> str:
    """The artifact's extension from magic bytes (the server's sniff,
    mirrored), Content-Type as the fallback."""
    if blob[:4] == b"\x89PNG":
        return ".png"
    if blob[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return ".webp"
    if blob[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    if len(blob) >= 12 and blob[4:8] == b"ftyp":
        return ".mp4"
    if "mp4" in ctype:
        return ".mp4"
    if "webm" in ctype:
        return ".webm"
    return ".bin"


def _workdir() -> Path:
    """The session workdir: the script's grandparent (the toolkit is the
    workdir's RO lower — <workdir>/bin/gen). The default outbox anchors
    here, never the cwd: an artifact under a scratch subdir would die
    with the session, invisible to the delivery outbox."""
    return Path(__file__).resolve().parent.parent


def _mode_tag(job: dict) -> str:
    mode = (job.get("cond") or {}).get("mode")
    return f" mode={mode}" if mode else ""


def _finish(base: str, job: dict, out: str | None, stem: str | None = None) -> None:
    """Terminal job → the artifact in outbox (or --out) + one JSON line.
    ``stem`` overrides the default file name's stem (a sweep names the model
    beside the job id)."""
    jid = job["id"]
    state = job.get("state")
    if state != "completed":
        raise GenError(
            f"job {jid} did not complete: {state}"
            + (f" — {job['error']}" if job.get("error") else ""),
            2,
        )
    _status, blob, ctype = _http("GET", base, f"/jobs/{jid}/content")
    if out is None:
        # the default anchors to the workdir (never the cwd) — see _workdir
        dest = str(_workdir() / "outbox" / f"{stem or jid}{_sniff_ext(blob, ctype)}")
    else:
        dest = out
    try:
        parent = os.path.dirname(dest)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(dest, "wb") as f:
            f.write(blob)
    except OSError as e:
        raise GenError(f"could not save the artifact to {dest}: {e}", 1) from None
    result = {
        "id": jid,
        "state": state,
        "model": job.get("model"),
        "kind": job.get("kind"),
        "path": dest,
        "bytes": len(blob),
    }
    if (job.get("cond") or {}).get("mode"):
        result["mode"] = job["cond"]["mode"]
    if job.get("enhanced_prompt"):
        result["enhanced_prompt"] = job["enhanced_prompt"]
    if job.get("sweep"):
        result["sweep"] = job["sweep"]  # the fan-out this record is one row of
    print(json.dumps(result), flush=True)


def _model_slug(name: object) -> str:
    """A model name as a filename fragment ("Flux.2 [schnell]" →
    Flux-2-schnell): the sweep's answer IS the model, so the artifact's name
    should carry it (case and all — the panel's display name is the key the
    human reads) — the comparison reads off the outbox alone."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(name or "")).strip("-")
    return slug or "model"


def _run_sweep(base: str, prompt: str, size: str | None, shots: int) -> None:
    """Queue the fan-out, walk every row to its artifact, and print one JSON
    line per row plus a summary. A row that fails (a refusal at create, a job
    that ended non-completed) does NOT strand the rest — they are ordinary
    jobs with their own re-attach handle — but a sweep with a failed row is
    not a clean 0: 2 if any failure was server-side, else 1 (batch `wait`'s
    rule)."""
    out = _sweep_submit(base, prompt, size, shots)
    sweep_id = out["sweep"]
    rows = out["results"]
    models = out.get("models") or []
    print(f"sweep={sweep_id} rows={len(rows)} shots={out.get('shots', shots)}",
          file=sys.stderr, flush=True)
    failed: list[dict] = []
    local_only = True  # every failure so far is a local one — the exit follows batch `wait`
    # every handle is saved and printed BEFORE any wait: a killed sweep
    # still leaves the re-attach handles in the transcript
    meta: dict[str, tuple[int, object]] = {}  # job id → (row, model), row order
    jobs: dict[str, dict] = {}                # job id → the sweep's own record
    for i, row in enumerate(rows, 1):
        model = row.get("model")
        job = row.get("job")
        tag = f"row={i}/{len(rows)} model={model}"
        if not row.get("ok"):
            error = row.get("error") or "the sweep queued nothing for this model"
            failed.append({"model": model, "error": error})
            local_only = False
            print(f"{tag} — refused: {error}", file=sys.stderr, flush=True)
            continue
        if not isinstance(job, dict) or not job.get("id"):
            error = row.get("error") or "the row carried no job record"
            failed.append({"model": model, "error": error})
            local_only = False
            print(f"{tag} — no job: {error}", file=sys.stderr, flush=True)
            continue
        print(f"job={job['id']} {tag}", file=sys.stderr, flush=True)
        meta[job["id"]] = (i, model)
        jobs[job["id"]] = job
    finals = _await_all(base, jobs)
    completed = 0
    for jid, (i, model) in meta.items():  # already in row order
        job = finals[jid]
        tag = f"row={i}/{len(rows)} model={model}"
        if job.get("state") != "completed":
            error = f"job did not complete: {job.get('state')}"
            if job.get("error"):
                error += f" — {job['error']}"
            failed.append({"model": model, "id": jid, "error": error})
            local_only = False
            print(f"{tag} — {error}", file=sys.stderr, flush=True)
            continue
        try:
            _finish(base, job, None, stem=f"{jid}-{_model_slug(model)}")
        except GenError as e:
            failed.append({"model": model, "id": jid, "error": str(e)})
            local_only = local_only and e.code == 1
            print(f"{tag} — {e}", file=sys.stderr, flush=True)
            continue
        completed += 1
    print(json.dumps({
        "sweep": sweep_id,
        "models": models,
        "shots": out.get("shots", shots),
        "rows": len(rows),
        "completed": completed,
        "failed": failed,
    }), flush=True)
    if failed:
        raise GenError(f"{len(failed)} of {len(rows)} row(s) did not complete",
                       2 if not local_only else 1)


def _status_view(base: str, jid: str | None) -> None:
    if jid:
        job = _job(base, jid)
        line = f"job={job['id']} state={job.get('state')} kind={job.get('kind')} model={job.get('model')}"
        line += _mode_tag(job)
        if job.get("progress") is not None:
            line += f" progress={job['progress']}"
        if job.get("error"):
            line += f" — {job['error']}"
        if (job.get("artifact") or {}).get("url"):
            line += " artifact=ready"
        print(line, flush=True)
        return
    # the machine door lists its own jobs only (never the operator's)
    _status, blob, _ctype = _http("GET", base, "/jobs?limit=10&filter=all")
    try:
        page = json.loads(blob)
    except json.JSONDecodeError:
        raise GenError("the queue listing is malformed", 2) from None
    jobs = page.get("jobs", []) if isinstance(page, dict) else []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        line = f"job={job.get('id')} state={job.get('state')} kind={job.get('kind')} model={job.get('model')}"
        line += _mode_tag(job)
        if job.get("error"):
            line += f" — {job.get('error')}"
        print(line, flush=True)


def main(argv: list[str] | None = None) -> int:
    p = _Parser(
        prog="gen",
        description="Make pictures and video, or edit pictures, or sweep one prompt across "
                    "every image model, via the panel gen service. Output lands in outbox/ "
                    "(or --out).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("image", help="make a picture")
    sp.add_argument("--prompt", required=True, help="what to make, in plain words")
    sp.add_argument("--size", default=None,
                    help=f"WxH like 1344x768 (default {DEFAULT_SIZE} — fast; bigger is slower)")
    sp.add_argument("--out", default=None, help="destination file (default outbox/<job-id><ext>)")

    sp = sub.add_parser("sweep", help="the same prompt to EVERY image model — which model a prompt suits")
    sp.add_argument("--prompt", required=True, help="what to make, in plain words")
    sp.add_argument("--size", default=None,
                    help=f"WxH like 1344x768 (default {DEFAULT_SIZE} — fast; bigger is slower; one "
                         "frame for every model — a per-model frame would compare sizes, not models)")
    sp.add_argument("--shots", type=int, default=DEFAULT_SHOTS,
                    help=f"samples per model (default {DEFAULT_SHOTS} — one render cannot tell a "
                         "weak model from an unlucky seed)")

    sp = sub.add_parser("video", help="make a video, from words alone or from media")
    sp.add_argument("--prompt", required=True, help="what to make, in plain words")
    sp.add_argument("--mode", choices=VIDEO_MODES, default=None,
                    help="how the video reads its media (default t2v): "
                         + "; ".join(f"{m} = {h}" for m, h in VIDEO_MODE_HELP.items()))
    sp.add_argument("--image", action="append", default=[],
                    help="source picture, in the order the mode reads them: the keyframe(s) "
                         "for i2v/fl2v, references for ref2v/v2v (repeatable)")
    sp.add_argument("--clip", action="append", default=[],
                    help="source clip to re-render (v2v only, repeatable)")
    sp.add_argument("--seconds", type=float, default=None, help="video length in seconds")
    sp.add_argument("--size", default=None,
                    help=f"WxH like 1344x768 (default {DEFAULT_SIZE} — fast; bigger is slower; a "
                         "pinned keyframe with no --size takes the picture's own aspect)")
    sp.add_argument("--out", default=None, help="destination file (default outbox/<job-id><ext>)")

    sp = sub.add_parser("edit", help="edit picture(s)")
    sp.add_argument("--prompt", required=True, help="what to change, in plain words")
    sp.add_argument("--image", action="append", default=[],
                    help="source picture (repeatable)")
    sp.add_argument("--mask", default=None,
                    help="mask for the FIRST picture (same size as it)")
    sp.add_argument("--out", default=None, help="destination file (default outbox/<job-id><ext>)")

    sp = sub.add_parser("wait", help="wait for jobs and save their artifacts (re-attach)")
    sp.add_argument("job", nargs="+", help="the job id(s) (job-000123) — all at once")
    sp.add_argument("--out", default=None, help="destination file (default outbox/<job-id><ext>)")

    sp = sub.add_parser("status", help="show one job, or the recent queue")
    sp.add_argument("job", nargs="?", default=None, help="a job id (omit: the queue)")

    try:
        args = p.parse_args(argv)  # usage errors are local (1): _Parser
        # the path join is exact: a trailing slash would 404 every route
        base = _env("SERVITOR_GEN_BASE_URL").rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise GenError(
                f"SERVITOR_GEN_BASE_URL is not an absolute http(s) URL ({base!r}) — "
                "a config gap, not a retry",
                1,
            )
        if args.cmd == "status":
            _status_view(base, args.job)
        elif args.cmd == "wait":
            if len(args.job) > 1 and args.out:
                raise GenError("--out names one file — wait one job at a time", 1)
            records: dict[str, dict] = {}
            bad: list[GenError] = []
            for jid in dict.fromkeys(args.job):  # a repeated id is one job, not two
                try:
                    records[jid] = _job(base, jid)
                except GenError as e:
                    if e.status in (401, 404):
                        bad.append(e)  # a definite answer — the key or the record is gone; _await_all would end it too
                    else:
                        records[jid] = {"id": jid}  # a blip is not a verdict: _await_all retries the fetch, the job is never dropped
            finals = _await_all(base, records)
            for jid in dict.fromkeys(args.job):  # finish in the caller's order, not completion order
                if jid in finals:
                    try:
                        _finish(base, finals[jid], args.out)
                    except GenError as e:
                        bad.append(e)
            if bad:
                if len(args.job) == 1:
                    raise bad[0]
                for e in bad:
                    print(f"gen: {e}", file=sys.stderr, flush=True)
                raise GenError(f"{len(bad)} job(s) did not finish",
                               2 if any(e.code == 2 for e in bad) else 1)
        elif args.cmd == "sweep":
            _run_sweep(base, args.prompt, args.size, args.shots)
        else:
            pictures = [_read_media(x, "picture") for x in getattr(args, "image", [])]
            clips = [_read_media(x, "clip") for x in getattr(args, "clip", [])]
            mask_path = getattr(args, "mask", None)
            mask = _read_media(mask_path, "mask") if mask_path else None
            mode = getattr(args, "mode", None)
            if args.cmd == "edit" and not pictures:
                raise GenError("an edit needs at least one --image", 1)
            size = getattr(args, "size", None)
            if args.cmd == "video" and size is None and mode in KEYFRAME_MODES and pictures:
                size = _keyframe_size(pictures[0][0])
            job = _submit(
                base, args.cmd, args.prompt,
                size, getattr(args, "seconds", None),
                [_data_url(m) for m in pictures],
                _data_url(mask) if mask else None,
                mode, [_data_url(m) for m in clips],
            )
            # the id is the re-attach handle: print it BEFORE waiting, so a
            # killed call still leaves it in the transcript
            print(f"job={job['id']}", file=sys.stderr, flush=True)
            job = _await_all(base, {job["id"]: job})[job["id"]]
            _finish(base, job, args.out)
    except GenError as e:
        print(f"gen: {e}", file=sys.stderr, flush=True)
        return e.code
    return 0


if __name__ == "__main__":
    sys.exit(main())
