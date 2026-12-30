import { useCallback, useEffect, useState } from "react";
import * as api from "./api";
import type { KeepRow, LibRow } from "./types";
import { fmtBytes } from "./format";

export interface KeptAsk {
  kind: "keep" | "lib";
  row: { path: string; size: number };
}

// The shelf and the library: durable areas with no session attached and no
// expiry. One ETag'd fetch per area on open, then the app-wide stream viewed
// down to the kinds these screens use — no polling, and a hidden tab closes
// its stream.
export function useKeptData() {
  const [rows, setRows] = useState<KeepRow[] | null>(null);
  const [lib, setLib] = useState<LibRow[] | null>(null);
  const [keptErr, setKeptErr] = useState<string | null>(null);
  const [libErr, setLibErr] = useState<string | null>(null);
  // both areas can fail at once; the banner names both, while the delete
  // sheet gets only the error of the area it is deleting
  const err = keptErr && libErr ? `${keptErr}; ${libErr}` : keptErr ?? libErr;
  const [note, setNote] = useState<string | null>(null);
  const [ask, setAsk] = useState<KeptAsk | null>(null);
  const [busy, setBusy] = useState(false);
  const askErr = ask ? (ask.kind === "keep" ? keptErr : libErr) : null;

  // the two durable areas revalidate independently: a keep only moves the
  // shelf, a save only moves the library — each event pays for its own
  // ETag'd fetch, never the other area's
  const loadKept = useCallback(async () => {
    try {
      setRows((await api.listKept()).keep);
      setKeptErr(null);
      return true;
    } catch (e) {
      setKeptErr(String(e));
      return false;
    }
  }, []);
  const loadLib = useCallback(async () => {
    try {
      setLib((await api.listLib()).lib);
      setLibErr(null);
      return true;
    } catch (e) {
      setLibErr(String(e));
      return false;
    }
  }, []);
  const load = useCallback(async () => {
    // one area's failure is not cleared by the other area's success
    await Promise.all([loadKept(), loadLib()]);
  }, [loadKept, loadLib]);

  useEffect(() => {
    void load();
  }, [load]);

  // The app-wide stream, viewed to the four durable-area kinds: a delete from
  // another device drops its row here (the event carries the path); a keep
  // revalidates the SHELF, a save revalidates the LIBRARY; a ring gap
  // revalidates both. Hidden closes the stream; show re-attaches and fetches.
  useEffect(() => {
    let unsub: (() => void) | null = null;
    const attach = () => {
      if (unsub) return;
      unsub = api.subscribeGlobal(
        (name, data) => {
          if (name === "keep_deleted" || name === "lib_deleted") {
            const p = (data as { detail?: string } | null)?.detail;
            if (!p) return;
            if (name === "keep_deleted")
              setRows((cur) => (cur ?? []).filter((r) => r.path !== p));
            else setLib((cur) => (cur ?? []).filter((r) => r.path !== p));
          } else if (name === "file_kept") {
            void loadKept();
          } else if (name === "lib_saved" || name === "learnings_changed") {
            void loadLib();
          }
        },
        () => void load(),
        ["keep_deleted", "file_kept", "lib_saved", "lib_deleted", "learnings_changed"],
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
    // a tab that mounts HIDDEN holds no stream: the first show re-fetches
    // and then attaches — the UI pays for change, never for waiting
    if (!document.hidden) attach();
    return () => {
      unsub?.();
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [load]);

  async function doDelete() {
    if (!ask) return;
    try {
      const freed =
        ask.kind === "keep"
          ? await api.deleteKept(ask.row.path)
          : await api.deleteLibFile(ask.row.path);
      if (ask.kind === "keep") {
        setRows((cur) => (cur ?? []).filter((r) => r.path !== ask.row.path));
        setKeptErr(null);
      } else {
        setLib((cur) => (cur ?? []).filter((r) => r.path !== ask.row.path));
        setLibErr(null);
      }
      setNote(`deleted ${ask.row.path} (${fmtBytes(freed)} freed)`);
      setAsk(null);
    } catch (e) {
      if (ask.kind === "keep") setKeptErr(String(e));
      else setLibErr(String(e));
    } finally {
      setBusy(false);
    }
  }

  function openDelete(kind: "keep" | "lib", row: { path: string; size: number }) {
    setBusy(false);
    setAsk({ kind, row });
  }

  function confirmDelete() {
    setBusy(true);
    void doDelete();
  }

  function cancelDelete() {
    setAsk(null);
  }

  function clearNote() {
    setNote(null);
  }

  return {
    rows, lib, err, askErr, note, ask, busy, load,
    openDelete, confirmDelete, cancelDelete, clearNote,
  };
}
