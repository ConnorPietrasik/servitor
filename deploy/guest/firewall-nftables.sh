#!/usr/bin/env bash
# Guest nftables: default-deny input; admit SERVITOR_PORT from
# the edge subnet ONLY (plus loopback, established/related, ops SSH from
# the host's edge-bridge IP /32 + the ops LAN subnet). All values from
# the 0600 env file — nothing hardcoded here.
# IPv4-only in v1 (the edge subnet is the host's docker network).
set -euo pipefail

: "${SERVITOR_PORT:?SERVITOR_PORT required (env file)}"
: "${SERVITOR_EDGE_SUBNET:?SERVITOR_EDGE_SUBNET required (env file)}"
: "${SERVITOR_HOST_BRIDGE_IP:?SERVITOR_HOST_BRIDGE_IP required (env file)}"
: "${SERVITOR_OPS_SUBNET:?SERVITOR_OPS_SUBNET required (env file)}"
# The browser pool's port bases (slot i gets base+i). They default to what
# app/env.py documents, and default rather than fail. A guest that runs no
# browser simply has no such ports open.
: "${SERVITOR_BROWSER_CDP_PORT_BASE:=9300}"
: "${SERVITOR_BROWSER_VNC_PORT_BASE:=5900}"

# fail closed on malformed values before touching the live ruleset
[[ "$SERVITOR_PORT" =~ ^[0-9]+$ ]] && (( SERVITOR_PORT >= 1 && SERVITOR_PORT <= 65535 )) \
  || { echo "bad SERVITOR_PORT: $SERVITOR_PORT" >&2; exit 1; }
[[ "$SERVITOR_EDGE_SUBNET" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$ ]] \
  || { echo "bad SERVITOR_EDGE_SUBNET: $SERVITOR_EDGE_SUBNET" >&2; exit 1; }
[[ "$SERVITOR_HOST_BRIDGE_IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] \
  || { echo "bad SERVITOR_HOST_BRIDGE_IP: $SERVITOR_HOST_BRIDGE_IP" >&2; exit 1; }
[[ "$SERVITOR_OPS_SUBNET" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$ ]] \
  || { echo "bad SERVITOR_OPS_SUBNET: $SERVITOR_OPS_SUBNET" >&2; exit 1; }
for base in "$SERVITOR_BROWSER_CDP_PORT_BASE" "$SERVITOR_BROWSER_VNC_PORT_BASE"; do
  [[ "$base" =~ ^[0-9]+$ ]] && (( base >= 1 && base + 16 <= 65535 )) \
    || { echo "bad browser port base: $base" >&2; exit 1; }
done

# Per-slot loopback pinning, one pair per browser slot, discovered from the
# passwd database (uids are never hardcoded here either). A browser's CDP port
# is full control of that profile — the logged-in sessions inside it — and
# loopback is otherwise shared by every uid on the box, so each pair is
# reachable by its own slot uid and by root (the app's viewer route) and by no
# other uid.
# The range is the browser pool: app/iso/browser.py:SLOT_MAX refuses to plan a
# browser for a slot outside it, precisely so that no browser is ever handed a
# port this loop never pins. If the two ever disagree, a slot gets a refusal
# (loud, in its status) — never an open port.
#
# One port outside the pool is still worth closing: x11vnc's libvncserver
# opens the VNC STANDARD port (5900, display 0) on IPv6 (all interfaces) in
# addition to the slot's own port — -rfbport moves only the v4 port, the v6
# listener keeps the library's default — and the first instance to start
# holds it. Unpinned, that is a second door to one slot's screen that every
# slot uid — and any process that becomes one — may walk through (x11vnc's
# own allow check admits the v6 loopback as the v4 one). The drop therefore
# follows the protocol constant, not the pool base: a moved base must not
# move the door (a base whose pool would reach 5900 is refused by the env
# gate, app/env.py, so the constant is never a slot endpoint). Written out
# like the sshd port below. Drop it for everyone, root included; the stray
# socket stays open but unreachable — x11vnc runs with -noipv6, but the
# flag never reaches libvncserver's socket, so this rule is what closes it.
BROWSER_RULES=""
BROWSER_RULES+="		iifname \"lo\" tcp dport 5900 drop comment \"vnc standard port: x11vnc's stray default listener is unpinned; closed for every uid, root included\"
"
for i in $(seq 1 16); do
  uid="$(id -u "slot$i" 2>/dev/null)" || continue
  for port in $((SERVITOR_BROWSER_CDP_PORT_BASE + i)) $((SERVITOR_BROWSER_VNC_PORT_BASE + i)); do
    # a real newline per rule (a variable expansion, never a command
    # substitution, carries it into the ruleset below)
    BROWSER_RULES+="		iifname \"lo\" tcp dport $port meta skuid != $uid meta skuid != 0 drop comment \"slot$i browser endpoint: its own uid + root only\"
"
  done
done

cat <<EOF | nft -f -
flush ruleset
table inet servitor {
	chain input {
		type filter hook input priority 0; policy drop;
		# BEFORE the loopback accept: the browser endpoints live on lo and are
		# pinned to the uid that owns them (rules built above; empty when the
		# image has no slot users, which is a broken image either way)
$BROWSER_RULES
		iif "lo" accept
		ct state established,related accept
		ct state invalid drop
		ip saddr { $SERVITOR_EDGE_SUBNET } tcp dport $SERVITOR_PORT accept comment "servitor api — edge subnet only"
		# ops ssh from the host bridge IP AND the ops subnet: the host's
		# own ssh to the VM sources the host's EDGE BRIDGE IP (the kernel
		# picks the output-interface address for the connected route) —
		# admit exactly that /32 (the full edge segment would put every
		# edge container on sshd's doorstep; LAN-only would lock the host
		# out of its own VM). A LAN workstation (host forward rule, no
		# SNAT) keeps its LAN source address — hence the ops subnet too.
		ip saddr { $SERVITOR_HOST_BRIDGE_IP/32, $SERVITOR_OPS_SUBNET } tcp dport 22 accept comment "ops ssh — host bridge IP + LAN"
	}
	chain forward {
		type filter hook forward priority 0; policy drop;
	}
	chain output {
		type filter hook output priority 0; policy accept;
	}
}
EOF

echo "nftables applied: port $SERVITOR_PORT from $SERVITOR_EDGE_SUBNET; ssh from $SERVITOR_HOST_BRIDGE_IP/32 + $SERVITOR_OPS_SUBNET; default-deny"
