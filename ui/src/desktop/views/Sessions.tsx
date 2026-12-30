import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import type { SessionRow, UsageResp } from "../../types";
import { fmtBytes } from "../../format";
import {
  fmtAgo,
  bytesLine,
  stateChip,
  totalHeld,
} from "../../sessionHelpers";

export default function DesktopSessions({
  sessions,
  usage,
  creating,
  deleting,
  deletingId,
  onOpenCreate,
  onToggleStable,
  onDelete,
}: {
  sessions: SessionRow[] | null;
  usage: UsageResp | null;
  creating: boolean;
  deleting: boolean;
  deletingId: string | null;
  onOpenCreate: () => void;
  onToggleStable: (s: SessionRow) => void;
  onDelete: (s: SessionRow) => void;
}) {
  const nav = useNavigate();
  const [query, setQuery] = useState("");
  const rows = sessions ?? [];
  const q = query.trim().toLowerCase();
  const filtered = q
    ? rows.filter((s) => {
        const hay = [
          s.display_name ?? "",
          s.id,
          s.slot,
          s.state,
          s.capabilities?.preset ?? "custom",
          s.model?.name ?? s.model?.modelId ?? "",
        ]
          .join(" ")
          .toLowerCase();
        return hay.includes(q);
      })
    : rows;
  const active = rows.filter((s) => s.busy || s.live_process).length;
  const held = usage ? totalHeld(usage) : null;
  const gc = usage?.gc_idle_days ?? null;

  function open(s: SessionRow) {
    nav(`/s/${s.id}`);
  }

  return (
    <div className="d-view d-sessions">
      <header className="d-view-head">
        <div>
          <h1>Sessions</h1>
          <div className="d-sub">
            {sessions === null
              ? "loading sessions…"
              : `${rows.length} session${rows.length === 1 ? "" : "s"}` +
                (q ? ` · ${filtered.length} shown` : "") +
                (rows.length > 0 ? ` · ${active} active` : "") +
                " — each one runs in its own isolated sandbox."}
          </div>
        </div>
        <div className="d-head-actions">
          <input
            className="d-search"
            type="search"
            placeholder="filter sessions…"
            aria-label="filter sessions"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <button
            className="btn primary"
            onClick={onOpenCreate}
            disabled={creating}
          >
            + New session
          </button>
        </div>
      </header>

      {rows.length > 0 && (
        <div className="d-stats">
          <div className="d-stat">
            <span className="d-stat-label">Sessions</span>
            <span className="d-stat-val">{rows.length}</span>
            <span className="d-stat-sub">registered rows</span>
          </div>
          <div className="d-stat">
            <span className="d-stat-label">Active</span>
            <span className="d-stat-val">{active}</span>
            <span className="d-stat-sub">live processes or runs</span>
          </div>
          <div className="d-stat">
            <span className="d-stat-label">Held bytes</span>
            <span className="d-stat-val">{held === null ? "—" : fmtBytes(held)}</span>
            <span className="d-stat-sub">all session areas</span>
          </div>
          <div className="d-stat">
            <span className="d-stat-label">Idle GC</span>
            <span className="d-stat-val">{gc === null ? "—" : `${gc}d`}</span>
            <span className="d-stat-sub">unpinned sessions swept after</span>
          </div>
        </div>
      )}

      {sessions === null && <div className="muted">loading…</div>}
      {sessions && sessions.length === 0 && (
        <div className="empty">
          No sessions yet. Start one — it gets its own isolated sandbox.
        </div>
      )}
      {sessions && sessions.length > 0 && filtered.length === 0 && (
        <div className="empty">No sessions match “{query}”.</div>
      )}

      {filtered.length > 0 && (
        <>
          <div className="d-list-head">
            <span>Session</span>
            <span>State</span>
            <span>Capabilities</span>
            <span>Model</span>
            <span>Activity</span>
            <span>Held</span>
            <span></span>
          </div>
          {filtered.map((s) => {
            const chip = stateChip(s);
            const heldLine = bytesLine(s, usage);
            const capTitle =
              `capability set: ${s.capabilities?.preset ?? "custom"}` +
              (s.read_only ? " — read-only" : "") +
              (s.capabilities?.prompt ? ` — its own prompt (${s.capabilities.prompt})` : "");
            return (
              <div
                key={s.id}
                className="d-session-row"
                role="link"
                tabIndex={0}
                aria-label={`open session ${s.display_name || s.id}`}
                onClick={() => open(s)}
                onKeyDown={(e) => {
                  if (e.target !== e.currentTarget) return;
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    open(s);
                  }
                }}
              >
                <div className="d-cell d-cell-name">
                  <div className="d-row-title">
                    <span className="d-name">{s.display_name || s.id.slice(0, 8)}</span>
                    {s.stable && (
                      <span className="chip stable" title="pinned — never released by pressure or idle GC">
                        pinned
                      </span>
                    )}
                    {s.browser && (
                      <span
                        className={`chip browser ${s.browser_handoff ? "handoff" : ""}`}
                        title={
                          s.browser_handoff
                            ? `the agent needs a human in the browser: ${s.browser_handoff}`
                            : "this session has its own browser"
                        }
                      >
                        🌐{s.browser_handoff ? " ⚠" : ""}
                      </span>
                    )}
                    {s.learnings_pending > 0 && (
                      <Link
                        className="chip warn"
                        to="/learnings"
                        title={`${s.learnings_pending} field note(s) waiting for you`}
                        onClick={(e) => e.stopPropagation()}
                      >
                        notes {s.learnings_pending}
                      </Link>
                    )}
                  </div>
                  <div className="d-row-sub">
                    <span>{s.slot}</span>
                    <span>{s.config_version ?? "—"}</span>
                    {s.update_waiting && <span className="d-warn">update waiting for idle</span>}
                    {s.new_extensions.map((e) => (
                      <span key={e} className="d-warn">
                        new ext: {e}
                      </span>
                    ))}
                  </div>
                </div>
                <div className="d-cell">
                  <span className={chip.cls}>{chip.label}</span>
                </div>
                <div className="d-cell">
                  {s.capabilities && (
                    <span className="chip stable" title={capTitle}>
                      {s.read_only ? "RO" : "◆"} {s.capabilities.preset ?? "custom"}
                    </span>
                  )}
                </div>
                <div className="d-cell d-cell-model" title="the model this session's process runs">
                  {s.model ? (s.model.name ?? s.model.modelId) : "—"}
                </div>
                <div className="d-cell d-cell-muted" title="last activity">
                  {fmtAgo(s.last_activity)}
                </div>
                <div className="d-cell d-cell-muted" title="bytes held; a release deletes them">
                  {heldLine ?? "—"}
                </div>
                <div className="d-cell d-row-actions">
                  <button
                    className="btn ghost sm"
                    onClick={(e) => {
                      e.stopPropagation();
                      onToggleStable(s);
                    }}
                    title={s.stable ? "unpin (release-eligible)" : "pin (never released by pressure/GC)"}
                  >
                    {s.stable ? "unpin" : "pin"}
                  </button>
                  <button
                    className="btn ghost sm"
                    onClick={(e) => {
                      e.stopPropagation();
                      onDelete(s);
                    }}
                    disabled={deleting && deletingId === s.id}
                    title="release this session now"
                  >
                    delete
                  </button>
                </div>
              </div>
            );
          })}
        </>
      )}
    </div>
  );
}
