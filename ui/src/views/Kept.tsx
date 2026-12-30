import { Link } from "react-router-dom";
import Confirm from "../components/Confirm";
import { KeptCard } from "../components/KeptCard";
import { fmtBytes } from "../format";
import { useKeptData } from "../keptCore";

function fmtTime(t: number): string {
  return new Date(t * 1000).toLocaleDateString();
}

// Phone layout for the shelf and library; the data/stream discipline lives
// in useKeptData (keptCore.ts).
export default function Kept() {
  const {
    rows, lib, err, askErr, note, ask, busy, load,
    openDelete, confirmDelete, cancelDelete, clearNote,
  } = useKeptData();

  const total = (rows ?? []).reduce((n, r) => n + r.size, 0);

  return (
    <div className="page">
      <header className="topbar">
        <Link className="back" to="/">
          ← sessions
        </Link>
        <h1>Kept files</h1>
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

      {rows === null && <div className="muted">loading…</div>}
      {rows && rows.length === 0 && (
        <div className="empty">
          Nothing kept yet. Open a session's files and press keep on anything
          you want to survive — a kept file costs no extra bytes and is deleted
          only by you.
        </div>
      )}
      {rows && rows.length > 0 && (
        <div className="muted sm">
          {rows.length} file{rows.length === 1 ? "" : "s"} · {fmtBytes(total)} —
          never swept, never overwritten, shared with the sessions that use
          them
        </div>
      )}

      <ul className="list">
        {rows?.map((r) => (
          <KeptCard
            key={r.path}
            row={r}
            kind="keep"
            time={fmtTime(r.mtime)}
            onDelete={() => openDelete("keep", r)}
          />
        ))}
      </ul>

      <h2 className="sect">Library — lib/, what the agent reads</h2>
      <div className="muted sm">
        Saved from a session's files (→ lib). Mounted read-only into every
        session's workdir: the agents read it, only you write it. The host's
        repo sync keeps its own files current; your saves are additive and
        survive syncs.
      </div>
      {lib === null && <div className="muted">loading…</div>}
      {lib && lib.length === 0 && (
        <div className="empty">
          The library is empty. Open a session's files and press → lib on
          anything the agents should be able to read — a save costs no extra
          bytes.
        </div>
      )}
      {lib && lib.length > 0 && (
        <ul className="list">
          {lib.map((r) => (
            <KeptCard
              key={r.path}
              row={r}
              kind="lib"
              time={fmtTime(r.mtime)}
              onDelete={() => openDelete("lib", r)}
            />
          ))}
        </ul>
      )}

      {ask && (
        <Confirm
          title={ask.kind === "keep" ? "Delete a kept file?" : "Delete a library file?"}
          detail={
            ask.kind === "keep"
              ? `${ask.row.path} · ${fmtBytes(ask.row.size)}\n\nThis is the last copy you chose to keep. A session that still has it keeps its own link to the same bytes — if it has no copy, deleting this frees the bytes for good.`
              : `${ask.row.path} · ${fmtBytes(ask.row.size)}\n\nEvery session's agent loses it at once. A file the host's repo pushes will re-land on the next sync; a file you saved from here is gone for good.`
          }
          confirmLabel="delete for good"
          error={askErr}
          busy={busy}
          onCancel={cancelDelete}
          onConfirm={confirmDelete}
        />
      )}
    </div>
  );
}
