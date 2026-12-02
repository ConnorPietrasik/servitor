"""Unit: the guest firewall's per-slot browser rules, generated for real.

The script that applies the guest ruleset is also the only thing standing
between one session's browser and another's: a browser's DevTools port is full
control of that profile — the logged-in sessions inside it — and loopback is
shared by every uid on the box, so the ruleset must drop any uid but the slot's
own (root included only because the app's viewer route connects through it).
These tests run the actual script against stub `id`/`nft` and read the ruleset
it would have installed: enough to prove the derivation (slot i → base+i), the
uid pairing, the position in the chain, and that a bad port base refuses to
touch the live ruleset instead of half-applying.
"""
from __future__ import annotations

import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "guest" / "firewall-nftables.sh"

BASE_ENV = {
    "SERVITOR_PORT": "8443",
    "SERVITOR_EDGE_SUBNET": "10.77.0.0/24",
    "SERVITOR_HOST_BRIDGE_IP": "10.77.0.1",
    "SERVITOR_OPS_SUBNET": "192.168.1.0/24",
    "SERVITOR_BROWSER_CDP_PORT_BASE": "9300",
    "SERVITOR_BROWSER_VNC_PORT_BASE": "5900",
}


def _stubs(bin_dir: Path, slots: int) -> None:
    """`id` answers for slot1..slot<slots> and fails for the rest (a guest image
    with fewer slot users must still get a ruleset); `nft` records what it was
    given instead of touching the kernel."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    nft = bin_dir / "nft"
    nft.write_text('#!/usr/bin/env bash\ncat > "$NFT_OUT"\n')
    ident = bin_dir / "id"
    ident.write_text(
        "#!/usr/bin/env bash\n"
        'n="${2#slot}"\n'
        f"if [ \"$n\" -ge 1 ] 2>/dev/null && [ \"$n\" -le {slots} ] 2>/dev/null; then "
        f"echo $((9000 + n)); exit 0; fi\n"
        "exit 1\n"
    )
    for f in (nft, ident):
        f.chmod(f.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP)


def _run(tmp_path: Path, slots: int = 15, **over) -> subprocess.CompletedProcess:
    out = tmp_path / "ruleset.nft"
    _stubs(tmp_path / "bin", slots)
    env = {
        "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
        "NFT_OUT": str(out),
        **BASE_ENV,
        **over,
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60
    )
    if proc.returncode == 0:
        proc.ruleset = out.read_text() if out.exists() else ""
    return proc


def _browser_rules(ruleset: str) -> list[str]:
    return [
        ln.strip()
        for ln in ruleset.splitlines()
        if "browser endpoint" in ln and ln.strip().startswith("iifname")
    ]


def test_every_slot_gets_its_own_pair_before_the_loopback_accept(tmp_path):
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    rules = _browser_rules(r.ruleset)
    assert len(rules) == 30, "one pair per slot user (slot16 has no uid in this stub)"
    for i in range(1, 16):
        uid = 9000 + i
        for port in (9300 + i, 5900 + i):
            hits = [x for x in rules if f"tcp dport {port} " in x]
            assert hits == [
                f'iifname "lo" tcp dport {port} meta skuid != {uid} meta skuid != 0 drop '
                f'comment "slot{i} browser endpoint: its own uid + root only"'
            ], f"slot{i} port {port}: {hits}"


def test_the_pin_precedes_the_loopback_accept_that_would_otherwise_allow_everything(tmp_path):
    """Order is the mechanism: the chain policy is drop but `iif "lo" accept`
    admits all loopback traffic, so a browser rule placed after it is a rule that
    never runs."""
    r = _run(tmp_path)
    lines = [ln.strip() for ln in r.ruleset.splitlines()]
    accept = lines.index('iif "lo" accept')
    pinned = [i for i, ln in enumerate(lines) if ln.startswith("iifname") and "browser endpoint" in ln]
    assert pinned and all(i < accept for i in pinned), "browser pins must precede the lo accept"
    assert accept < lines.index('ct state established,related accept')
    assert 'ip saddr { 10.77.0.0/24 } tcp dport 8443 accept comment "servitor api — edge subnet only"' in r.ruleset
    assert "policy drop" in r.ruleset


def test_the_stray_standard_port_drop_precedes_the_loopback_accept(tmp_path):
    """The stray listener's port is the library's fixed default, not a
    deployment value: the drop is written against the VNC standard port
    (5900), and like the pins it must precede the loopback accept or it
    never runs."""
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    lines = [ln.strip() for ln in r.ruleset.splitlines()]
    drops = [
        i for i, ln in enumerate(lines)
        if ln.startswith("iifname") and "vnc standard port" in ln
    ]
    assert len(drops) == 1, "exactly one stray-port drop, and it is the standard port"
    assert 'tcp dport 5900 drop' in lines[drops[0]], \
        "the stray listener keeps the library's default (5900) whatever the pool base is"
    accept = lines.index('iif "lo" accept')
    assert all(i < accept for i in drops), "the stray-port drop must precede the lo accept"


def test_a_moved_vnc_base_does_not_move_the_stray_port_drop(tmp_path):
    """The stray listener stays on 5900 when the pool moves (-rfbport only
    moves the v4 listener), so the drop must stay on 5900 too: dropping the
    moved base instead would close a port nobody listens on and leave the
    stray door open on 5900."""
    r = _run(tmp_path, SERVITOR_BROWSER_VNC_PORT_BASE="6100")
    assert r.returncode == 0, r.stderr
    lines = r.ruleset.splitlines()
    stray = [ln for ln in lines if "vnc standard port" in ln]
    assert stray and 'tcp dport 5900 drop' in stray[0], \
        "the drop follows the protocol constant, not the pool base"
    assert not any("tcp dport 6100 drop" in ln for ln in lines), \
        "the moved base is nobody's: no drop may follow it"


def test_a_guest_with_no_slot_users_still_gets_a_ruleset(tmp_path):
    """The unit taking ssh with it is the worst failure mode here: no slot users
    means no browser rules, not no firewall."""
    r = _run(tmp_path, slots=0)
    assert r.returncode == 0, r.stderr
    assert _browser_rules(r.ruleset) == []
    assert 'iif "lo" accept' in r.ruleset


@pytest.mark.parametrize(
    "over",
    [
        {"SERVITOR_BROWSER_CDP_PORT_BASE": "65530"},  # past the end of the range
        {"SERVITOR_BROWSER_VNC_PORT_BASE": "65525"},  # fits alone, not with 16 slots
        {"SERVITOR_BROWSER_CDP_PORT_BASE": "0"},
        {"SERVITOR_BROWSER_CDP_PORT_BASE": "nine-thousand"},
    ],
)
def test_a_base_that_cannot_carry_the_pool_refuses_to_touch_the_ruleset(tmp_path, over):
    r = _run(tmp_path, **over)
    assert r.returncode == 1, "a malformed base must exit, not apply a half-built chain"
    assert "browser port base" in (r.stderr + r.stdout)
    assert not (tmp_path / "ruleset.nft").exists() or "flush ruleset" not in (
        tmp_path / "ruleset.nft"
    ).read_text()


def test_the_script_carries_no_hardcoded_uid(tmp_path):
    """uids come from the passwd database; a rule with a literal uid in the script
    would silently mis-pin after any change to the slot pool."""
    src = SCRIPT.read_text()
    assert "9000" not in src and "9020" not in src
    assert 'id -u "slot$i"' in src


def test_the_pinned_slot_range_is_the_browser_pool():
    """The firewall pins slot1..slotN and the app refuses to plan a browser past
    N — two constants in two languages that must not drift. Pinning FEWER than
    the app plans would answer on a port every other slot could drive, so the
    numbers are pinned together here rather than left to the reader of two
    files."""
    import re

    from app.iso.browser import SLOT_MAX

    script = SCRIPT.read_text()
    (pinned,) = re.findall(r"for i in \$\(seq 1 (\d+)\); do", script)
    assert int(pinned) == SLOT_MAX, (
        f"the firewall pins slot1..slot{pinned} but the app plans browsers for "
        f"slot1..slot{SLOT_MAX}")
