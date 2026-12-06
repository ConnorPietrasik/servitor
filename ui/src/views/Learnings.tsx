import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import * as api from "../api";
import type { LearningRow, LearningsResp } from "../types";

// The review queue: the agents' field notes, waiting for a human.
export default function Learnings() {
  const [data, setData] = useState<LearningsResp | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [showDecided, setShowDecided] = useState(false);
  const [busy, setBusy] = useState(false);
  const [moveFor, setMoveFor] = useState<LearningRow | null>(null);
  const [moveHost, setMoveHost] = useState("");

  const load = useCallback(async () => {
    try {
      setData(await api.listLearnings());
      setErr(null);
    } catch (e) {
      setErr(String(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    let unsub: (() => void) | null = null;
    const attach = () => {
      if (unsub) return;
      unsub = api.subscribeGlobal(
        () => void load(),
        () => void load(),
        ["learnings_staged", "learnings_changed", "lib_deleted"],
      );
    };
    const onVis = () => {
      if (document.hidden) {
        unsub?.();
        unsub = null;
      } else {
        void load();
        attach();
      }
    };
    document.addEventListener("visibilitychange", onVis);
    if (!document.hidden) attach();
    return () => {
      unsub?.();
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [load]);

  async function act(fn: () => Promise<unknown>, done: string) {
    setBusy(true);
    try {
      await fn();
      setNote(done);
      await load();
    } catch (e) {
      setErr(String(e));
    } finally {
      setBusy(false);
    }
  }

  const rows = data?.learnings ?? [];
  const pending = rows.filter((r) => r.status === "pending");
  const decided = rows.filter((r) => r.status !== "pending");
  const installed = data?.installed ?? {};

  // one section per host: a board is the unit a human reads
  const hosts = (list: LearningRow[]) => {
    const by = new Map<string, LearningRow[]>();
    for (const r of list) {
      const arr = by.get(r.host) ?? [];
      arr.push(r);
      by.set(r.host, arr);
    }
    return [...by.entries()].sort((a, b) => a[0].localeCompare(b[0]));
  };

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
        <div className="banner" onClick={() => setNote(null)}>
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

          {hosts(pending).map(([host, list]) => (
            <section key={host}>
              <h2 className="sect with-action">
                {host}
                <span className="muted sm"> · {list.length}</span>
                <button
                  className="btn primary sm"
                  disabled={busy}
                  onClick={() =>
                    void act(
                      () => api.acceptLearnings(list.map((r) => r.id)),
                      `installed ${list.length} note(s) for ${host}`,
                    )
                  }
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
                    onMoveOpen={() => {
                      setMoveFor(r);
                      setMoveHost(r.host);
                    }}
                    onMoveChange={setMoveHost}
                    onMove={() =>
                      void act(async () => {
                        await api.acceptLearnings([r.id], moveHost.trim());
                        setMoveFor(null);
                      }, `installed ${r.id} for ${moveHost.trim()}`)
                    }
                    onMoveCancel={() => setMoveFor(null)}
                    onAccept={() =>
                      void act(
                        () => api.acceptLearnings([r.id]),
                        `installed ${r.id} for ${host}`,
                      )
                    }
                    onReject={() =>
                      void act(
                        () => api.rejectLearnings([r.id]),
                        `refused ${r.id} (undo is in the answered list)`,
                      )
                    }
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
                          onClick={() =>
                            void act(
                              () => api.pruneInstalled(host, e.id),
                              `pruned ${e.id} from ${host}`,
                            )
                          }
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
                            onClick={() =>
                              void act(
                                () => api.restoreLearnings([r.id]),
                                `${r.id} is waiting again`,
                              )
                            }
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

function LearningCard(props: {
  row: LearningRow;
  busy: boolean;
  moveFor: string | null;
  onMoveOpen: () => void;
  onMoveChange: (v: string) => void;
  onMove: () => void;
  onMoveCancel: () => void;
  onAccept: () => void;
  onReject: () => void;
}) {
  const { row: r, busy } = props;
  return (
    <li className="card">
      <div className="card-main">
        <div className="card-title">
          <span className="name">{r.title}</span>
          {r.hits > 1 && (
            <span className="chip warn sm-chip" title={`${r.hits} session(s) reported this`}>
              ×{r.hits}
            </span>
          )}
        </div>
        <div className="learn-fact mono">{r.verified}</div>
        <div className="learn-why">{r.because}</div>
        {(r.board || r.job || r.url || r.seen) && (
          <div className="card-meters">
            {r.board && <span title="board">{r.board}</span>}
            {r.job && <span title="job this was learned on">{r.job}</span>}
            {r.seen && <span title="recorded">{r.seen}</span>}
            {r.session_live ? (
              <Link className="btn ghost sm" to={`/s/${r.sid}`} title="open the session that reported it">
                session
              </Link>
            ) : (
              <span className="muted sm" title="the session that reported it is gone">
                session gone
              </span>
            )}
            {r.url && (
              <a className="btn ghost sm" href={r.url} target="_blank" rel="noreferrer">
                posting
              </a>
            )}
          </div>
        )}
        {(r.already || r.duplicate_of || r.known_from) && (
          <div className="learn-flags">
            {r.already && (
              <span className="chip warn" title="accepting adds nothing">
                already installed for {r.already}
              </span>
            )}
            {r.duplicate_of && (
              <span className="chip warn" title="same command, different reason — keep one">
                same command as {r.duplicate_of}
              </span>
            )}
            {r.known_from && (
              <span className="chip warn" title="the hand-written board notes already say this">
                in {r.known_from}
              </span>
            )}
          </div>
        )}
        {props.moveFor === null ? (
          <div className="row btn-row">
            <button className="btn primary sm" disabled={busy} onClick={props.onAccept}>
              accept → lib
            </button>
            <button className="btn ghost sm" disabled={busy} onClick={props.onReject}>
              refuse
            </button>
            <button
              className="btn ghost sm"
              disabled={busy}
              title="the note belongs under another host (the board, not this posting's domain)"
              onClick={props.onMoveOpen}
            >
              → other host
            </button>
          </div>
        ) : (
          <div className="row btn-row">
            <input
              className="input learn-move"
              value={props.moveFor}
              onChange={(e) => props.onMoveChange(e.target.value)}
              placeholder="host to file it under"
              aria-label="host to file it under"
            />
            <button
              className="btn primary sm"
              disabled={busy || !props.moveFor.trim()}
              title="name the host to file it under"
              onClick={props.onMove}
            >
              accept there
            </button>
            <button className="btn ghost sm" onClick={props.onMoveCancel}>
              cancel
            </button>
          </div>
        )}
      </div>
    </li>
  );
}
