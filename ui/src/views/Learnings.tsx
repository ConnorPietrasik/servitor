import { Link } from "react-router-dom";
import { LearningCard } from "../components/LearningCard";
import { groupHosts, useLearningsData } from "../learningsCore";

// Phone layout for the review queue; the data/stream discipline lives in
// useLearningsData (learningsCore.ts).
export default function Learnings() {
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
    <div className="page">
      <header className="topbar">
        <Link className="back" to="/">
          ← sessions
        </Link>
        <h1>Findings</h1>
        <button className="btn ghost" onClick={() => void load()}>
          refresh
        </button>
      </header>

      {err && <div className="banner err">{err}</div>}
      {note && (
        <div className="banner" onClick={clearNote}>
          {note}
        </div>
      )}
      {data === null && <div className="muted">loading…</div>}

      {data && (
        <>
          <div className="muted sm">
            {data.counts.pending} waiting · {data.counts.accepted} installed ·{" "}
            {data.counts.rejected} refused. Accepting writes the note into{" "}
            <code>lib/jobs/apply/learnings/</code>, which every session reads
            now — running ones included.
          </div>

          {pending.length === 0 && (
            <div className="empty">
              Nothing waiting. When an agent verifies something about a job
              board — a selector that only commits on Enter, a 200 that does not
              mean saved — it records it here for you.
            </div>
          )}

          {groupHosts(pending).map(([host, list]) => (
            <section key={host}>
              <h2 className="sect with-action">
                {host}
                <span className="muted sm"> · {list.length}</span>
                <button
                  className="btn primary sm"
                  disabled={busy}
                  onClick={() => acceptAll(list.map((r) => r.id), host)}
                >
                  accept all
                </button>
              </h2>
              <ul className="list">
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
            </section>
          ))}

          <h2 className="sect">
            Installed — what every session reads
          </h2>
          {Object.keys(installed).length === 0 && (
            <div className="empty">
              No installed notes yet. They live in the library, one file per
              host, and they are yours to prune: a note that stops being true
              is worse than no note.
            </div>
          )}
          {Object.entries(installed).map(([host, entries]) => (
            <section key={host}>
              <h2 className="sect">
                {host}
                <span className="muted sm"> · {entries.length}</span>
              </h2>
              <ul className="list">
                {entries.map((e) => (
                  <li key={e.id} className="card">
                    <div className="card-main">
                      <div className="card-title">
                        <span className="name">{e.title}</span>
                        <span className="chip idle mono sm-chip" title="the fact's id — the hash of its command and its reason">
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
            </section>
          ))}

          {decided.length > 0 && (
            <>
              <h2 className="sect" onClick={() => setShowDecided((v) => !v)}>
                Answered — {decided.length}{" "}
                <span className="muted sm">{showDecided ? "hide" : "show"}</span>
              </h2>
              {showDecided && (
                <ul className="list">
                  {decided.map((r) => (
                    <li key={r.id} className="card">
                      <div className="card-main">
                        <div className="card-title">
                          <span className="name">{r.title}</span>
                          <span className={`chip ${r.status === "accepted" ? "live" : "warn"}`}>
                            {r.status}
                          </span>
                        </div>
                        <div className="muted sm">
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
            </>
          )}
        </>
      )}
    </div>
  );
}
