"""The document's grouping: one tag per feature, derived from the URL.

A generated client groups by tag, so the grouping is part of the contract
even though it carries no data. ``app.api.app.SURFACES`` derives it — a tag
is a thing a client developer works on, and the URL's own nouns are where
those live — instead of spelling it at every decorator, and a derived rule
is only as good as its totality. Four ways it rots, each red here: a route
whose URL no surface claims (the docs show it Untagged and the client's
group silently loses an endpoint), a sub-tree of the session tree that no
row names (it would default to the session itself — a surface decision
nobody made), a prefix no route answers (a URL moved and the table never
followed), and a feature pinned here wearing another feature's tag.

The pins are the review surface for the grouping's two real judgements:
which feature a session's sub-tree belongs to (a session's files are
``files``, its stream ``events``, its grant ``capabilities``), and that
presets are saved capability sets rather than a surface of their own.
"""
from __future__ import annotations

from types import SimpleNamespace

from app.api.app import API_VERSION, SURFACES, build_app

#: the operations a path object can carry — anything else in there (a shared
#: ``parameters`` object, a summary) is not a route
METHODS = frozenset({"get", "post", "put", "patch", "delete"})

#: the session tree, as the routes spell it — the panel's
#: ``/panel/sessions/{sid}/action`` is not in it
SESSION_TREE = f"/api/{API_VERSION}/sessions/{{sid}}/"

#: The grouping decisions worth a name: one route per feature that a
#: session's sub-tree could plausibly have joined, plus the fold that is not
#: obvious from a URL (a saved preset IS a capability set).
PINNED = {
    ("GET", "/api/v1/sessions/{sid}/probe"): "sessions",
    ("POST", "/api/v1/sessions/{sid}/fork"): "sessions",
    ("POST", "/api/v1/sessions/{sid}/release"): "sessions",
    ("GET", "/api/v1/sessions/{sid}/messages"): "chat",
    ("POST", "/api/v1/sessions/{sid}/prompt"): "chat",
    ("POST", "/api/v1/sessions/{sid}/dialogs/{dialog_id}/answer"): "chat",
    ("GET", "/api/v1/sessions/{sid}/events"): "events",
    ("GET", "/api/v1/events"): "events",
    ("GET", "/api/v1/sessions/{sid}/files/{path}"): "files",
    ("POST", "/api/v1/sessions/{sid}/files/keep"): "files",
    ("PUT", "/api/v1/sessions/{sid}/staged/{upload_id}/chunk"): "files",
    ("GET", "/api/v1/files/keep/{path}"): "files",
    ("DELETE", "/api/v1/files/lib/{path}"): "files",
    ("POST", "/api/v1/sessions/{sid}/browser/stop"): "browser",
    ("GET", "/api/v1/sessions/{sid}/models"): "models",
    ("POST", "/api/v1/sessions/{sid}/model"): "models",
    ("GET", "/api/v1/sessions/{sid}/capabilities"): "capabilities",
    ("POST", "/api/v1/presets"): "capabilities",
    ("DELETE", "/api/v1/presets/{preset_id}"): "capabilities",
    ("GET", "/api/v1/usage"): "usage",
    ("POST", "/panel/sessions/{sid}/action"): "panel",
}


def _spec() -> dict:
    """The published document, built over an empty stand-in: the shapes come
    from the annotations alone, the same trick ``make openapi`` rides."""
    return build_app(
        SimpleNamespace(),
        SimpleNamespace(browser_origin=None, edge_key=None, heartbeat_secs=15),
    ).openapi()


def _operations(spec: dict):
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            if method in METHODS:
                yield method.upper(), path, op


def test_every_operation_carries_exactly_one_declared_tag():
    spec = _spec()
    declared = {t["name"] for t in spec.get("tags", [])}
    bad = []
    for method, path, op in _operations(spec):
        tags = op.get("tags") or []
        if len(tags) != 1:
            bad.append(f"{method} {path}: {tags or 'no tag'}")
        elif tags[0] not in declared:
            bad.append(f"{method} {path}: tag {tags[0]!r} is no declared surface")
    assert not bad, "operations the document cannot group:\n  " + "\n  ".join(bad)


def test_the_declared_surfaces_are_the_ones_the_routes_wear():
    """Both directions: a declared surface no route wears is a group that
    opens onto nothing, and a worn tag that is not declared sorts nowhere."""
    spec = _spec()
    declared = {t["name"] for t in spec.get("tags", [])}
    worn = {t for _, _, op in _operations(spec) for t in (op.get("tags") or [])}
    assert declared == worn, f"declared {sorted(declared)} != worn {sorted(worn)}"


def test_every_session_sub_tree_is_claimed_by_name():
    """The session tree's one default is the session itself, so a sub-noun
    no row claims joins it without anybody deciding. The rows are the
    inventory: every sub-noun the app serves is claimed by name — which is
    also what catches a leaf spelled differently from the row (``model`` is
    not ``models``), where the default would swallow the difference."""
    claimed = {
        prefix.split(SESSION_TREE, 1)[1]
        for _tag, prefixes, _blurb in SURFACES
        for prefix in prefixes
        if SESSION_TREE in prefix
    }
    served = {
        path.split(SESSION_TREE, 1)[1].split("/", 1)[0]
        for _method, path, _op in _operations(_spec())
        if SESSION_TREE in path
    }
    default = sorted(served - claimed)
    assert not default, (
        f"sub-trees no surface claims — they default to sessions: {default}"
    )


def test_the_prefixes_answer_routes_and_none_is_double():
    claimed = [p for _tag, prefixes, _blurb in SURFACES for p in prefixes]
    dupes = sorted({p for p in claimed if claimed.count(p) > 1})
    assert not dupes, f"prefixes claimed twice — the tag is a coin flip: {dupes}"

    paths = [p for _, p, _ in _operations(_spec())]
    dead = [
        f"{tag}: {prefix}"
        for tag, prefixes, _blurb in SURFACES
        for prefix in prefixes
        if not any(p == prefix or p.startswith(f"{prefix}/") for p in paths)
    ]
    assert not dead, "prefixes no documented route answers:\n  " + "\n  ".join(dead)


def test_the_pinned_routes_wear_their_feature():
    spec = _spec()
    worn = {(m, p): (op.get("tags") or [None])[0] for m, p, op in _operations(spec)}
    wrong = {
        route: (worn.get(route), want)
        for route, want in PINNED.items()
        if worn.get(route) != want
    }
    assert not wrong, f"routes on the wrong surface (worn, expected): {wrong}"
