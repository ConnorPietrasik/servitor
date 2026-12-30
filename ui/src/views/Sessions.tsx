import { Link, useNavigate } from "react-router-dom";
import Confirm from "../components/Confirm";
import NewSession from "../components/NewSession";
import { fmtAgo, bytesLine, confirmDetail, stateChip } from "../sessionHelpers";
import { useSessionsData, useSessionCreate, useSessionDelete } from "../sessionsCore";

export default function Sessions() {
  const nav = useNavigate();
  const { sessions: rows, usage: use, err, setErr, clearErr, load, toggleStable } = useSessionsData();
  const {
    creating, askCreate, caps, createErr, openCreate, create, saveSet, deleteSet, cancelCreate,
  } = useSessionCreate(nav, setErr, undefined, clearErr);
  const {
    askDelete, deleting, deleteErr, askDeleteSession, doDelete, cancelDelete,
  } = useSessionDelete(load, setErr, clearErr);

  // the badge costs no fetch: the rows already carry the count
  const waiting = (rows ?? []).reduce((n, s) => n + (s.learnings_pending ?? 0), 0);

  return (
    <div className="page">
      <header className="topbar">
        <h1>Servitor</h1>
        <div className="actions">
          <Link
            className="btn ghost"
            to="/learnings"
            title="field notes the agents recorded — waiting for you to accept or refuse"
          >
            findings
            {waiting > 0 && (
              <span className="chip warn sm-chip" style={{ marginLeft: 6 }}>
                {waiting}
              </span>
            )}
          </Link>
          <Link className="btn ghost" to="/kept" title="files you kept past their session">
            kept
          </Link>
          <button className="btn primary" onClick={() => void openCreate()} disabled={creating}>
            + New session
          </button>
        </div>
      </header>

      {err && <div className="banner err">{err}</div>}
      {rows === null && <div className="muted">loading…</div>}

      {rows && rows.length === 0 && (
        <div className="empty">
          No sessions yet. Start one — it gets its own isolated sandbox.
        </div>
      )}

      <ul className="list">
        {rows?.map((s) => {
          const chip = stateChip(s);
          const held = bytesLine(s, use);
          return (
            <li key={s.id} className="card">
              <Link className="card-main" to={`/s/${s.id}`}>
                <div className="card-title">
                  <span className="name">{s.display_name || s.id.slice(0, 8)}</span>
                  <span className={chip.cls}>{chip.label}</span>
                  {s.capabilities && (
                    <span
                      className="chip stable"
                      title={
                        `capability set: ${s.capabilities.preset ?? "custom"}` +
                        (s.read_only ? " — read-only" : "") +
                        (s.capabilities.prompt
                          ? ` — its own prompt (${s.capabilities.prompt})`
                          : "")
                      }
                    >
                      {s.read_only ? "🔒" : "◆"} {s.capabilities.preset ?? "custom"}
                    </span>
                  )}
                  {s.stable && <span className="chip stable" title="stable pin">📌</span>}
                  {s.learnings_pending > 0 && (
                    <Link
                      className="chip warn"
                      to="/learnings"
                      title={`${s.learnings_pending} field note(s) this session recorded, waiting for you`}
                    >
                      🧠 {s.learnings_pending}
                    </Link>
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
                </div>
                <div className="card-meters">
                  <span title="slot">{s.slot}</span>
                  <span title="config version">{s.config_version ?? "—"}</span>
                  {/* the live row's model; an offline row shows nothing */}
                  {s.model && (
                    <span title="model this session's process runs">
                      {s.model.name ?? s.model.modelId}
                    </span>
                  )}
                  <span title="last activity">{fmtAgo(s.last_activity)}</span>
                </div>
                {held && (
                  <div className="card-notes">
                    <span title="bytes this session holds; a release deletes them">
                      {held}
                    </span>
                  </div>
                )}
                {(s.update_waiting || s.new_extensions.length > 0) && (
                  <div className="card-notes">
                    {s.update_waiting && <span>update waiting for idle</span>}
                    {s.new_extensions.map((e) => (
                      <span key={e}>new ext: {e}</span>
                    ))}
                  </div>
                )}
              </Link>
              <button
                className="btn ghost"
                onClick={() => toggleStable(s)}
                title={s.stable ? "unpin (release-eligible)" : "pin (never released by pressure/GC)"}
              >
                {s.stable ? "unpin" : "pin"}
              </button>
              <button
                className="btn ghost"
                onClick={() => askDeleteSession(s)}
                disabled={deleting && askDelete?.id === s.id}
                title="release this session now"
              >
                delete
              </button>
            </li>
          );
        })}
      </ul>

      {askCreate && caps && (
        <NewSession
          caps={caps}
          busy={creating}
          error={createErr}
          onCreate={(choice) => void create(choice)}
          onSave={(body) => void saveSet(body)}
          onDelete={(id) => void deleteSet(id)}
          onCancel={cancelCreate}
        />
      )}

      {askDelete && (
        <Confirm
          title="Delete this session?"
          detail={confirmDetail(askDelete, use)}
          confirmLabel="delete session"
          busy={deleting}
          error={deleteErr}
          onCancel={cancelDelete}
          onConfirm={() => void doDelete()}
        />
      )}
    </div>
  );
}
