import { Link, useParams } from "react-router-dom";
import * as api from "../api";
import { useChatSession } from "../chatCore";
import Message, { CompactionRow } from "../components/Message";
import Files from "../components/Files";
import { BrowserPanel } from "../components/Browser";
import { FrameThumb } from "../components/Frames";
import Capabilities from "../components/Capabilities";
import Dialogs from "../components/Dialogs";
import ModelPicker from "../components/ModelPicker";
import { fmtBytes } from "../format";
import { rowKey } from "../rows";
import { thinkKey } from "../panels";

export default function Chat() {
  const { sid } = useParams<{ sid: string }>();
  return sid ? <ChatSession key={sid} sid={sid} /> : null;
}

function ChatSession({ sid }: { sid: string }) {
  const {
    row, refreshRow, msgs, rows, tools, running, sending, dialogs, refreshDialogs,
    settings, patchSettings, text, setText, send, onAbort, closeSession, closing,
    renaming, nameDraft, setNameDraft, setRenaming, commitName, nameCancel,
    banner, setBanner, dropping, setDropping, jobs, pending, jobTasks,
    sendFiles, onFiles, retryJob, resumePending, discardPending,
    catalog, model, modelLabel, picking, setPicking, modelBusy, modelErr,
    setModelErr, pickModel, showCaps, setShowCaps, subview, setSubview,
    fileEv, browserTick, setScreenLinked, frames,
    listRef, onScroll, jumpToBottom, atBottom, lastUserId, editAt,
    openCompaction, setOpenCompaction, thinkingShown, toolShown,
    setThinkingShown, setToolShown,
  } = useChatSession(sid);

  return (
    <div className="page chat">
      <header className="topbar">
        <Link to="/" className="back" aria-label="back">
          ←
        </Link>
        <div className="title">
          {renaming ? (
            <input
              className="name-input"
              autoFocus
              value={nameDraft}
              aria-label="session name"
              onChange={(e) => setNameDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") (e.target as HTMLInputElement).blur();
                else if (e.key === "Escape") {
                  nameCancel.current = true;
                  (e.target as HTMLInputElement).blur();
                }
              }}
              onBlur={() => {
                const cancel = nameCancel.current;
                nameCancel.current = false;
                if (cancel) setRenaming(false);
                else void commitName();
              }}
            />
          ) : (
            <button
              className="name"
              title="tap to name this session"
              onClick={() => {
                if (!row) return;
                // an unnamed session's display_name is the minted id prefix,
                // not a name to edit: the editor opens EMPTY for it, so the
                // human's first keystroke is their word, not a deletion
                setNameDraft(row.named ? row.display_name || "" : "");
                setRenaming(true);
              }}
            >
              {row?.display_name || sid.slice(0, 8)}
            </button>
          )}
          {row?.capabilities && (
            <button
              className="chip stable"
              title={
                `capability set: ${row.capabilities.preset ?? "custom"}` +
                (row.read_only ? " (read-only)" : "") +
                (row.capabilities.prompt
                  ? ` — its own prompt: ${row.capabilities.prompt}`
                  : "") +
                " — tap to see what this session can do"
              }
              onClick={() => setShowCaps(true)}
            >
              {row.read_only ? "🔒" : "◆"} {row.capabilities.preset ?? "custom"}
            </button>
          )}
          {row?.browser && (
            <button
              className={`chip browser ${row.browser_handoff ? "handoff" : ""}`}
              title={
                row.browser_handoff
                  ? `the agent asked for a human: ${row.browser_handoff}`
                  : "this session's own browser"
              }
              onClick={() => setSubview("browser")}
            >
              🌐{row.browser_handoff ? " ⚠" : ""}
            </button>
          )}
          {row && row.learnings_pending > 0 && (
            <Link
              className="chip warn"
              to="/learnings"
              title={`${row.learnings_pending} field note(s) this session recorded, waiting for you`}
            >
              🧠 {row.learnings_pending}
            </Link>
          )}
          <span className={`chip ${running ? "live" : "idle"}`}>
            {running ? "running" : row?.live_process ? "idle" : "offline"}
          </span>
          {catalog && catalog.models.length > 1 ? (
            <button
              className="chip model"
              title="this session's model — tap to switch"
              onClick={() => {
                setModelErr(null);
                setPicking(true);
              }}
            >
              {modelLabel(model)}
            </button>
          ) : (
            // one model declared (or the catalog not loaded yet): nothing
            // to choose, so this labels rather than opens
            <span
              className="chip model"
              title={catalog ? "this config declares one model" : "this session's model"}
            >
              {modelLabel(model)}
            </span>
          )}
        </div>
        <div className="actions">
          <button
            className={`btn ${row?.stable ? "primary" : "ghost"}`}
            onClick={async () => {
              try {
                await api.setStable(sid, !row?.stable);
                await refreshRow(sid);
              } catch (e) {
                setBanner(String(e));
              }
            }}
          >
            {row?.stable ? "📌 pinned" : "pin"}
          </button>
          <button
            className="btn ghost"
            onClick={() => {
              const s = window.confirm(
                running
                  ? "Close this session? A run is active — it will be aborted first, then the session released."
                  : "Close this session? It will be released: its files and transcript are deleted.",
              );
              if (s) void closeSession();
            }}
            disabled={closing}
          >
            {closing ? "closing…" : "close"}
          </button>
        </div>
      </header>

      <nav className="tabs">
        {(row?.browser
          ? (["chat", "files", "browser"] as const)
          : (["chat", "files"] as const)
        ).map((t) => (
          <button
            key={t}
            className={`tab ${subview === t ? "on" : ""}`}
            onClick={() => setSubview(t)}
          >
            {t}
          </button>
        ))}
      </nav>

      {banner && <div className="banner err">{banner}</div>}

      {subview === "chat" && (
        <>
          <div className="chat-body">
            <div className="messages" ref={listRef} onScroll={onScroll}>
              {rows.map(({ m, key, tail }) => {
                if (m.role === "compaction") {
                  return (
                    <CompactionRow
                      key={rowKey(m)}
                      m={m}
                      open={openCompaction.get(key) ?? false}
                      onOpen={(o) =>
                        setOpenCompaction((cur) => new Map(cur).set(key, o))
                      }
                    />
                  );
                }
                const tool =
                  m.role === "assistant"
                    ? tools.filter((t) =>
                        m.tool_calls.some((tc) => tc.id === t.toolCallId),
                      )
                    : [];
                return (
                  <Message
                    key={rowKey(m)}
                    m={m}
                    thinkingOpen={(b) => thinkingShown(thinkKey(key, b))}
                    onToggleThinking={(b, o) =>
                      setThinkingShown(thinkKey(key, b), o)
                    }
                    toolOpen={toolShown}
                    onToggleTool={setToolShown}
                    tools={tool}
                    streaming={tail && running}
                    onEdit={
                      m.role === "user" && m.text !== "" && m.id !== lastUserId
                        ? editAt
                        : undefined
                    }
                  />
                );
              })}
              {msgs.length === 0 && !running && (
                <div className="empty">No messages yet — start below.</div>
              )}
            </div>
            {!atBottom && (
              <button className="jump" onClick={jumpToBottom}>
                ↓ latest
              </button>
            )}
          </div>

          {/* pending extension dialogs: the run waits on the human here */}
          <Dialogs
            sid={sid}
            dialogs={dialogs}
            onChanged={() => void refreshDialogs()}
          />

          <div
            className={`composer${dropping ? " dropping" : ""}`}
            onDragOver={(e) => {
              e.preventDefault();
              setDropping(true);
            }}
            onDragLeave={() => setDropping(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDropping(false);
              sendFiles(Array.from(e.dataTransfer?.files ?? []));
            }}
          >
            {dropping && <div className="drop-hint">drop to upload</div>}
            {jobs.length > 0 && (
              <div className="uploads">
                {jobs.map((j) => (
                  <div key={j.id} className={`up ${j.status}`}>
                    <span className="up-name" title={j.name}>
                      {j.name}
                    </span>
                    {j.status === "uploading" && (
                      <>
                        <span className="bar" aria-label="uploaded so far">
                          <span
                            className="fill"
                            style={{
                              width: `${Math.round((j.sent / Math.max(j.total, 1)) * 100)}%`,
                            }}
                          />
                        </span>
                        <span className="muted sm">
                          {fmtBytes(j.sent)} / {fmtBytes(j.total)}
                        </span>
                        <button
                          className="btn ghost xs"
                          onClick={() => { void jobTasks.current[j.id]?.cancel(); }}
                        >
                          cancel
                        </button>
                      </>
                    )}
                    {j.status === "done" && <span className="muted sm">✓ uploaded</span>}
                    {j.status === "cancelled" && (
                      <span className="muted sm">cancelled — nothing was delivered</span>
                    )}
                    {j.status === "failed" && (
                      <>
                        <span className="muted sm" title={j.error}>
                          stopped at {fmtBytes(j.sent)} — {j.error}
                        </span>
                        <button className="btn xs" onClick={() => retryJob(j.id)}>
                          resume
                        </button>
                      </>
                    )}
                  </div>
                ))}
              </div>
            )}
            {pending.length > 0 && (
              <div className="uploads pending">
                {pending.map((r) => (
                  <div key={r.upload_id} className="up pending">
                    <span className="up-name" title={r.name}>
                      unfinished: {r.name} ({fmtBytes(r.total)})
                    </span>
                    <label className="mini">
                      <input
                        type="file"
                        style={{ display: "none" }}
                        onChange={(e) => {
                          const f = e.target.files?.[0];
                          if (f) resumePending(r, f);
                          e.target.value = "";
                        }}
                      />
                      <span className="btn xs">pick the same file to finish</span>
                    </label>
                    <button className="btn ghost xs" onClick={() => void discardPending(r)}>
                      discard
                    </button>
                  </div>
                ))}
              </div>
            )}
            <div className="row settings-row">
              <label className="mini" title="expanded by default: reasoning is streamed as it happens">
                <input
                  type="checkbox"
                  checked={settings.expand_thinking}
                  onChange={(e) =>
                    patchSettings({ expand_thinking: e.target.checked })
                  }
                />
                thinking
              </label>
              <label className="mini" title="expanded by default: tool arguments and output are streamed as they happen">
                <input
                  type="checkbox"
                  checked={settings.expand_tools}
                  onChange={(e) =>
                    patchSettings({ expand_tools: e.target.checked })
                  }
                />
                tools
              </label>
              <label className="mini">
                coalesce{" "}
                <select
                  value={settings.coalesce}
                  onChange={(e) => {
                    patchSettings({ coalesce: Number(e.target.value) });
                  }}
                >
                  {[0, 50, 150, 300].map((v) => (
                    <option key={v} value={v}>
                      {v === 0 ? "off" : `${v}ms`}
                    </option>
                  ))}
                </select>
              </label>
              <label className="mini grow">
                <input
                  type="file"
                  multiple
                  style={{ display: "none" }}
                  onChange={(e) => {
                    onFiles(e.target.files);
                    e.target.value = "";
                  }}
                />
                <span
                  className="btn ghost sm"
                  onClick={() => {
                    const el = document.querySelector<HTMLInputElement>(
                      '.settings-row input[type="file"]:not([webkitdirectory])',
                    );
                    el?.click();
                  }}
                >
                  attach
                </span>
              </label>
              {/* a whole folder, the tree shape included: the pick's relative
                  paths are the upload names, so the inbox keeps the folders
                  (each file uploads independently and resumes independently) */}
              <label className="mini">
                <input
                  type="file"
                  style={{ display: "none" }}
                  {...({ webkitdirectory: "", directory: "" } as Record<string, string>)}
                  onChange={(e) => {
                    onFiles(e.target.files);
                    e.target.value = "";
                  }}
                />
                <span
                  className="btn ghost sm"
                  onClick={() => {
                    const el = document.querySelector<HTMLInputElement>(
                      '.settings-row input[webkitdirectory]',
                    );
                    el?.click();
                  }}
                >
                  folder
                </span>
              </label>
            </div>
            <div className="row send-row">
              <textarea
                className="input"
                rows={2}
                disabled={sending}
                placeholder={
                  running ? "steer the run…" : "message… (send = steer while running)"
                }
                value={text}
                onChange={(e) => setText(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    void send("auto");
                  }
                }}
              />
              <div className="send-btns">
                <button
                  className="btn ghost"
                  onClick={() => void send("followup")}
                  disabled={!running || sending || !text.trim()}
                  title="queue a follow-up turn in the current run"
                >
                  follow-up
                </button>
                <button
                  className="btn primary"
                  onClick={() => void send("auto")}
                  disabled={sending || !text.trim()}
                >
                  {running ? "steer" : "send"}
                </button>
              </div>
            </div>
            {/* always-visible abort while a run is active */}
            {running && (
              <button className="btn danger wide" onClick={() => void onAbort()}>
                ■ abort
              </button>
            )}
          </div>

          {/* the agent's tab, below the message bar: big enough to watch while
              the run streams and the human types — one tap for the real
              screen. It renders nothing until this viewer turns frames on
              (the "live frames" toggle on the browser tab); the 🌐 chip in
              the header is the way in either way. A session with no browser in
              its grant has nothing to film, and a placeholder that opens an
              absent panel is worse than nothing */}
          {row?.browser && frames.enabled ? (
            <div className="frame-strip">
              <FrameThumb frames={frames} onOpen={() => setSubview("browser")} />
            </div>
          ) : null}
        </>
      )}

      {subview === "files" && (
        // keyed per session: /s/A → /s/B keeps this element mounted, and
        // everything in it (rows, kept/in-lib badges) is session-scoped —
        // the remount is the reset. It costs a 304, not a fetch: the
        // per-sid listings are module-cached, the badges are localStorage
        <Files
          key={sid}
          sid={sid}
          ev={fileEv}
          onAttached={(name) => {
            setText((cur) =>
              cur.trim().length === 0
                ? `I put ${name} in inbox/ — start from that.`
                : `${cur}\n\nI also put ${name} in inbox/.`,
            );
            setSubview("chat");
          }}
        />
      )}

      {subview === "browser" && (
        // mounted only while this tab is showing: leaving it unmounts the
        // panel, and the panel's cleanup closes the viewer websocket. A
        // browser nobody is looking at must not hold a pipe open.
        <BrowserPanel
          key={sid}
          sid={sid}
          tick={browserTick}
          handoff={row?.browser_handoff ?? null}
          frames={frames}
          showIdle
          onLinked={setScreenLinked}
          onClose={() => setSubview("chat")}
          onClearHandoff={async () => {
            try {
              await api.browserHandoff(sid, null);
              await refreshRow(sid);
            } catch (e) {
              setBanner(String(e));
            }
          }}
        />
      )}
      {showCaps && (
        <Capabilities sid={sid} onClose={() => setShowCaps(false)} />
      )}
      {picking && catalog && (
        <ModelPicker
          catalog={catalog}
          current={model}
          busy={modelBusy}
          error={modelErr}
          onPick={(m) => void pickModel(m)}
          onClose={() => {
            setPicking(false);
            setModelErr(null);
          }}
        />
      )}
    </div>
  );
}
