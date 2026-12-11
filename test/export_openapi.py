#!/usr/bin/env python3
"""The HTTP contract, exported for client codegen (`make openapi`).

``build_app()`` takes the app core and the env Config as arguments and the
routes' shapes come from their annotations alone, so an empty stand-in is
enough to build the app and export the schema — no guest, no state volume,
no .env.

The exported document describes the JSON exchange: routes, query/path
params, request bodies, the response of every 2xx, and the surface each
route belongs to (``app.api.app.SURFACES`` — a generated client groups by
it). The response shapes are ``app.api.models`` — views of the payloads the
producers build by hand, so the diff of this file is the review surface for
a change to either half.
What the models cannot describe is a stream or a byte body: those carry a
media type (``text/event-stream``, a zip, a JPEG) and no schema. The
websocket viewer has no OpenAPI medium at all; ``test_api_models`` pins its
absence from the document.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from app.api.app import build_app

OUT = REPO / "openapi.json"
spec = build_app(
    SimpleNamespace(),
    SimpleNamespace(browser_origin=None, edge_key=None, heartbeat_secs=15),
).openapi()
doc = json.dumps(spec, indent=2) + "\n"
if "--check" in sys.argv:
    # the gate `make check` runs: the committed document must be what the
    # routes build today, or the review surface lies
    if not OUT.exists() or OUT.read_text() != doc:
        sys.exit("openapi.json is stale — run make openapi")
    print(f"openapi: up to date ({len(spec['paths'])} paths)")
else:
    OUT.write_text(doc)
    print(f"openapi: {len(spec['paths'])} paths, "
          f"{len(spec.get('components', {}).get('schemas', {}))} schemas -> {OUT.relative_to(REPO)}")
