"""Conformance: the model switch, against real pi — a fresh session boots
the pinned default, the switch takes effect on the next request, survives a
respawn, never moves a new session's default, and a refused pair is an
answer, not a dead child."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.rpc.session import ModelSwitchFailed

#: The repo's agent-config — the harness's staging source (its baseUrl is
#: rewritten to the mock router; provider + model ids pass through verbatim)
REPO_MODELS_JSON = Path(__file__).resolve().parents[2] / "agent-config" / "models.json"


def _repo_catalog() -> set[tuple[str, str]]:
    """The (provider, modelId) pairs the staged config declares — read at
    call time, so a catalog edit moves the assertion with it."""
    doc = json.loads(REPO_MODELS_JSON.read_text())
    return {
        (str(pid), str(m["id"]))
        for pid, prov in doc.get("providers", {}).items()
        if isinstance(prov, dict)
        for m in prov.get("models", [])
        if isinstance(m, dict) and m.get("id")
    }


async def test_fresh_session_boots_the_pinned_default(harness):
    live = await harness.start_session()
    st = await live.driver.get_state()
    assert (st["model"]["provider"], st["model"]["id"]) == ("omnissiah", "default")
    # every provider + model of the staged catalog reached the process —
    # the baseUrl rewrite touches all of them, so a partial catalog would
    # still list here and the boot default alone would not prove it
    available = await live.driver.get_available_models()
    keys = {(m["provider"], m["id"]) for m in available}
    missing = _repo_catalog() - keys
    assert not missing, f"not listed by the process: {sorted(missing)}"
    await harness.release(live)


async def test_switch_takes_effect_on_the_next_request(harness):
    live = await harness.start_session()
    await harness.prompt_and_settle(live, "CODEWORD: before")
    assert harness.router.requests()[-1]["body"]["model"] == "default"

    model = await live.driver.set_model("omnissiah-writer", "Writer")
    assert (model["provider"], model["id"]) == ("omnissiah-writer", "Writer")
    st = await live.driver.get_state()
    assert st["model"]["id"] == "Writer"

    # the router sees it on the next request, not a restart
    harness.router.reset()
    await harness.prompt_and_settle(live, "CODEWORD: after")
    assert harness.router.requests()[-1]["body"]["model"] == "Writer"
    await harness.release(live)


async def test_switch_survives_the_idle_kill(harness):
    """The switch is transcript state: a respawn restores it, and the
    launch line carries no --model."""
    live = await harness.start_session()
    await harness.prompt_and_settle(live, "CODEWORD: pinned")
    await live.driver.set_model("omnissiah-tp4", "Qwen3.8-Flash-Next")

    live2 = await harness.respawn(live)
    st = await live2.driver.get_state()
    assert (st["model"]["provider"], st["model"]["id"]) == (
        "omnissiah-tp4", "Qwen3.8-Flash-Next")
    assert "--model" not in live2.driver.launch.argv
    await harness.release(live2)


async def test_a_switch_never_moves_the_default(harness):
    """The switch is per-session transcript state; settings.json still says
    what a NEW session boots."""
    live = await harness.start_session()
    await harness.prompt_and_settle(live, "CODEWORD: switch me")
    await live.driver.set_model("omnissiah-tp2-1", "Qwen3.8-27B")
    await harness.release(live)

    fresh = await harness.start_session()
    st = await fresh.driver.get_state()
    assert (st["model"]["provider"], st["model"]["id"]) == ("omnissiah", "default")
    await harness.release(fresh)


async def test_unknown_pair_is_a_refusal_not_a_dead_child(harness):
    live = await harness.start_session()
    with pytest.raises(ModelSwitchFailed) as exc:
        await live.driver.set_model("omnissiah", "no-such-model")
    assert "Model not found" in exc.value.reason
    # the child survived the refusal
    assert (await live.driver.get_state())["sessionId"] == live.session_id
    await harness.release(live)


async def test_a_read_only_session_switches_too(harness):
    """A read-only grant's launch line gains no --model, but the session can
    still be switched."""
    live = await harness.start_session(preset="strict")
    argv = " ".join(live.driver.launch.argv)
    assert "--model" not in argv and "--tools" in argv
    await live.driver.set_model("omnissiah-tp4", "Qwen3.8-Flash-Next")
    st = await live.driver.get_state()
    assert st["model"]["id"] == "Qwen3.8-Flash-Next"
    await harness.release(live)
