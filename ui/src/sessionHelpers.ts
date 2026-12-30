import type { SessionRow, UsageResp } from "./types";
import { fmtBytes } from "./format";

export function fmtAgo(ts: number | null | undefined): string {
  if (!ts) return "—";
  const s = Math.max(0, (Date.now() - ts * 1000) / 1000);
  if (s < 60) return `${Math.floor(s)}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

function heldBytes(s: SessionRow, u: UsageResp | null): number {
  const mine = u?.by_session?.[s.id];
  if (!mine) return 0;
  return Object.entries(mine)
    .filter(([k]) => k !== "files")
    .reduce((n, [, v]) => n + v, 0);
}

// "4.1 GB held · GC in 3d" — the two numbers that make pin-or-download a
// decision instead of a surprise. A release sweeps the session's files with
// everything else, so an unpinned session holding something you care about
// has to be pinned (or downloaded) BEFORE the idle GC reaches it.
export function bytesLine(s: SessionRow, u: UsageResp | null): string | null {
  const mine = u?.by_session?.[s.id];
  if (!mine) return null;
  // every per-session area the server bills (the same set release deletes
  // and area_footprint counts) — sum them all except the file count, so a
  // new area on the server can never silently drop out of this number
  const bytes = heldBytes(s, u);
  const parts: string[] = [];
  if (bytes > 0) parts.push(`${fmtBytes(bytes)} held`);
  const idleDays = u?.gc_idle_days ?? null;
  if (!s.stable && idleDays && s.last_activity) {
    const left = idleDays * 86400 - (Date.now() / 1000 - s.last_activity);
    if (left > 0 && left < 4 * 86400) {
      parts.push(left > 86400 ? `GC in ${Math.ceil(left / 86400)}d` : `GC in ${Math.ceil(left / 3600)}h`);
    }
  }
  return parts.length ? parts.join(" · ") : null;
}

export function totalHeld(u: UsageResp | null): number {
  if (!u?.by_session) return 0;
  let n = 0;
  for (const areas of Object.values(u.by_session))
    for (const [k, v] of Object.entries(areas))
      if (k !== "files") n += v;
  return n;
}

// The sheet's "exact consequence" line. bytesLine may be a bare "GC in …"
// countdown (zero bytes held) — only a byte count belongs in "swept (…)",
// so the countdown stays on the list row, not in the consequence.
export function confirmDetail(s: SessionRow, u: UsageResp | null): string {
  const bytes = heldBytes(s, u);
  const swept = bytes > 0 ? ` (${fmtBytes(bytes)} held)` : "";
  const notes =
    s.learnings_pending > 0
      ? ` Its ${s.learnings_pending} field note(s) stay in the findings queue (they are not files).`
      : "";
  return `${s.display_name || s.id.slice(0, 8)}\n\nReleased now: any active run is aborted, and its files${swept} and transcript are deleted. Files you kept (the kept shelf) survive.${notes}`;
}

export function stateChip(s: SessionRow): { label: string; cls: string } {
  if ((s.dialogs_pending ?? 0) > 0)
    return { label: `awaiting reply (${s.dialogs_pending})`, cls: "chip warn" };
  if (s.busy) return { label: "running", cls: "chip live" };
  if (s.live_process) return { label: "live", cls: "chip live" };
  if (s.interrupted) return { label: "interrupted", cls: "chip warn" };
  if (s.state === "draining") return { label: "draining", cls: "chip warn" };
  if (s.state === "cleaning") return { label: "cleaning", cls: "chip warn" };
  return { label: "idle", cls: "chip idle" };
}
