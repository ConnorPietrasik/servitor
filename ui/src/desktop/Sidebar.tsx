import { Link, useLocation } from "react-router-dom";
import type { SessionRow, UsageResp } from "../types";
import { fmtBytes } from "../format";
import { totalHeld, stateChip } from "../sessionHelpers";

export default function DesktopSidebar({
  sessions,
  usage,
  err,
  creating,
  onNewSession,
}: {
  sessions: SessionRow[] | null;
  usage: UsageResp | null;
  err: string | null;
  creating: boolean;
  onNewSession: () => void;
}) {
  const loc = useLocation();
  const path = loc.pathname;
  const activeSid = path.startsWith("/s/") ? path.slice(3) : null;
  const waiting = (sessions ?? []).reduce((n, s) => n + (s.learnings_pending ?? 0), 0);
  const count = sessions?.length ?? null;
  const held = usage ? totalHeld(usage) : null;
  const gc = usage?.gc_idle_days ?? null;

  return (
    <aside className="d-side">
      <div className="d-side-head">
        <div className="d-brand">
          <span className="d-brand-mark">◇</span>
          Servitor
        </div>
        <div className="d-brand-sub">desktop console</div>
      </div>

      {err && <div className="d-side-err">{err}</div>}

      <nav className="d-nav">
        <Link
          className={`d-nav-item ${path === "/" ? "on" : ""}`}
          to="/"
          title="all sessions"
        >
          <span className="d-nav-ico">▤</span>
          <span className="d-nav-label">Sessions</span>
          {count !== null && <span className="d-nav-count">{count}</span>}
        </Link>
        <Link
          className={`d-nav-item ${path === "/kept" ? "on" : ""}`}
          to="/kept"
          title="kept shelf and shared library"
        >
          <span className="d-nav-ico">▣</span>
          <span className="d-nav-label">Kept &amp; library</span>
        </Link>
        <Link
          className={`d-nav-item ${path === "/learnings" ? "on" : ""}`}
          to="/learnings"
          title="field notes waiting for a human"
        >
          <span className="d-nav-ico">◈</span>
          <span className="d-nav-label">Findings</span>
          {waiting > 0 && <span className="d-nav-count warn">{waiting}</span>}
        </Link>
      </nav>

      <div className="d-new-wrap">
        <button
          className="btn primary wide"
          onClick={onNewSession}
          disabled={creating}
        >
          + New session
        </button>
      </div>

      <div className="d-side-sep" />

      <div className="d-side-h">
        <span>Sessions</span>
        {count !== null && <span>{count}</span>}
      </div>
      <div className="d-side-sessions">
        {sessions === null && <div className="d-side-empty">loading…</div>}
        {sessions && sessions.length === 0 && (
          <div className="d-side-empty">
            No sessions yet. Start one — it gets its own isolated sandbox.
          </div>
        )}
        {sessions?.map((s) => {
          const chip = stateChip(s);
          const on = activeSid === s.id;
          return (
            <Link
              key={s.id}
              className={`d-session-item ${on ? "on" : ""}`}
              to={`/s/${s.id}`}
              title={`${s.display_name || s.id} — ${chip.label}`}
            >
              <div className="d-session-item-top">
                <span className="d-session-name">
                  {s.display_name || s.id.slice(0, 8)}
                </span>
                <span className={chip.cls}>{chip.label}</span>
              </div>
              <div className="d-session-item-meta">
                {s.model && (
                  <span className="d-session-model">
                    {s.model.name ?? s.model.modelId}
                  </span>
                )}
                {s.stable && (
                  <span title="pinned — never released by pressure or idle GC">pinned</span>
                )}
                {s.browser && (
                  <span title={s.browser_handoff ? "needs a human in the browser" : "has its own browser"}>
                    browser{s.browser_handoff ? " ⚠" : ""}
                  </span>
                )}
                {s.learnings_pending > 0 && (
                  <span title={`${s.learnings_pending} field note(s) waiting`}>
                    notes {s.learnings_pending}
                  </span>
                )}
              </div>
            </Link>
          );
        })}
      </div>

      <div className="d-side-foot">
        {usage ? (
          <>
            <div className="d-side-foot-row">
              <span>held</span>
              <span className="d-side-foot-val">{fmtBytes(held)}</span>
            </div>
            {gc !== null && (
              <div className="d-side-foot-row">
                <span>idle GC</span>
                <span className="d-side-foot-val">{gc}d</span>
              </div>
            )}
            {usage.shared_bytes > 0 && (
              <div className="d-side-foot-row">
                <span>shared</span>
                <span className="d-side-foot-val">{fmtBytes(usage.shared_bytes)}</span>
              </div>
            )}
          </>
        ) : (
          <div className="d-side-foot-row">
            <span>meters</span>
            <span className="d-side-foot-val">—</span>
          </div>
        )}
      </div>
    </aside>
  );
}
