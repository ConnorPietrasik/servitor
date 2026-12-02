// Live frames of the tab the agent is looking at, for whoever is watching.
//
// The rules this hook exists to keep:
// - **Frames are asked for, and the tell is re-told only when it can be
//   stale.** The app opens its DevTools connection to the browser only while
//   the ask is outstanding, and stops it on its own when the session's stream
//   loses its subscriber — a locked phone stops paying without anyone saying
//   goodbye. The server's memory of asks is volatile: an app restart wipes
//   it, and a viewer's off clears it for everyone. So the tell goes out once
//   per session and is re-told only where that memory can be gone — a
//   resync from scratch (a gap), this viewer's stream down and back (a
//   hidden tab, or a transport reconnect that may resume with no gap at all:
//   a restart hides behind either, and a fresh hub can pass the stale cursor
//   before we are back), and the server saying the ask was cleared
//   (`browser_frame_off`). A pause with the stream still up (the files tab,
//   the live screen) never re-tells.
// - **ON is automatic, OFF is a user act.** A viewer that is looking, wants
//   bytes, is visible, and is not staring at the live screen holds the ask,
//   no gesture needed. The files tab, a hidden tab and the live screen up
//   all pause this viewer's CONSUMING (a frame would be a picture of what
//   already fills the tab, or nothing at all) and send nothing: while the
//   stream stays up (files tab, live screen) the cast simply keeps running
//   and the pause stops only this viewer's byte fetches, and a hidden tab's
//   return re-tells when its stream is back. An "off" is sent only by the
//   checkbox: mount, hide and unmount never say no, because there is no
//   viewer identity — a "no" would stop the SESSION's stream for every
//   viewer (including ones that wanted it), and a viewer who leaves or locks
//   is not a viewer who refused. The stream ends when the last watcher's
//   stream closes (the app counts subscribers), and a remembered ask revives
//   it on the return.
// - **The preference is the viewer's, not the session's** (localStorage), and
//   a default-off viewer mounting sends nothing — it darkens nobody else's
//   footer.
// - **A cast has a generation.** The app re-creates the cast on every
//   reap-and-restart (a reap, an off, the idle kill), and each new one numbers
//   its frames from 1 again: this resets its bookkeeping on a HIGHER gen and
//   drops a lower one — a pointer from a superseded cast is stale whatever
//   its seq says, and a fresh cast's low seq is not.
// - **Bytes ride the pointer event, never a timer.** The stream says "seq 41
//   exists"; this fetches it once. No seq is asked twice, an old seq is
//   dropped, a 404 (the page moved on) is silence, not an error, and an answer
//   that arrives behind a newer one is dropped (a late fetch must not un-apply
//   the frame it was superseded by — and must not revoke the newer frame's URL
//   on its way out). A viewer that never asked drops the pointers unread and
//   pays nothing.
// - **Object URLs are revoked as they are replaced** — a viewer held open for
//   an hour must not accumulate a hundred jpegs in the phone's memory.
import { useCallback, useEffect, useRef, useState } from "react";

import * as api from "../api";
import type { FramePointer } from "../types";

export interface Frames {
  enabled: boolean;
  setEnabled: (on: boolean) => void;
  src: string | null;
  pointer: FramePointer | null;
  /** feed one `browser_frame` event from the session stream */
  offer: (p: FramePointer) => void;
  /** the session's frame stream is off (a viewer's off, session-wide): the
   *  server no longer holds this viewer's ask — the next resume or stream
   *  edge re-tells it, but nothing is re-told right now (that would undo the
   *  other viewer's off the moment it lands) */
  askCleared: () => void;
}

export function useFrames(sid: string, active: boolean, streamGen: number): Frames {
  const [enabled, setEnabledState] = useState<boolean>(() => api.framesWanted());
  const [src, setSrc] = useState<string | null>(null);
  const [pointer, setPointer] = useState<FramePointer | null>(null);
  const url = useRef<string | null>(null);
  const seen = useRef(0);
  // the cast generation the bookkeeping above belongs to (the rules above)
  const gen = useRef(0);
  // whether this viewer is consuming right now ("am I looking, do I want
  // bytes, is the page visible") — a pointer is billed to this viewer only
  // while this holds
  const asked = useRef(false);
  // the sid this mount told the server about: a watch(true) sent, no
  // watch(false) since, and the tell not since cleared as suspect — the
  // server's memory of asks is volatile (a restart wipes it, a viewer's off
  // clears it, this viewer's stream can be down for any of it), so the mark
  // is dropped on those edges and the next sync re-tells; a pause with the
  // stream still up keeps it
  const toldFor = useRef<string | null>(null);

  const sendWatch = useCallback(
    (on: boolean) => {
      void api.browserWatch(sid, on).catch(() => undefined);
    },
    [sid],
  );

  // the tell: owed when it has not gone out for this sid, or went out and
  // the server's memory of it has since been cleared (a resync, a viewer's
  // off) — never re-told by a pause alone
  const sync = useCallback(() => {
    const want = active && enabled && !document.hidden;
    if (want && toldFor.current !== sid) {
      sendWatch(true);
      toldFor.current = sid;
    }
    asked.current = want;
  }, [active, enabled, sendWatch]);

  // OFF is the checkbox's word only: a "no" is session-wide,
  // so every automatic transition — mount, hide, unmount — stays silent, and
  // the app's subscriber count decides when the stream actually ends. ON
  // needs no send here: the effect's sync() below asks on the same change, and
  // a second POST would just re-ask what the ask already is
  const setEnabled = useCallback(
    (on: boolean) => {
      api.setFramesWanted(on);
      setEnabledState(on);
      if (!on) {
        sendWatch(false);
        // the app has been told: the next ON must re-tell the ask, so the
        // tell-mark goes with it
        toldFor.current = null;
      }
    },
    [sendWatch],
  );

  const drop = useCallback(() => {
    if (url.current) URL.revokeObjectURL(url.current);
    url.current = null;
    seen.current = 0;
    gen.current = 0;
    setSrc(null);
    setPointer(null);
  }, []);

  const offer = useCallback(
    (p: FramePointer) => {
      if (!asked.current) return; // another viewer's ask is not this viewer's bill
      if (!p || typeof p.seq !== "number" || typeof p.gen !== "number") return;
      if (p.gen < gen.current) return; // a pointer from a superseded cast, arrived
      // late: its seq belongs to a dead stream
      if (p.gen !== gen.current) {
        // a fresh cast: its seq restarts at 1, so the old bookkeeping is not
        // staleness detection — it is a wall
        gen.current = p.gen;
        seen.current = 0;
      }
      if (p.seq <= seen.current) return; // older than what is already up: the
      // current thumbnail's title is still the true one, so the state is untouched
      seen.current = p.seq;
      setPointer(p);
      const seq = p.seq;
      const castGen = p.gen;
      void api
        .browserFrame(sid, seq)
        .then((blob) => {
          if (!blob) return; // rolled over: the next pointer is under a second away
          // re-created while this fetch was in flight (its seq restarts at 1),
          // or the viewer remounted: this blob belongs to a dead stream — a
          // higher seq is not freshness across a generation, and revoking the
          // newer frame's URL would break it
          if (castGen !== gen.current || seq < seen.current) return;
          const next = URL.createObjectURL(blob);
          const old = url.current;
          url.current = next;
          setSrc(next);
          if (old) URL.revokeObjectURL(old);
        })
        .catch(() => {
          /* a frame is never worth an error banner */
        });
    },
    [sid],
  );

  // the ask: automatic ON (this viewer is looking, wants bytes, the page is
  // visible), silent on every other transition
  useEffect(() => {
    if (!sid) return;
    sync();
    const onVis = () => {
      if (document.hidden) {
        // the stream goes down with the tab: a restart can hide behind the
        // hide and no gap would ever be seen, so the tell-mark goes with the
        // stream — the show's sync re-tells
        toldFor.current = null;
      }
      sync();
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      document.removeEventListener("visibilitychange", onVis);
      // no "off" on the way out: a leaving viewer is not a refusing one
      asked.current = false;
      drop();
    };
  }, [sid, sync, drop]);

  // the session stream is back from uncertain server state — a gap resync or
  // a transport reconnect (a restart can hide behind either, and a fresh hub
  // re-issues ids from 1, so the resume may be continuous over the hole):
  // the server's memory of asks may be gone — the tell-mark goes with the
  // edge and the next sync re-tells
  const lastGen = useRef(0);
  useEffect(() => {
    if (!sid || streamGen === lastGen.current) return;
    lastGen.current = streamGen;
    toldFor.current = null;
    sync();
  }, [streamGen, sync]);

  // the server dropped the ask (a viewer's off, session-wide): the tell-mark
  // goes with it, and the current frame with it — a frozen frame reads as
  // live. The next resume or stream edge re-tells; see the interface
  const askCleared = useCallback(() => {
    toldFor.current = null;
    drop();
  }, [drop]);

  return { enabled, setEnabled, src, pointer, offer, askCleared };
}

/** The chat footer's thumbnail (below the message bar): what the agent is
 * looking at, one tap from the real viewer. Chat renders it only for a session
 * that has a browser at all, and it renders nothing until this viewer turns
 * frames on (the browser tab's "live frames" toggle) — the 🌐 chip in the
 * header is the way in either way. On the browser tab itself, the same bytes
 * sit beside the "filming …" line while the live screen is not up. */
export function FrameThumb({
  frames,
  onOpen,
}: {
  frames: Frames;
  onOpen: () => void;
}) {
  if (!frames.enabled) return null;
  const title = frames.pointer?.title || frames.pointer?.url || "";
  return (
    <button
      className="btn frame-thumb"
      onClick={onOpen}
      title={title ? `the agent's tab: ${title}\n(tap for the browser)` : "the agent's browser tab"}
      aria-label="what the agent is looking at"
    >
      {frames.src ? (
        <img src={frames.src} alt="" />
      ) : (
        <span className="frame-wait">🌐</span>
      )}
    </button>
  );
}
