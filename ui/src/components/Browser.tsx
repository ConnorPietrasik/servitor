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
  onLinked,
  onClose,
  onClearHandoff,
}: {
  sid: string;
  tick: number; // bumped by the session stream on browser_up/down/handoff
  handoff: string | null;
  frames: Frames; // the viewer's own frame preference, shared with the
  // chat's footer strip
  onLinked: (linked: boolean) => void; // the live screen is up (or not) for
  // this viewer: while it is, this viewer's ask pauses — a frame would be
  // a picture of what already fills the tab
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
  // a refusal (security failure) already says why the pipe is dead; the
  // disconnect that follows must not overwrite it with the generic "closed"
  const refused = useRef(false);

  const load = useCallback(async () => {
    try {
      const s = await api.browserStatus(sid);
      setStatus(s);
      // a status refresh says where the browser is; it does not un-lost a
      // dead pipe — only a new connect's "connect" does
      setPhase((p) => (p === "linked" || p === "lost" ? p : s.up ? "ready" : "down"));
      return s;
    } catch (e) {
      setNote(String(e));
      // a failed status fetch does not change where the pipe is: only the
      // pipe's own events do (mirroring the success path above)
      setPhase((p) => (p === "linked" || p === "lost" ? p : "down"));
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
    onLinked(false);
  }, [onLinked]);

  // leaving the panel closes the pipe (the panel is the only owner)
  useEffect(() => () => disconnect(), [disconnect]);

  async function connect() {
    if (!stage.current || busy.current) return;
    busy.current = true;
    disconnect();
    refused.current = false;
    try {
      const client = new RFB(stage.current, api.browserWsUrl(sid), { shared: true });
      client.scaleViewport = true;
      client.clipViewport = false;
      client.resizeSession = false;
      client.viewOnly = viewOnly;
      client.addEventListener("connect", () => {
        setPhase("linked");
        setNote(null);
        onLinked(true);
      });
      client.addEventListener("disconnect", () => {
        // only the current client may bookkeep: a released, replaced or
        // unmounted pipe belongs to whoever took over (or nobody) — and a
        // close we caused must not spend a status fetch explaining itself
        if (rfb.current !== client) return;
        setPhase("lost");
        onLinked(false);
        // noVNC's disconnect event carries only {clean}: the pipe's close
        // code and reason never reach it, so the honest answer is read from
        // the status — the one place that knows whether the screen's port
        // is even open
        if (!refused.current) void lostNote(client);
      });
      client.addEventListener("securityfailure", (ev) => {
        // the same staleness rule as disconnect: a released client's late
        // refusal must not bookkeep on the pipe that replaced it — or set
        // `refused` and blind that pipe's own lost note
        if (rfb.current !== client) return;
        setPhase("lost");
        refused.current = true;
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

  /* What a dead pipe actually means, from the one place that knows: the
     screen's port, not the socket. The app waits a few seconds for x11vnc
     (it respawns on its own), so a just-dead screen is often back by the
     time this runs — the note then says "reconnect", which is the truth. */
  async function lostNote(client: RFB) {
    const s = await load();
    // the status fetch outlived the pipe: a reconnect (or a stop) took over
    // while it was in flight — its answer belongs to a dead pipe and must
    // not land on the new state (a "closed" note on a live screen)
    if (rfb.current !== client) return;
    if (s && s.up && !s.vnc_port_open) {
      setNote("the screen (x11vnc) is not answering — it comes back on its own; tap reconnect in a moment");
    } else if (s && !s.up) {
      setNote("the browser is down — start it, then reconnect");
    } else {
      setNote("viewer closed — the pipe to the screen dropped; reconnect");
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
    setPhase((p) => (p === "linked" ? "lost" : p));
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
    setPhase((p) => (p === "linked" ? "lost" : p));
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
          // bookkept here, not by the pipe's disconnect event (a released
          // client is already stale by the time it fires): no fetch owed
          <button
            className="btn ghost"
            onClick={() => {
              setPhase("lost");
              setNote(null);
              disconnect();
            }}
          >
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
          this session was created without a browser — its capability grant has
          none. Start a new session with a set that includes the browser.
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
            ? "a thumbnail of the agent's tab — here while you are not on the live "
              + "screen, below the chat's message bar otherwise, hidden while you are "
              + "on the real screen; the stream keeps running for the other viewers of "
              + "this session, and it stops when the last watcher leaves"
            : "off: no thumbnail, and no bytes fetched for you — the session's "
              + "stream only runs while a viewer is watching and has asked"}
        </span>
      </div>
      {s?.watching && s.subject ? (
        // the app's watcher is running (some viewer asked), so the tab it films
        // is worth naming — and worth showing, while this viewer is not on the
        // live screen: the thumbnail is the only view of the tab there is
        // (on the real screen a frame beside it is pure cost, so it hides
        // with the phase)
        <div className="frames-subject">
          {phase !== "linked" && frames.src ? (
            <img src={frames.src} alt="the agent's tab" />
          ) : null}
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
