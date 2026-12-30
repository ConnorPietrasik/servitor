import { Link } from "react-router-dom";
import type { LearningRow } from "../types";

export function LearningCard(props: {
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
              <Link
                className="btn ghost sm"
                to={`/s/${r.sid}`}
                title="open the session that reported it"
              >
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
