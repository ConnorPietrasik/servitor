"""Unit: the toolkit's gen CLI (deploy/guest/toolkit/gen.py) against a mock
of the panel-api machine gen surface.

The mock implements the five /machine/gen routes (create POST /jobs, sweep
POST /sweep, list GET /jobs, record GET /jobs/<id>, content
GET /jobs/<id>/content — panel-api/main.py, the machine_gen router) with a
tiny per-job state machine: a created job walks the state plan on each GET
(queued → running → completed by default), a QUEUED job's error carries a
wait reason, artifacts are magic-byted per kind so the CLI's ext sniff is
exercised, and every route checks the Bearer key (401 otherwise). The mock's
create mirrors the server's media door (gen_jobs.py's mode table), and the
mock's sweep mirrors gen_sweep's fan-out (one create per (model, shot) over
a tiny model list), so a CLI door that drifts from it fails the suite. The CLI runs as a subprocess from a
per-test copy at <tmp>/bin/gen — the deployed layout (the toolkit is the
workdir's RO lower, so the default outbox anchors to the script's
grandparent), which keeps the test out of the repo tree — with the same
env contract the spawn line gives it (SERVITOR_GEN_BASE_URL +
OMNISSIAH_API_KEY, nothing else load-bearing).
"""
from __future__ import annotations

import base64
import json
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
GEN = REPO / "deploy" / "guest" / "toolkit" / "gen.py"

KEY = "test-key"


def png(w: int = 8, h: int = 8) -> bytes:
    """A png with a real IHDR (the CLI reads the size header, never the pixels)."""
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\r" + b"IHDR" + struct.pack(">II", w, h) + b"img" * 10


def webp(w: int, h: int) -> bytes:
    """A lossy-webp (VP8) header with these dimensions — the RIFF and chunk
    size fields match the bytes they cover, like a real file's."""
    vp8 = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", w, h) + b"w" * 12
    return (b"RIFF" + struct.pack("<I", 12 + len(vp8)) + b"WEBP"
            + b"VP8 " + struct.pack("<I", len(vp8)) + vp8)


def jpeg(w: int, h: int) -> bytes:
    """A jpeg whose first SOF0 segment carries these dimensions."""
    return (b"\xff\xd8\xff\xc0" + struct.pack(">H", 17) + b"\x08"
            + struct.pack(">HH", h, w) + b"\xff\xd9")


PNG = png()
WEBP = webp(64, 64)
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"v" * 40  # ≥12 bytes, ftyp at [4:8]
ARTIFACTS = {"image": (PNG, "image/png"), "video": (MP4, "video/mp4")}
# the server's table (gen_jobs.VIDEO_MODE_MEDIA); the mock 400s what it does
VIDEO_MODE_MEDIA = {
    "t2v": ((0, 0), (0, 0)),
    "i2v": ((1, 1), (0, 0)),
    "fl2v": ((2, 2), (0, 0)),
    "ref2v": ((1, 9), (0, 0)),
    "v2v": ((0, 9), (1, 3)),
}
# the part name each media file rides as (gen_jobs.video_parts)
KEYFRAMES = ("first_frame", "last_frame")
REF_IMAGE, REF_VIDEO = "ref_image_", "ref_video_"


def video_parts(mode: str, pictures: int, clips: int) -> list[str]:
    """gen_jobs.video_parts, mirrored: the part per file, or ValueError for
    media the mode does not read."""
    (p_lo, p_hi), (c_lo, c_hi) = VIDEO_MODE_MEDIA[mode]
    if not p_lo <= pictures <= p_hi or not c_lo <= clips <= c_hi:
        raise ValueError(
            f"mode {mode!r} takes {p_lo}-{p_hi} pictures and {c_lo}-{c_hi} "
            f"clips — got {pictures} and {clips}"
        )
    if mode in ("i2v", "fl2v"):
        return list(KEYFRAMES[:pictures])
    return [f"{REF_IMAGE}{i + 1}" for i in range(pictures)] + [
        f"{REF_VIDEO}{i + 1}" for i in range(clips)
    ]


def cond_of(body: dict) -> tuple[str, list[str]] | None:
    """A video create's conditioning — (mode, parts) — or None: t2v pins
    nothing, and an image model's pictures are edit sources."""
    if body.get("model") != "video":
        return None
    mode = body.get("mode") or "t2v"
    parts = video_parts(mode, len(body.get("images") or []), len(body.get("clips") or []))
    return (mode, parts) if parts else None


def media_door(body: dict) -> str:
    """The server's media door, mirrored: the refusal text, or "" when
    taken."""
    model = body.get("model")
    kind = "video" if model == "video" else "image"
    mode = body.get("mode") or "t2v"
    if mode not in VIDEO_MODE_MEDIA:
        return f"mode: not a video mode ({', '.join(VIDEO_MODE_MEDIA)}); omit it for t2v"
    if mode != "t2v" and kind != "video":
        return f"mode {mode!r}: {model!r} is an image model — a mode conditions a video"
    if body.get("clips") and kind != "video":
        return f"clips: a source clip goes to a video model ({model!r} is {kind})"
    if body.get("mask") is not None and kind != "image":
        return f"mask: it belongs to an image edit's first picture ({model!r} is {kind})"
    if kind != "video":
        return ""
    try:
        video_parts(mode, len(body.get("images") or []), len(body.get("clips") or []))
    except ValueError as e:
        return str(e)
    return ""


WAIT_REASON = "waiting for the lane: slot gpu-gentp1a is on Krea2 (one model per slot at a time)"


class World:
    """The mock's state: job records + per-job state plans + every POST body."""

    def __init__(self) -> None:
        self.seq = 0
        self.jobs: dict[str, dict] = {}
        self.plans: dict[str, list[str]] = {}
        self.creates: list[dict] = []
        self.bork_list = False  # fault hook: the list route answers non-JSON
        self.reject = ""  # the last create's door text ("" = it was taken)
        # the sweep's world: the fleet's models (name → kind), the sweep
        # bodies seen, and the two fault hooks (a model whose rows refuse;
        # the last sweep's 400 text)
        self.models = {"M": "image", "N": "image", "V": "video"}
        self.refused: set[str] = set()
        self.sweeps: list[dict] = []
        self.sweep_reject = ""
        self.sweep_seq = 0
        # the fault hooks: extra running ticks per model (the parallel-wait
        # test), GET faults (a status per scheduled call, in order) left per
        # job id, a sweep that answers 201 with no rows — or with ok rows
        # that carry no job
        self.ticks: dict[str, int] = {}
        self.poll_fail: dict[str, list[int]] = {}
        self.sweep_empty = False
        self.sweep_jobless = False

    def _record(self, jid: str, body: dict) -> dict:
        kind = "video" if body.get("model") == "video" else "image"
        cond = cond_of(body)
        return {
            "id": jid,
            "model": body.get("model"),
            "kind": kind,
            "prompt": body.get("prompt"),
            "enhance": body.get("enhance"),
            "params": body.get("params") or {},
            "user": "machine",
            "state": "queued",
            "slot": None,
            "enhanced_prompt": f"enhanced: {body.get('prompt')}",
            "progress": None,
            "error": WAIT_REASON,  # a QUEUED job's error is its wait reason
            "artifact": None,
            "edit": (
                {"images": [{"url": f"/gen/{jid}-in{i}.png"} for i in range(len(body["images"]))]}
                if kind == "image" and body.get("images")
                else None
            ),
            # the server's cond block: the mode + the part each file was named
            "cond": {"mode": cond[0], "parts": [{"part": p} for p in cond[1]]} if cond else None,
            "radiance_video_id": None,
            "created_at": 0.0,
            "started_at": None,
            "finished_at": None,
        }

    def create(self, body: dict) -> dict | tuple:
        self.reject = media_door(body)
        if self.reject:
            return ()
        self.seq += 1
        jid = f"job-{self.seq:06d}"
        job = self._record(jid, body)
        self.jobs[jid] = job
        # one queued tick (the wait reason rides it), then straight to done;
        # ``ticks`` stretches the running phase for the parallel-wait test
        self.plans[jid] = (["queued"] + ["running"] * self.ticks.get(body.get("model"), 0)
                           + ["completed"])
        self.creates.append(body)
        return job

    def sweep(self, body: dict) -> dict | None:
        """gen_sweep, mirrored: the doors that answer once for the whole list
        (a video mode, clips, a bad model name, no prompt, shots < 1) are a
        400 here; the fan-out is one create per (model, shot), MODEL MAJOR,
        each record stamped with the sweep block; a refused model is a ROW
        while the rest queue; a sweep that queued nothing is a 400."""
        self.sweeps.append(body)
        self.sweep_reject = ""
        if not (body.get("prompt") or "").strip():
            self.sweep_reject = "prompt is required"
            return None
        shots = body.get("shots", 2)
        if shots < 1:
            self.sweep_reject = f"shots: want at least 1 (got {shots} — nothing to sweep)"
            return None
        if self.sweep_empty:  # the fault hook: a 201 that queued no rows
            self.sweep_seq += 1
            return {"sweep": f"sw-{self.sweep_seq:06d}", "models": [], "shots": shots,
                    "results": []}
        if (body.get("mode") or "t2v").strip().lower() != "t2v":
            self.sweep_reject = "mode: a sweep runs image models — a mode conditions a video"
            return None
        if body.get("clips"):
            self.sweep_reject = "clips: a sweep runs image models — a source clip goes to a video model"
            return None
        known = self.models
        models = [m for m in dict.fromkeys(x.strip() for x in body.get("models") or []) if m] or sorted(
            n for n, k in known.items() if k == "image"
        )
        for m in models:
            if m not in known:
                self.sweep_reject = f"models: unknown model {m!r} (known: {', '.join(sorted(known))})"
                return None
            if known[m] != "image":
                self.sweep_reject = f"models: {m!r} is a video model — a sweep is image models only"
                return None
        if not models:
            self.sweep_reject = "no image model to sweep (no gen slot hosts one)"
            return None
        self.sweep_seq += 1
        sweep_id = f"sw-{self.sweep_seq:06d}"
        results: list[dict] = []
        idx = 0
        for m in models:
            for _ in range(shots):
                idx += 1
                if m in self.refused:  # the fault hook: one awkward model
                    results.append({"model": m, "ok": False, "error": f"{m}: the door refused this prompt"})
                    continue
                row = {**body, "model": m}
                if self.sweep_jobless:  # the fault hook: an ok row with no job record
                    results.append({"model": m, "ok": True})
                    continue
                job = self.create(row)
                if not job:  # the create door refused the row
                    results.append({"model": m, "ok": False, "error": self.reject})
                    continue
                job["sweep"] = {"id": sweep_id, "models": list(models), "shots": shots,
                                "idx": idx, "n": len(models) * shots}
                results.append({"model": m, "ok": True, "job": job})
        if not any(r["ok"] for r in results):
            self.sweep_reject = "; ".join(f"{r['model']}: {r['error']}" for r in results if not r["ok"])
            return None
        return {"sweep": sweep_id, "models": models, "shots": shots, "results": results}

    def seed(self, jid: str, model: str, states: list[str], error: str | None = None,
             mode: str | None = None, pictures: int = 0, clips: int = 0) -> dict:
        """A pre-existing job (the re-attach path): it reports ``states`` on
        successive GETs, then sticks on the last. ``mode`` + the file counts
        give it a conditioning block (the record's cond is what the CLI prints)."""
        self.seq = max(self.seq, int(jid.rsplit("-", 1)[1]))
        body: dict = {"model": model, "prompt": "seeded", "enhance": True, "params": {}}
        if mode:
            body["mode"] = mode
            body["images"] = ["data:image/png;base64,"] * pictures
            body["clips"] = ["data:video/mp4;base64,"] * clips
        job = self._record(jid, body)
        if error:
            job["state"] = "failed"
            job["error"] = error
        self.jobs[jid] = job
        self.plans[jid] = list(states)
        return job


def make_handler(world: World):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # no test noise
            pass

        def _auth(self) -> bool:
            return self.headers.get("Authorization") == f"Bearer {KEY}"

        def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj).encode())

        def do_GET(self) -> None:  # noqa: N802
            if not self._auth():
                return self._json(401, {"detail": "bad or absent key"})
            path = self.path
            if path.startswith("/machine/gen/jobs/"):
                tail = path[len("/machine/gen/jobs/"):]
                jid, _, sub = tail.partition("/")
                job = world.jobs.get(jid)
                if sub == "content":
                    if not job or job["state"] != "completed":
                        return self._json(404, {"detail": "no artifact for this job"})
                    blob, ctype = ARTIFACTS[job["kind"]]
                    return self._send(200, blob, ctype)
                if not job:
                    return self._json(404, {"detail": "no such job"})
                if world.poll_fail.get(jid):  # the fault hook: a GET fault per scheduled call
                    return self._json(world.poll_fail[jid].pop(0), {"detail": "panel fault"})
                plan = world.plans.get(jid, [])
                if plan:  # advance the state machine, one step per GET
                    job["state"] = plan.pop(0)
                    if job["state"] == "completed":
                        job["artifact"] = {"url": f"/gen/{job['id']}.png", "mime": "image/png"}
                        job["error"] = None
                        job["progress"] = 1.0
                    elif job["state"] == "running":
                        job["progress"] = 0.5
                    elif job["state"] == "queued":
                        job["progress"] = None
                return self._json(200, job)
            if path.startswith("/machine/gen/jobs"):
                if world.bork_list:
                    return self._send(200, b"not-json", "application/json")
                return self._json(200, {"jobs": list(world.jobs.values()), "next": None})
            return self._json(404, {"detail": "no route"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._auth():
                return self._json(401, {"detail": "bad or absent key"})
            if self.path == "/machine/gen/jobs":
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n))
                job = world.create(body)
                if not job:  # the media door refused it (the machine surface's 400)
                    return self._json(400, {"detail": world.reject})
                return self._json(201, job)
            if self.path == "/machine/gen/sweep":
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n))
                out = world.sweep(body)
                if out is None:  # a door answered once for the whole list
                    return self._json(400, {"detail": world.sweep_reject})
                return self._json(201, out)
            return self._json(404, {"detail": "no route"})

    return Handler


@pytest.fixture()
def world():
    w = World()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(w))
    w.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield w
    server.shutdown()
    server.server_close()


def run_gen(world, *args: str, tmp_path: Path, key: str = KEY, base_url: str | None = None,
            cwd: Path | None = None):
    base = base_url or f"http://127.0.0.1:{world.port}/machine/gen"
    # the deployed layout: the toolkit is the workdir's RO lower, so the
    # CLI runs as <workdir>/bin/gen — the default outbox anchors to the
    # script's grandparent (tmp_path here), never the cwd
    gen = tmp_path / "bin" / "gen"
    gen.parent.mkdir(parents=True, exist_ok=True)
    src = GEN.read_text()
    assert src.count("POLL_SECS = 5.0") == 1
    gen.write_text(src.replace("POLL_SECS = 5.0", "POLL_SECS = 0.05"))
    gen.chmod(0o755)
    env = {
        # the spawn line's shape: an explicit allowlist, never the test's
        # inherited environment (PATH is moot — the script spawns nothing)
        "HOME": str(tmp_path),
        "SERVITOR_GEN_BASE_URL": base,
    }
    if key is not None:
        env["OMNISSIAH_API_KEY"] = key
    return subprocess.run(
        [sys.executable, str(gen), *args],
        env=env,
        cwd=str(cwd or tmp_path),
        capture_output=True,
        text=True,
        timeout=120,
    )


# --------------------------------------------------------------------------- #
# the happy paths: submit → wait → artifact in outbox/                         #
# --------------------------------------------------------------------------- #


def test_image_defaults_and_download(world, tmp_path):
    r = run_gen(world, "image", "--prompt", "a cat in a hat", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    dest = tmp_path / "outbox" / "job-000001.png"
    assert dest.read_bytes() == PNG  # the artifact's magic bytes, sniffed to .png
    # the final line is the machine-readable result
    result = json.loads(r.stdout.strip().splitlines()[-1])
    assert result["id"] == "job-000001"
    assert result["state"] == "completed"
    # the default is workdir-anchored: an absolute path, never cwd-relative
    assert result["path"] == str(tmp_path / "outbox" / "job-000001.png")
    assert result["bytes"] == len(PNG)
    assert "enhanced_prompt" in result  # always-enhanced: the rewrite is surfaced
    # the create: purpose key (never a model), always enhance, the fast default size
    body = world.creates[0]
    assert body["model"] == "image"
    assert body["enhance"] is True
    assert body["params"] == {"size": "512x512"}
    # the id is printed before the wait (the re-attach handle for a killed call)
    assert "job=job-000001" in r.stderr
    assert "queued" in r.stderr and WAIT_REASON in r.stderr
    assert "completed" in r.stderr


def test_size_override_rides_the_request(world, tmp_path):
    r = run_gen(world, "image", "--prompt", "a lighthouse", "--size", "2048x2048",
                tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert world.creates[0]["params"]["size"] == "2048x2048"


def test_video_seconds_and_mp4_sniff(world, tmp_path):
    r = run_gen(world, "video", "--prompt", "waves at dusk", "--seconds", "6",
                tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    body = world.creates[0]
    assert body["model"] == "video"
    assert body["params"] == {"size": "512x512", "seconds": 6.0}
    dest = tmp_path / "outbox" / "job-000001.mp4"  # ftyp magic → .mp4
    assert dest.read_bytes() == MP4


# --------------------------------------------------------------------------- #
# the sweep: one prompt, every image model — text to image only                #
# --------------------------------------------------------------------------- #


def test_sweep_fans_out_over_every_image_model(world, tmp_path):
    r = run_gen(world, "sweep", "--prompt", "a red fox", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    # the ask: no model list (the fleet's own decides), the server's default
    # shot count, one typed frame — and NEVER media (a sweep is text to image)
    body = world.sweeps[0]
    assert body["models"] == []
    assert "model" not in body  # the ask never names a model — the fleet's list decides
    assert body["shots"] == 2
    assert body["enhance"] is True
    assert body["params"] == {"size": "512x512"}
    assert not {"images", "mask", "mode", "clips"} & set(body)
    # model-major rows, artifacts named job-id + model
    for name in ("job-000001-M", "job-000002-M", "job-000003-N", "job-000004-N"):
        assert (tmp_path / "outbox" / f"{name}.png").read_bytes() == PNG
    lines = [json.loads(x) for x in r.stdout.strip().splitlines()]
    row_lines, summary = lines[:-1], lines[-1]
    assert [x["model"] for x in row_lines] == ["M", "M", "N", "N"]
    assert {x["sweep"]["id"] for x in row_lines} == {summary["sweep"]}  # the fan-out rides each row
    assert summary["rows"] == 4 and summary["completed"] == 4 and summary["failed"] == []
    # the handles print before any wait: a killed sweep leaves them behind
    assert "sweep=" in r.stderr and "job=job-000001" in r.stderr


def test_sweep_size_and_shots_ride_the_request(world, tmp_path):
    r = run_gen(world, "sweep", "--prompt", "x", "--size", "1024x1024", "--shots", "1",
                tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    body = world.sweeps[0]
    assert body["params"]["size"] == "1024x1024"
    assert body["shots"] == 1
    assert len(world.jobs) == 2  # two image models × one sample
    # every row draws the SAME frame — the comparison is models, not sizes
    assert {j["params"]["size"] for j in world.jobs.values()} == {"1024x1024"}


def test_sweep_names_an_awkward_model_in_the_artifact(world, tmp_path):
    world.models = {"Flux.2 [schnell]": "image"}
    r = run_gen(world, "sweep", "--prompt", "x", "--shots", "1", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "outbox" / "job-000001-Flux-2-schnell.png").read_bytes() == PNG


def test_sweep_shots_below_one_is_a_local_door(world, tmp_path):
    r = run_gen(world, "sweep", "--prompt", "x", "--shots", "0", tmp_path=tmp_path)
    assert r.returncode == 1
    assert "at least 1" in r.stderr
    assert world.sweeps == []  # nothing reached the server


def test_a_refused_model_is_a_row_while_the_rest_render(world, tmp_path):
    world.refused = {"N"}
    r = run_gen(world, "sweep", "--prompt", "x", tmp_path=tmp_path)
    assert r.returncode == 2  # a failed row is not a clean sweep
    assert (tmp_path / "outbox" / "job-000001-M.png").read_bytes() == PNG
    assert (tmp_path / "outbox" / "job-000002-M.png").read_bytes() == PNG
    assert sorted(p.name for p in (tmp_path / "outbox").iterdir()) == [
        "job-000001-M.png", "job-000002-M.png",
    ]
    summary = json.loads(r.stdout.strip().splitlines()[-1])
    assert summary["completed"] == 2
    assert summary["failed"] == [
        {"model": "N", "error": "N: the door refused this prompt"},
        {"model": "N", "error": "N: the door refused this prompt"},
    ]
    assert "refused" in r.stderr
    assert len(world.jobs) == 2  # the refused rows never became jobs


def test_a_sweep_that_queues_nothing_is_a_server_error(world, tmp_path):
    world.refused = {"M", "N"}
    r = run_gen(world, "sweep", "--prompt", "x", tmp_path=tmp_path)
    assert r.returncode == 2
    assert "400" in r.stderr  # the server's 400 — a sweep with no rows is not a 201
    assert "Traceback" not in r.stderr


def test_a_sweep_answering_201_with_no_rows_is_a_server_error(world, tmp_path):
    world.sweep_empty = True
    r = run_gen(world, "sweep", "--prompt", "x", tmp_path=tmp_path)
    assert r.returncode == 2
    assert "queued nothing" in r.stderr
    assert world.jobs == {}  # no row ever became a job


def test_a_sweep_row_that_carries_no_job_is_a_server_error(world, tmp_path):
    world.sweep_jobless = True  # a 201 whose rows are ok but hold no job record
    r = run_gen(world, "sweep", "--prompt", "x", "--shots", "1", tmp_path=tmp_path)
    assert r.returncode == 2  # a malformed row is the server's failure, not a refusal
    assert r.stderr.count("— no job: ") == 2
    assert "the row carried no job record" in r.stderr
    assert world.jobs == {}  # no row ever became a job


def test_sweep_prints_every_handle_before_any_wait(world, tmp_path):
    r = run_gen(world, "sweep", "--prompt", "x", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    first_state = r.stderr.index("state=")
    for n in range(1, 5):  # a killed sweep leaves EVERY re-attach handle behind
        assert f"job=job-{n:06d} row=" in r.stderr
        assert r.stderr.index(f"job=job-{n:06d} row=") < first_state


def test_sweep_waits_the_rows_in_parallel(world, tmp_path):
    world.ticks = {"M": 6}  # row 1 renders long; row 2 must not queue behind it
    t0 = time.monotonic()
    r = run_gen(world, "sweep", "--prompt", "x", "--shots", "1", tmp_path=tmp_path)
    elapsed = time.monotonic() - t0
    assert r.returncode == 0, r.stderr
    # the poll loop paces with POLL_SECS (0.05 in the test copy): a tick-less
    # loop answers in milliseconds; the ~7 passes row 1 needs take ≥0.35 s
    assert elapsed >= 0.2
    assert r.stderr.index("job=job-000002 state=completed") < \
        r.stderr.index("job=job-000001 state=completed")
    for name in ("job-000001-M", "job-000002-N"):
        assert (tmp_path / "outbox" / f"{name}.png").read_bytes() == PNG
    # the result rows still print in ROW order, not completion order
    lines = [json.loads(x) for x in r.stdout.strip().splitlines()]
    assert [x["id"] for x in lines[:-1]] == ["job-000001", "job-000002"]


def test_a_transient_poll_blip_does_not_fail_the_row(world, tmp_path):
    world.poll_fail = {"job-000001": [500]}  # one transient GET failure on row 1
    r = run_gen(world, "sweep", "--prompt", "x", "--shots", "1", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "poll failed, the job keeps running" in r.stderr
    summary = json.loads(r.stdout.strip().splitlines()[-1])
    assert summary["completed"] == 2 and summary["failed"] == []
    assert (tmp_path / "outbox" / "job-000001-M.png").read_bytes() == PNG
    assert (tmp_path / "outbox" / "job-000002-N.png").read_bytes() == PNG


def test_a_stuck_poll_re_announces_instead_of_going_silent(world, tmp_path):
    world.poll_fail = {"job-000001": [500] * 13}  # the panel keeps faulting on row 1
    r = run_gen(world, "sweep", "--prompt", "x", "--shots", "1", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "poll failed, the job keeps running" in r.stderr  # the first blip
    assert "poll failed (12 in a row)" in r.stderr  # re-announced, never silent forever


def test_a_row_whose_record_is_gone_fails_without_stranding_the_rest(world, tmp_path):
    world.poll_fail = {"job-000001": [404]}  # the record vanishes mid-sweep
    r = run_gen(world, "sweep", "--prompt", "x", "--shots", "1", tmp_path=tmp_path)
    assert r.returncode == 2
    summary = json.loads(r.stdout.strip().splitlines()[-1])
    assert summary["completed"] == 1
    assert summary["failed"][0]["model"] == "M"
    assert "404" in summary["failed"][0]["error"]
    assert (tmp_path / "outbox" / "job-000002-N.png").read_bytes() == PNG
    assert "Traceback" not in r.stderr


def test_a_sweep_whose_only_failures_are_local_exits_one(world, tmp_path):
    (tmp_path / "outbox").write_text("not a directory")  # every save fails on the disk
    r = run_gen(world, "sweep", "--prompt", "x", "--shots", "1", tmp_path=tmp_path)
    assert r.returncode == 1  # the renders ran; only the saving was local
    assert "could not save the artifact" in r.stderr
    assert len(world.jobs) == 2  # both jobs rendered fine


# --------------------------------------------------------------------------- #
# the video modes: media rides, the frame follows the keyframe, the doors      #
# --------------------------------------------------------------------------- #


def test_video_mode_media_rides_the_request(world, tmp_path):
    frame = tmp_path / "frame.png"
    frame.write_bytes(png(1344, 768))
    r = run_gen(world, "video", "--prompt", "the lighthouse sweeps", "--mode", "i2v",
                "--image", str(frame), tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    body = world.creates[0]
    assert body["model"] == "video"
    assert body["mode"] == "i2v"
    assert body["images"][0].startswith("data:image/png;base64,")
    # 1344x768 (7:4) → 672x384: the 512² area at that aspect, floored to 32
    assert body["params"] == {"size": "672x384"}
    assert world.jobs["job-000001"]["cond"]["parts"] == [{"part": "first_frame"}]
    result = json.loads(r.stdout.strip().splitlines()[-1])
    assert result["mode"] == "i2v"  # the record's cond block, in the result line


def test_fl2v_two_keyframes_in_order(world, tmp_path):
    a, b = tmp_path / "a.png", tmp_path / "b.png"
    a.write_bytes(png(640, 640))
    b.write_bytes(png(640, 640))
    r = run_gen(world, "video", "--prompt", "from dawn to dusk", "--mode", "fl2v",
                "--image", str(a), "--image", str(b), "--seconds", "8", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    body = world.creates[0]
    assert body["mode"] == "fl2v"
    assert len(body["images"]) == 2
    # square keyframes: the fit is the plain default
    assert body["params"] == {"size": "512x512", "seconds": 8.0}
    assert world.jobs["job-000001"]["cond"]["parts"] == [
        {"part": "first_frame"}, {"part": "last_frame"}
    ]


def test_v2v_sends_clips_after_pictures(world, tmp_path):
    clip = tmp_path / "src.mp4"
    clip.write_bytes(MP4)
    ref = tmp_path / "ref.png"
    ref.write_bytes(PNG)
    r = run_gen(world, "video", "--prompt", "re-render it at dusk", "--mode", "v2v",
                "--image", str(ref), "--clip", str(clip), tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    body = world.creates[0]
    assert body["mode"] == "v2v"
    assert body["clips"][0].startswith("data:video/mp4;base64,")
    # the part names follow the server's order: pictures first, then the clip
    assert world.jobs["job-000001"]["cond"]["parts"] == [
        {"part": "ref_image_1"}, {"part": "ref_video_1"}
    ]
    # a reference pins nothing: the frame stays the plain fast default
    assert body["params"] == {"size": "512x512"}


def test_explicit_size_beats_the_aspect_fit(world, tmp_path):
    frame = tmp_path / "frame.png"
    frame.write_bytes(png(1344, 768))
    r = run_gen(world, "video", "--prompt", "x", "--mode", "i2v", "--image", str(frame),
                "--size", "1344x768", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert world.creates[0]["params"]["size"] == "1344x768"


def test_keyframe_size_reads_the_three_formats(world, tmp_path):
    for name, blob, want in (
        ("a.png", png(1080, 1920), "384x672"),
        ("b.webp", webp(1024, 768), "576x416"),
        ("c.jpg", jpeg(768, 1024), "416x576"),
    ):
        pic = tmp_path / name
        pic.write_bytes(blob)
        r = run_gen(world, "video", "--prompt", "x", "--mode", "i2v", "--image", str(pic),
                    tmp_path=tmp_path)
        assert r.returncode == 0, r.stderr
        assert world.creates[-1]["params"]["size"] == want, name


def test_a_far_out_aspect_keeps_the_plain_default(world, tmp_path):
    # past MAX_ASPECT the fit falls back to the plain default — not a refusal
    strip = tmp_path / "strip.png"
    strip.write_bytes(png(4000, 100))
    r = run_gen(world, "video", "--prompt", "x", "--mode", "i2v", "--image", str(strip),
                tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert world.creates[0]["params"]["size"] == "512x512"


def test_unreadable_keyframe_keeps_the_plain_default(world, tmp_path):
    # an unreadable header costs the plain default, never a refusal
    frame = tmp_path / "frame.png"
    frame.write_bytes(b"\x89PNG\r\n\x1a\n")
    r = run_gen(world, "video", "--prompt", "x", "--mode", "i2v", "--image", str(frame),
                tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert world.creates[0]["params"]["size"] == "512x512"


def test_mode_media_doors_fail_fast_locally(world, tmp_path):
    frame = tmp_path / "frame.png"
    frame.write_bytes(PNG)
    clip = tmp_path / "src.mp4"
    clip.write_bytes(MP4)
    for argv, want in (
        (["--mode", "t2v", "--image", str(frame)], "a plain video (--mode t2v, the default) takes no pictures"),
        (["--mode", "i2v"], "i2v takes 1 picture"),
        (["--mode", "i2v", "--image", str(frame), "--image", str(frame)], "i2v takes 1 picture"),
        (["--mode", "fl2v", "--image", str(frame)], "fl2v takes 2 pictures"),
        (["--mode", "v2v", "--image", str(frame)], "1-3 clips"),
        (["--mode", "ref2v"] + ["--image", str(frame)] * 10, "ref2v takes 1-9 pictures"),
    ):
        r = run_gen(world, "video", "--prompt", "x", *argv, tmp_path=tmp_path)
        assert r.returncode == 1, (argv, r.returncode, r.stderr)
        assert want in r.stderr, (argv, r.stderr)
    assert world.creates == []  # nothing reached the server


def test_oversize_clip_is_a_local_door(world, tmp_path):
    big = tmp_path / "big.mp4"
    big.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * (33 * 1024 * 1024))
    r = run_gen(world, "video", "--prompt", "x", "--mode", "v2v", "--clip", str(big),
                tmp_path=tmp_path)
    assert r.returncode == 1
    assert "at most 32 MiB per clip" in r.stderr
    assert world.creates == []


def test_missing_video_media_is_local(world, tmp_path):
    r = run_gen(world, "video", "--prompt", "x", "--mode", "i2v", "--image", "nope.png",
                tmp_path=tmp_path)
    assert r.returncode == 1
    assert "picture not found" in r.stderr
    r = run_gen(world, "video", "--prompt", "x", "--mode", "v2v", "--clip", "nope.mp4",
                tmp_path=tmp_path)
    assert r.returncode == 1
    assert "clip not found" in r.stderr


def test_status_names_the_mode(world, tmp_path):
    world.seed("job-000050", "video", ["completed"], mode="i2v", pictures=1)
    r = run_gen(world, "status", "job-000050", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "mode=i2v" in r.stdout
    r = run_gen(world, "status", tmp_path=tmp_path)  # the queue listing too
    assert r.returncode == 0, r.stderr
    assert "mode=i2v" in r.stdout
    r = run_gen(world, "wait", "job-000050", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout.strip().splitlines()[-1])["mode"] == "i2v"


def test_out_flag_controls_the_name(world, tmp_path):
    r = run_gen(world, "image", "--prompt", "x", "--out", "art/hero.png",
                tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "art" / "hero.png").read_bytes() == PNG


def test_unwritable_destination_is_a_clean_local_error(world, tmp_path):
    # a plain file blocks the --out parent: the save failure is a local
    # (1) naming the destination, never a traceback (the same class covers
    # a full disk and the baked-path /opt/outbox PermissionError)
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"a file")
    r = run_gen(world, "image", "--prompt", "x", "--out", "blocker/x.png",
                tmp_path=tmp_path)
    assert r.returncode == 1
    assert "could not save the artifact" in r.stderr
    assert "blocker/x.png" in r.stderr  # the destination, named (--out is cwd-relative)
    assert "Traceback" not in r.stderr


def test_default_outbox_anchors_to_the_workdir_not_the_cwd(world, tmp_path):
    # a scratch-subdir cwd must not divert the artifact off the delivery
    # outbox: the default anchors to the workdir (the script's grandparent)
    sub = tmp_path / "data"
    sub.mkdir()
    r = run_gen(world, "image", "--prompt", "x", tmp_path=tmp_path, cwd=sub)
    assert r.returncode == 0, r.stderr
    result = json.loads(r.stdout.strip().splitlines()[-1])
    assert result["path"] == str(tmp_path / "outbox" / "job-000001.png")
    assert (tmp_path / "outbox" / "job-000001.png").read_bytes() == PNG
    assert not (sub / "outbox").exists()


# --------------------------------------------------------------------------- #
# the edit path: local files → data URLs, the mirrored doors                   #
# --------------------------------------------------------------------------- #


def test_edit_data_urls_and_mask(world, tmp_path):
    photo = tmp_path / "photo.png"
    photo.write_bytes(PNG)
    second = tmp_path / "second.webp"
    second.write_bytes(WEBP)
    mask = tmp_path / "mask.png"
    mask.write_bytes(PNG)
    r = run_gen(
        world, "edit", "--prompt", "remove the dog",
        "--image", str(photo), "--image", str(second), "--mask", str(mask),
        tmp_path=tmp_path,
    )
    assert r.returncode == 0, r.stderr
    body = world.creates[0]
    assert body["model"] == "edit"
    assert body["enhance"] is True
    assert "size" not in body["params"]  # an edit follows the source picture
    assert body["images"][0].startswith("data:image/png;base64,")
    assert base64.b64decode(body["images"][0].split(",", 1)[1]) == PNG
    assert body["images"][1].startswith("data:image/webp;base64,")
    assert body["mask"].startswith("data:image/png;base64,")


def test_edit_doors_fail_fast_locally(world, tmp_path):
    photo = tmp_path / "photo.png"
    photo.write_bytes(PNG)
    # more than 10 pictures (the server's cap, mirrored)
    images = ["--image", str(photo)] * 11
    r = run_gen(world, "edit", "--prompt", "x", *images, tmp_path=tmp_path)
    assert r.returncode == 1
    assert "at most 10" in r.stderr
    assert world.creates == []  # nothing reached the server
    # an unknown format is NOT a local door (the server decodes the
    # bytes and owns the format door): no local rejection, whatever mime
    # the extension maps to — the server's 400 is the verdict
    bmp = tmp_path / "x.bmp"
    bmp.write_bytes(b"BM" + b"0" * 16)
    r = run_gen(world, "edit", "--prompt", "x", "--image", str(bmp), tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert world.creates[-1]["images"][0].startswith("data:")
    # an extensionless file: no mime to guess — rides as octet-stream
    raw = tmp_path / "photo"
    raw.write_bytes(PNG)
    r = run_gen(world, "edit", "--prompt", "x", "--image", str(raw), tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert world.creates[-1]["images"][0].startswith("data:application/octet-stream;base64,")
    # an oversize picture (the server's 16 MiB door, mirrored)
    big = tmp_path / "big.png"
    big.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * (17 * 1024 * 1024))
    r = run_gen(world, "edit", "--prompt", "x", "--image", str(big), tmp_path=tmp_path)
    assert r.returncode == 1
    assert "at most 16 MiB" in r.stderr
    # an edit without a picture
    r = run_gen(world, "edit", "--prompt", "x", tmp_path=tmp_path)
    assert r.returncode == 1
    assert "needs at least one --image" in r.stderr


def test_missing_picture_is_local(world, tmp_path):
    r = run_gen(world, "edit", "--prompt", "x", "--image", "nope.jpg", tmp_path=tmp_path)
    assert r.returncode == 1
    assert "not found" in r.stderr
    # a missing mask is named a mask, not a picture (the pictures are read
    # first, so the edit's picture must exist here)
    photo = tmp_path / "photo.png"
    photo.write_bytes(PNG)
    r = run_gen(world, "edit", "--prompt", "x", "--image", str(photo),
                "--mask", "nope-mask.png", tmp_path=tmp_path)
    assert r.returncode == 1
    assert "mask not found" in r.stderr


# --------------------------------------------------------------------------- #
# job tracking: wait re-attach, status, failure                                #
# --------------------------------------------------------------------------- #


def test_wait_reattaches_to_a_running_job(world, tmp_path):
    world.seed("job-000042", "video", ["running", "completed"])
    r = run_gen(world, "wait", "job-000042", "--out", "clipped.mp4", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "clipped.mp4").read_bytes() == MP4
    assert "running" in r.stderr and "completed" in r.stderr


def test_wait_takes_several_job_ids_at_once(world, tmp_path):
    world.seed("job-000060", "image", ["completed"])
    world.seed("job-000061", "image", ["running", "completed"])
    r = run_gen(world, "wait", "job-000060", "job-000061", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "outbox" / "job-000060.png").read_bytes() == PNG
    assert (tmp_path / "outbox" / "job-000061.png").read_bytes() == PNG
    lines = [json.loads(x) for x in r.stdout.strip().splitlines()]
    assert [x["id"] for x in lines] == ["job-000060", "job-000061"]


def test_wait_dedupes_a_repeated_job_id(world, tmp_path):
    world.seed("job-000066", "image", ["completed"])
    r = run_gen(world, "wait", "job-000066", "job-000066", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    lines = [json.loads(x) for x in r.stdout.strip().splitlines()]
    assert [x["id"] for x in lines] == ["job-000066"]  # one job asked twice, one result line


def test_wait_many_does_not_strand_a_failure(world, tmp_path):
    world.seed("job-000062", "image", [], error="radiance: the prompt is too long")
    world.seed("job-000063", "image", ["completed"])
    r = run_gen(world, "wait", "job-000062", "job-000063", tmp_path=tmp_path)
    assert r.returncode == 2
    assert "did not finish" in r.stderr
    assert (tmp_path / "outbox" / "job-000063.png").read_bytes() == PNG  # the rest still land


def test_wait_many_with_out_is_a_local_door(world, tmp_path):
    world.seed("job-000060", "image", ["completed"])
    world.seed("job-000061", "image", ["completed"])
    r = run_gen(world, "wait", "job-000060", "job-000061", "--out", "x.png", tmp_path=tmp_path)
    assert r.returncode == 1
    assert "one job at a time" in r.stderr
    assert not (tmp_path / "outbox").exists()  # the door answers before any request


def test_wait_many_does_not_serialize_the_clock(world, tmp_path):
    world.seed("job-000064", "image", ["queued"] + ["running"] * 6 + ["completed"])
    world.seed("job-000065", "image", ["queued", "completed"])
    r = run_gen(world, "wait", "job-000064", "job-000065", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert r.stderr.index("job=job-000065 state=completed") < \
        r.stderr.index("job=job-000064 state=completed")
    for name in ("job-000064", "job-000065"):
        assert (tmp_path / "outbox" / f"{name}.png").read_bytes() == PNG


def test_wait_retries_a_blip_on_the_first_fetch(world, tmp_path):
    world.seed("job-000067", "image", ["completed"])
    world.seed("job-000068", "image", ["completed"])
    world.poll_fail["job-000067"] = [500]  # the panel blips on row 1's first look
    r = run_gen(world, "wait", "job-000067", "job-000068", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr  # a fetch blip is not a verdict: the job is never dropped
    assert (tmp_path / "outbox" / "job-000067.png").read_bytes() == PNG
    assert (tmp_path / "outbox" / "job-000068.png").read_bytes() == PNG


def test_wait_many_a_gone_id_fails_without_stranding_the_rest(world, tmp_path):
    world.seed("job-000069", "image", ["completed"])
    r = run_gen(world, "wait", "job-999999", "job-000069", tmp_path=tmp_path)
    assert r.returncode == 2  # a 404 is a definite answer, not a blip to retry
    assert "404" in r.stderr
    assert (tmp_path / "outbox" / "job-000069.png").read_bytes() == PNG  # the rest still land


def test_wait_on_a_failed_job_reports_the_error(world, tmp_path):
    world.seed("job-000043", "image", [], error="radiance: the prompt is too long for this model")
    r = run_gen(world, "wait", "job-000043", tmp_path=tmp_path)
    assert r.returncode == 2
    assert "did not complete: failed" in r.stderr
    assert "too long" in r.stderr


def test_unknown_job_is_a_server_error(world, tmp_path):
    r = run_gen(world, "wait", "job-999999", tmp_path=tmp_path)
    assert r.returncode == 2
    assert "404" in r.stderr


def test_malformed_queue_listing_is_a_server_error(world, tmp_path):
    # a non-JSON listing is the server's verdict: the clean code-2
    # message, never a traceback
    world.bork_list = True
    r = run_gen(world, "status", tmp_path=tmp_path)
    assert r.returncode == 2
    assert "queue listing is malformed" in r.stderr
    assert "Traceback" not in r.stderr


def test_status_one_job_and_queue(world, tmp_path):
    world.seed("job-000044", "image", ["queued"])
    r = run_gen(world, "status", "job-000044", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "job=job-000044" in r.stdout and "queued" in r.stdout
    r = run_gen(world, "status", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "job=job-000044" in r.stdout


# --------------------------------------------------------------------------- #
# config: env fail-closed, auth, reachability                                  #
# --------------------------------------------------------------------------- #


def test_missing_env_fails_closed(world, tmp_path):
    r = run_gen(world, "image", "--prompt", "x", tmp_path=tmp_path, key=None)
    assert r.returncode == 1
    assert "OMNISSIAH_API_KEY" in r.stderr
    # and the base URL (a closed port is unreachable; a missing name is local)
    env = {
        "HOME": str(tmp_path),
        "OMNISSIAH_API_KEY": KEY,
    }
    r = subprocess.run(
        [sys.executable, str(GEN), "status"],
        env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 1
    assert "SERVITOR_GEN_BASE_URL" in r.stderr


def test_wrong_key_is_rejected(world, tmp_path):
    r = run_gen(world, "image", "--prompt", "x", tmp_path=tmp_path, key="wrong")
    assert r.returncode == 2
    assert "401" in r.stderr
    assert "rejected the key" in r.stderr
    # the key must not leak into any output
    assert "wrong" not in r.stdout


def test_unreachable_service(world, tmp_path):
    r = run_gen(world, "image", "--prompt", "x", tmp_path=tmp_path,
                base_url="http://127.0.0.1:1/machine/gen")
    assert r.returncode == 2
    assert "cannot reach" in r.stderr


def test_mis_set_base_url_is_a_clean_local_error(world, tmp_path):
    # a scheme-less URL is an env mis-set: the clean message, the local
    # code (1), nothing reaches the server, never a traceback
    r = run_gen(world, "image", "--prompt", "x", tmp_path=tmp_path,
                base_url="panel.local/machine/gen")
    assert r.returncode == 1
    assert "not an absolute http(s) URL" in r.stderr
    assert "Traceback" not in r.stderr
    assert world.creates == []


def test_trailing_slash_base_url_is_normalized(world, tmp_path):
    # a trailing slash in the env URL would 404 every path join — the CLI
    # normalizes it before building any path
    r = run_gen(world, "image", "--prompt", "x", tmp_path=tmp_path,
                base_url=f"http://127.0.0.1:{world.port}/machine/gen/")
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "outbox" / "job-000001.png").read_bytes() == PNG


def test_usage_errors_exit_one_not_two(world, tmp_path):
    # the contract: 1 local/usage, 2 server — argparse's default exit 2
    # would misread a typo as a server failure
    for argv in (
        (),  # no subcommand
        ("frobnicate",),  # invalid choice
        ("image",),  # required --prompt missing
        ("image", "--bogus"),  # unrecognized flag
        ("image", "--mode", "i2v"),  # a mode conditions a VIDEO job
        ("image", "--clip", "x.mp4"),  # and a clip is a video job's media
        ("sweep", "--prompt", "x", "--image", "a.png"),  # a sweep is text to image — no media
        ("sweep", "--prompt", "x", "--out", "x.png"),  # and a fan-out has no one --out
        ("video", "--mode", "l2va"),  # not a video mode
        ("edit", "--clip", "x.mp4"),  # an edit reads pictures, never a clip
        ("wait",),  # required job id missing
        ("edit", "--prompt", "x", "--image", "a.png", "--size", "512x512"),  # --size is not an edit flag
    ):
        r = run_gen(world, *argv, tmp_path=tmp_path)
        assert r.returncode == 1, (argv, r.returncode, r.stderr)
        assert "Traceback" not in r.stderr
        assert "usage:" in r.stderr  # the usage line, then the gen: message
