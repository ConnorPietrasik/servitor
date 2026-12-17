---
name: media-gen
description: Make pictures, make videos, and edit pictures. Use whenever the user asks for an image, a picture, a video, a clip, or an edit to a photo — or wants one prompt put to every image model to see which suits it.
---

# Media generation

You can make pictures, make videos, and edit pictures:

- `./bin/gen image --prompt "..."` — a picture.
- `./bin/gen sweep --prompt "..." [--shots N] [--size WxH]` — the SAME prompt at ONE size to EVERY image model the fleet hosts, N samples each (default 2), all landing in `outbox/`. Use it when the user wants to know which model a prompt suits, or wants several takes to choose from. A model the service refuses fails as one row while the rest still render (the command still exits nonzero and names it).
- `./bin/gen video --prompt "..." [--seconds N]` — a video from words alone.
- `./bin/gen video --prompt "..." --mode i2v --image inbox/photo.jpg` — a video built on media you already have:
  - `--mode i2v --image P` — one picture, pinned as the first frame: this picture, moving.
  - `--mode fl2v --image P1 --image P2` — two pictures: the clip runs from the first frame to the last.
  - `--mode ref2v --image P [--image P ...]` — 1–9 reference pictures.
  - `--mode v2v --clip C [--clip C] [--image P ...]` — 1–3 source clips, re-rendered; reference
    pictures may go with them.
- `./bin/gen edit --prompt "..." --image inbox/photo.jpg [--mask mask.png]` — edit picture(s).

Send media as real file paths you can read (`inbox/`, `lib/`, or your own scratch files).

Prompts are always enhanced: a language model rewrites your prompt to fit the model being used, so
describe what you want in plain words — don't prompt-engineer.

**Sizes.** No `--size` = a fast 512×512 default for pictures and video. When the user wants quality, pass a bigger one —
e.g. `2048x2048` (sharp) or `1344x768` (wide) — bigger is slower, and the server tells you if a size won't fit. Edits
follow the source picture's size. A pinned keyframe (`i2v`, `fl2v`) with no `--size` frames the video at the picture's own
aspect; the reference and clip modes keep the square default — pass `--size` when a clip or a set of references wants a particular frame.

Outputs land in `outbox/` (pass `--out` for a name). Renders are long — minutes for video is normal. If a wait is cut off,
the job keeps running: re-attach with `gen wait <job-id>` — several ids at once; `gen status` shows the queue and why a job waits. The user can
cancel jobs from the panel.
