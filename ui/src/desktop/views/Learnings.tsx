import { LearningCard } from "../../components/LearningCard";
import { groupHosts, useLearningsData } from "../../learningsCore";

// Desktop layout for the review queue; the data/stream discipline lives in
// useLearningsData (learningsCore.ts).
export default function DesktopLearnings() {
  const {
    data, err, note, showDecided, setShowDecided, busy,
    moveFor, moveHost, setMoveHost, load,
    acceptAll, acceptOne, rejectOne, pruneInstalled, restoreOne,
    openMove, acceptMove, cancelMove, clearNote,
  } = useLearningsData();

  const rows = data?.learnings ?? [];
  const pending = rows.filter((r) => r.status === "pending");
  const decided = rows.filter((r) => r.status !== "pending");
  const installed = data?.installed ?? {};

  return (
    <div className="d-view d-learnings">
      <header className="d-view-head">
        <div>
          <h1>Findings</h1>
          <div className="d-sub">
            {data
              ? `${data.counts.pending} waiting · ${data.counts.accepted} installed · ${data.counts.rejected} refused. Accepting writes the note into lib/jobs/apply/learnings/, which every session reads now — running ones included.`
              : "Field notes the agents recorded — waiting for you to accept or refuse."}
          </div>
        </div>
        <div className="d-head-actions">
          <button className="btn ghost" onClick={() => void load()}>
            refresh
          </button>
        </div>
      </header>

      {err && <div className="banner err">{err}</div>}
      {note && (
        <div className="banner d-note" onClick={clearNote}>
          {note}
        </div>
      )}
      {data === null && <div className="muted">loading…</div>}

      {data && (
        <>
          <section className="d-lsec">
            <div className="d-col-head">
              <h2>Waiting for review</h2>
              <span className="d-col-meta">{pending.length} pending</span>
            </div>
            {pending.length === 0 && (
              <div className="empty">
                Nothing waiting. When an agent verifies something about a job
                board — a selector that only commits on Enter, a 200 that does
                not mean saved — it records it here for you.
              </div>
            )}
            {groupHosts(pending).map(([host, list]) => (
              <div key={host} className="d-host-block">
                <div className="d-host-head">
                  <h3>{host}</h3>
                  <span className="d-col-meta">· {list.length}</span>
                  <button
                    className="btn primary sm"
                    disabled={busy}
                    onClick={() => acceptAll(list.map((r) => r.id), host)}
                  >
                    accept all
                  </button>
                </div>
                <ul className="d-lcards">
                  {list.map((r) => (
                    <LearningCard
                      key={r.id}
                      row={r}
                      busy={busy}
                      moveFor={moveFor?.id === r.id ? moveHost : null}
                      onMoveOpen={() => openMove(r)}
                      onMoveChange={setMoveHost}
                      onMove={acceptMove}
                      onMoveCancel={cancelMove}
                      onAccept={() => acceptOne(r.id, host)}
                      onReject={() => rejectOne(r.id)}
                    />
                  ))}
                </ul>
              </div>
            ))}
          </section>

          <section className="d-lsec">
            <div className="d-col-head">
              <h2>Installed — what every session reads</h2>
              <span className="d-col-meta">
                {Object.values(installed).reduce((n, e) => n + e.length, 0)} note(s)
              </span>
            </div>
            {Object.keys(installed).length === 0 && (
              <div className="empty">
                No installed notes yet. They live in the library, one file per
                host, and they are yours to prune: a note that stops being true
                is worse than no note.
              </div>
            )}
            {Object.entries(installed).map(([host, entries]) => (
              <div key={host} className="d-host-block">
                <div className="d-host-head">
                  <h3>{host}</h3>
                  <span className="d-col-meta">· {entries.length}</span>
                </div>
                <ul className="d-lcards">
                  {entries.map((e) => (
                    <li key={e.id} className="card">
                      <div className="card-main">
                        <div className="card-title">
                          <span className="name">{e.title}</span>
                          <span
                            className="chip idle mono sm-chip"
                            title="the fact's id — the hash of its command and its reason"
                          >
                            {e.id}
                          </span>
                        </div>
                        <div className="learn-fact mono">{e.verified}</div>
                        <div className="learn-why">{e.because}</div>
                        <div className="row btn-row">
                          <button
                            className="btn ghost sm"
                            disabled={busy}
                            title="this note is no longer true — drop it from the library"
                            onClick={() => pruneInstalled(host, e.id)}
                          >
                            prune
                          </button>
                        </div>
                      </div>
                    </li>
                  ))}
                </ul>
              </div>
            ))}
          </section>

          {decided.length > 0 && (
            <section className="d-lsec">
              <div className="d-col-head">
                <h2>Answered</h2>
                <span className="d-col-meta">{decided.length} decided</span>
                <button
                  className="btn ghost sm"
                  onClick={() => setShowDecided((v) => !v)}
                >
                  {showDecided ? "hide" : "show"}
                </button>
              </div>
              {showDecided && (
                <ul className="d-lcards">
                  {decided.map((r) => (
                    <li key={r.id} className="card">
                      <div className="card-main">
                        <div className="card-title">
                          <span className="name">{r.title}</span>
                          <span className={`chip ${r.status === "accepted" ? "live" : "warn"}`}>
                            {r.status}
                          </span>
                        </div>
                        <div className="learn-why">
                          {r.host} · {r.verified}
                        </div>
                        <div className="row btn-row">
                          <button
                            className="btn ghost sm"
                            disabled={busy}
                            title="put it back in the queue"
                            onClick={() => restoreOne(r.id)}
                          >
                            undo
                          </button>
                        </div>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </section>
          )}
        </>
      )}
    </div>
  );
}
