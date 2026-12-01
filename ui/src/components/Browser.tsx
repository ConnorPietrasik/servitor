// The human's window into a session's browser: the noVNC canvas, plus the two
// things only a person can do — take over (login, captcha, the irreversible
// submit) and hand it back.
//
// It renders only what the app reports: `GET …/browser` on open and one refetch
// per browser event on the session stream. The canvas is one websocket that
// lives exactly as long as this panel is open — closing it closes the pipe, and
// the run never notices (a dropped viewer is a dropped SSE).
import RFB from "@novnc/novnc";
import { useCallback, useEffect, useRef, useState } from "react";

import * as api from "../api";
import type { Frames } from "../components/Frames";
import type { BrowserStatus } from "../types";

type Phase = "loading" | "down" | "ready" | "linked" | "lost";

export function BrowserPanel({
  sid,
  tick,
  handoff,
  frames,
  onClose,
  onClearHandoff,
}: {
  sid: string;
  tick: number; // bumped by the session stream on browser_up/down/handoff
  handoff: string | null;
  frames: Frames; // the viewer's own frame preference, shared with the header
  onClose: () => void;
  onClearHandoff: () => void;
}) {
  const [status, setStatus] = useState<BrowserStatus | null>(null);
  const [phase, setPhase] = useState<Phase>("loading");
  const [note, setNote] = useState<string | null>(null);
  const [viewOnly, setViewOnly] = useState(false);
  const stage = useRef<HTMLDivElement | null>(null);
  const rfb = useRef<RFB | null>(null);
  const busy = useRef(false);

  const load = useCallback(async () => {
    try {
      const s = await api.browserStatus(sid);
      setStatus(s);
      setPhase((p) => (p === "linked" ? p : s.up ? "ready" : "down"));
      return s;
    } catch (e) {
      setNote(String(e));
      setPhase("down");
      return null;
    }
  }, [sid]);

  // open: one status fetch. events: one more. nothing polls.
  useEffect(() => {
    void load();
  }, [load, tick]);

  const disconnect = useCallback(() => {
    if (rfb.current) {
      rfb.current.disconnect();
      rfb.current = null;
    }
    if (stage.current) stage.current.replaceChildren();
  }, []);

  // leaving the panel closes the pipe (the panel is the only owner)
  useEffect(() => () => disconnect(), [disconnect]);

  async function connect() {
    if (!stage.current || busy.current) return;
    busy.current = true;
    disconnect();
    try {
      const client = new RFB(stage.current, api.browserWsUrl(sid), { shared: true });
      client.scaleViewport = true;
      client.clipViewport = false;
      client.resizeSession = false;
      client.viewOnly = viewOnly;
      client.addEventListener("connect", () => {
        setPhase("linked");
        setNote(null);
      });
      client.addEventListener("disconnect", (ev) => {
        setPhase("lost");
        const reason = ev?.detail?.reason;
        setNote(reason ? `viewer closed: ${reason}` : "viewer closed");
      });
      client.addEventListener("securityfailure", (ev) => {
        setPhase("lost");
        setNote(`viewer refused: ${ev?.detail?.reason ?? ev?.detail?.status ?? "?"}`);
      });
      rfb.current = client;
      client.focus();
    } catch (e) {
      setPhase("lost");
      setNote(String(e));
    } finally {
      busy.current = false;
    }
  }

  async function start() {
    setNote("starting the browser…");
    try {
      const out = await api.browserStart(sid);
      const s = await load();
      setNote(out.note ?? null);
      if (s?.up && stage.current) void connect();
    } catch (e) {
      setNote(String(e));
    }
  }

  /* Stopping is the human's other explicit act: it takes the stack down for
     the session (profile untouched — wipe is the only thing that touches it).
     The viewer goes with it: there is no screen left to hold a pipe to. */
  async function stopBrowser() {
    setNote("stopping the browser…");
    disconnect();
    try {
      const out = await api.browserStop(sid);
      setNote(`browser stopped: ${out.stopped} process(es) signalled`);
      await load();
    } catch (e) {
      setNote(String(e));
    }
  }

  /* The profile is the slot's real, durable Chrome profile — the logins it has
     accumulated are why a slot stays warm. Deleting it is never automatic, so
     it lives behind a confirm here and a human's click. */
  async function wipe() {
    const mb = s ? (s.profile.bytes / 1024 / 1024).toFixed(0) : "?";
    if (
      !window.confirm(
        `Wipe ${s?.slot ?? "this slot"}'s browser profile?\n\n` +
          `This deletes its saved logins, cookies, credentials and autofill ` +
          `(about ${mb} MB), and stops the browser. Anyone using this slot will ` +
          "have to log in again through the viewer.\n\nThis cannot be undone.",
      )
    )
      return;
    disconnect();
    setNote("wiping the profile…");
    try {
      const out = await api.browserWipe(sid);
      setNote(out.wiped ? `profile wiped: ${out.files} file(s) deleted` : "nothing to wipe");
      await load();
    } catch (e) {
      setNote(String(e));
    }
  }

  const s = status;
  const linked = phase === "linked";
  return (
    <div className="browser-panel">
      <div className="browser-bar">
        <span className={`chip ${s?.up ? "live" : "idle"}`}>
          {s?.up ? "browser up" : "browser down"}
        </span>
        {s && (
          <span className="browser-meta" title="this slot's own endpoints (loopback only)">
            {s.slot} · :{s.display} · cdp {s.cdp_port ?? ""}
          </span>
        )}
        <label className="browser-toggle" title="watch, do not touch">
          <input
            type="checkbox"
            checked={viewOnly}
            onChange={(e) => {
              setViewOnly(e.target.checked);
              if (rfb.current) rfb.current.viewOnly = e.target.checked;
            }}
          />
          watch only
        </label>
        <div className="spacer" />
        {linked ? (
          <button className="btn ghost" onClick={disconnect}>
            release screen
          </button>
        ) : (
          <button className="btn primary" onClick={() => void connect()} disabled={!s?.up}>
            {phase === "lost" ? "reconnect" : "take control"}
          </button>
        )}
        {s?.up && (
          <button
            className="btn ghost"
            onClick={() => void stopBrowser()}
            title="stop this slot's browser (the profile is kept — wipe is the only thing that deletes it)"
          >
            stop browser
          </button>
        )}
        <button className="btn ghost" onClick={onClose} aria-label="close">
          ✕
        </button>
      </div>

      {handoff && (
        <div className="banner warn">
          <span>the agent needs a human: {handoff}</span>
          <button className="btn ghost" onClick={onClearHandoff}>
            done, hand back
          </button>
        </div>
      )}
      {note && <div className="banner info">{note}</div>}

      {s && !s.wanted && (
        <div className="banner info">
          this session was created without a browser — it is create-time, like
          strict. Start a new session with the browser checkbox on.
        </div>
      )}
      {s && s.wanted && s.problems.length > 0 && (
        <div className="banner warn">
          {s.problems.map((p) => (
            <div key={p}>{p}</div>
          ))}
        </div>
      )}

      {s && !s.up && phase !== "linked" && (
        <div className="browser-empty">
          <p>
            No browser answering on {s.slot}&rsquo;s port
            {s.golden.entries > 0
              ? ""
              : ` — and ${s.golden.path} ${
                  s.golden.exists ? "holds no seed profile" : "does not exist"
                }, so this one starts empty`}.
          </p>
          <button className="btn primary" onClick={() => void start()}>
            start browser
          </button>
        </div>
      )}

      <div className="browser-stage" hidden={phase !== "linked"} ref={stage} />

      <div className="frames-row">
        <label className="toggle">
          <input
            type="checkbox"
            checked={frames.enabled}
            onChange={(e) => frames.setEnabled(e.target.checked)}
          />
          live frames
        </label>
        <span className="muted">
          {frames.enabled
            ? "a thumbnail of the agent's tab in the chat header — hidden while this "
              + "viewer is on the real screen (below); the stream keeps running for "
              + "the other viewers of this session, and it stops when the last "
              + "watcher leaves"
            : "off: no thumbnail, and no bytes fetched for you — the session's "
              + "stream only runs while a viewer is watching and has asked"}
        </span>
      </div>
      {s?.watching && s.subject ? (
        // the app's watcher is running (some viewer asked), so the tab it films
        // is worth naming — but the bytes belong to the chat header: rendering a
        // thumbnail of a screen already on screen would be pure cost
        <div className="frames-subject">
          <span className="muted">filming {s.subject.title || s.subject.url}</span>
        </div>
      ) : null}

      {s && (
        <details className="browser-detail">
          <summary>details</summary>
          <div>
            profile {s.profile.path} — this slot's own, kept between sessions
          </div>
          <div>
            {s.profile.files} file(s), {(s.profile.bytes / 1024 / 1024).toFixed(1)} MB
            {s.profile.age_days !== null &&
              ` · last written ${s.profile.age_days.toFixed(0)} d ago`}
          </div>
          <div className="browser-wipe">
            <button className="btn ghost" onClick={() => void wipe()}>
              wipe profile
            </button>
            <span className="browser-wipe-hint">
              deletes this slot's saved logins — only if they have gone stale
            </span>
          </div>
          <div>
            golden seed {s.golden.path} —{" "}
            {s.golden.exists
              ? `${s.golden.owner} ${octal(s.golden.mode)} · ${
                  s.golden.entries > 0
                    ? "copies into a slot that has never had a profile"
                    : "empty: the directory exists but holds nothing, so a first "
                      + "browser of any slot starts with no logins"
                }`
              : "absent (each slot keeps its own profile)"}
          </div>
          <div>x11vnc port {s.vnc_port_open ? "open" : "closed"}</div>
          <div>log {s.log}</div>
        </details>
      )}
    </div>
  );
}

function octal(mode: number | null): string {
  return mode === null ? "?" : `0${mode.toString(8)}`;
}
