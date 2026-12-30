import Confirm from "../../components/Confirm";
import { KeptCard } from "../../components/KeptCard";
import { fmtBytes } from "../../format";
import { useKeptData } from "../../keptCore";

function fmtTime(t: number): string {
  return new Date(t * 1000).toLocaleString();
}

// Desktop two-column layout for the shelf and library; the data/stream
// discipline lives in useKeptData (keptCore.ts).
export default function DesktopKept() {
  const {
    rows, lib, err, askErr, note, ask, busy, load,
    openDelete, confirmDelete, cancelDelete, clearNote,
  } = useKeptData();

  const total = (rows ?? []).reduce((n, r) => n + r.size, 0);
  const libTotal = (lib ?? []).reduce((n, r) => n + r.size, 0);

  return (
    <div className="d-view d-kept">
      <header className="d-view-head">
        <div>
          <h1>Kept &amp; Library</h1>
          <div className="d-sub">
            Bytes you chose to keep past their session, and the human-curated
            library every agent reads read-only.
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

      <div className="d-kept-grid">
        <section className="d-kept-col">
          <div className="d-col-head">
            <h2>Kept shelf</h2>
            <span className="d-col-meta">
              {rows === null
                ? "loading…"
                : `${rows.length} file${rows.length === 1 ? "" : "s"} · ${fmtBytes(total)}`}
            </span>
          </div>
          <div className="d-col-desc">
            Never swept, never overwritten, shared with the sessions that use
            them — a kept file costs no extra bytes and is deleted only by you.
          </div>

          {rows === null && <div className="muted">loading…</div>}
          {rows && rows.length === 0 && (
            <div className="empty">
              Nothing kept yet. Open a session's files and press keep on anything
              you want to survive.
            </div>
          )}
          {rows && rows.length > 0 && (
            <ul className="list">
              {rows.map((r) => (
                <KeptCard
                  key={r.path}
                  row={r}
                  kind="keep"
                  time={fmtTime(r.mtime)}
                  onDelete={() => openDelete("keep", r)}
                />
              ))}
            </ul>
          )}
        </section>

        <section className="d-kept-col">
          <div className="d-col-head">
            <h2>Library — lib/</h2>
            <span className="d-col-meta">
              {lib === null
                ? "loading…"
                : `${lib.length} file${lib.length === 1 ? "" : "s"} · ${fmtBytes(libTotal)}`}
            </span>
          </div>
          <div className="d-col-desc">
            Saved from a session's files (→ lib) and mounted read-only into every
            session's workdir: the agents read it, only you write it. The host's
            repo sync keeps its own files current; your saves are additive and
            survive syncs.
          </div>

          {lib === null && <div className="muted">loading…</div>}
          {lib && lib.length === 0 && (
            <div className="empty">
              The library is empty. Open a session's files and press → lib on
              anything the agents should be able to read.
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
        </section>
      </div>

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
