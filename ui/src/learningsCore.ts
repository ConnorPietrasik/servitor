import { useCallback, useEffect, useState } from "react";
import * as api from "./api";
import type { LearningRow, LearningsResp } from "./types";

// The review queue: the agents' field notes, waiting for a human. One ETag'd
// body on open, then the app-wide stream viewed down to the kinds this screen
// uses — no polling, and a hidden tab closes its stream.
export function groupHosts(list: LearningRow[]): [string, LearningRow[]][] {
  const by = new Map<string, LearningRow[]>();
  for (const r of list) {
    const arr = by.get(r.host) ?? [];
    arr.push(r);
    by.set(r.host, arr);
  }
  return [...by.entries()].sort((a, b) => a[0].localeCompare(b[0]));
}

export function useLearningsData() {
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
        ["learnings_staged", "learnings_changed", "lib_deleted", "released"],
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

  function acceptAll(ids: string[], host: string) {
    void act(() => api.acceptLearnings(ids), `installed ${ids.length} note(s) for ${host}`);
  }

  function acceptOne(id: string, host: string) {
    void act(() => api.acceptLearnings([id]), `installed ${id} for ${host}`);
  }

  function rejectOne(id: string) {
    void act(() => api.rejectLearnings([id]), `refused ${id} (undo is in the answered list)`);
  }

  function pruneInstalled(host: string, id: string) {
    void act(() => api.pruneInstalled(host, id), `pruned ${id} from ${host}`);
  }

  function restoreOne(id: string) {
    void act(() => api.restoreLearnings([id]), `${id} is waiting again`);
  }

  function openMove(r: LearningRow) {
    setMoveFor(r);
    setMoveHost(r.host);
  }

  function acceptMove() {
    if (!moveFor) return;
    void act(async () => {
      await api.acceptLearnings([moveFor.id], moveHost.trim());
      setMoveFor(null);
    }, `installed ${moveFor.id} for ${moveHost.trim()}`);
  }

  function cancelMove() {
    setMoveFor(null);
  }

  function clearNote() {
    setNote(null);
  }

  return {
    data, err, note, showDecided, setShowDecided, busy,
    moveFor, moveHost, setMoveHost, load,
    acceptAll, acceptOne, rejectOne, pruneInstalled, restoreOne,
    openMove, acceptMove, cancelMove, clearNote,
  };
}
