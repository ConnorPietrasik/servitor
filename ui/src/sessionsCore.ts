import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "./api";
import type { CapabilitiesResp, SessionRow, UsageResp } from "./types";

// The session list truth for both shells: one ETag'd fetch on open, then the
// app-wide stream with a burst coalesced into one refetch, and a hidden tab
// holding no stream. No polling.
export function useSessionsData() {
  const [sessions, setSessions] = useState<SessionRow[] | null>(null);
  const [usage, setUsage] = useState<UsageResp | null>(null);
  // load failures and action failures are separate channels: a successful
  // refetch clears a stale load error but never a released-with-errors banner
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [actionErr, setActionErr] = useState<string | null>(null);
  const err = actionErr ?? loadErr;
  const setErr = useCallback((msg: string) => {
    setActionErr(msg);
  }, []);
  const clearErr = useCallback(() => {
    setActionErr(null);
  }, []);
  const unsub = useRef<(() => void) | null>(null);
  const pending = useRef<number | null>(null);

  const load = useCallback(async () => {
    try {
      const [d, u] = await Promise.all([
        api.listSessions(),
        api.usage().catch(() => null), // meters are the one thing allowed to fail
      ]);
      setSessions(d.sessions);
      api.pruneGoneSessionStorage(d.sessions.map((s) => s.id));
      if (u) setUsage(u);
      setLoadErr(null);
    } catch (e) {
      setLoadErr(String(e));
    }
  }, []);

  const refetchSoon = useCallback(() => {
    if (pending.current !== null) return;
    pending.current = window.setTimeout(() => {
      pending.current = null;
      void load();
    }, 600);
  }, [load]);

  useEffect(() => {
    void load();
    const attach = () => {
      if (unsub.current) return;
      unsub.current = api.subscribeGlobal(refetchSoon, () => void load());
    };
    if (!document.hidden) attach();
    const onVis = () => {
      if (document.hidden) {
        unsub.current?.();
        unsub.current = null;
        if (pending.current !== null) {
          window.clearTimeout(pending.current);
          pending.current = null;
        }
      } else {
        void load();
        attach();
      }
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      unsub.current?.();
      document.removeEventListener("visibilitychange", onVis);
      if (pending.current !== null) window.clearTimeout(pending.current);
    };
  }, [load, refetchSoon]);

  async function toggleStable(s: SessionRow) {
    try {
      await api.setStable(s.id, !s.stable);
      await load();
      clearErr();
    } catch (e) {
      setErr(String(e));
    }
  }

  return { sessions, usage, err, setErr, clearErr, load, toggleStable };
}

// The create sheet and preset writes. Capabilities are fetched fresh on every
// open (a config sync can move the catalogue); a double-tap must not fire two
// picker fetches.
export function useSessionCreate(
  navigate: (path: string) => void,
  setErr: (msg: string) => void,
  onCreated?: () => void,
  clearErr?: () => void,
) {
  const [creating, setCreating] = useState(false);
  const [askCreate, setAskCreate] = useState(false);
  const [caps, setCaps] = useState<CapabilitiesResp | null>(null);
  const [createErr, setCreateErr] = useState<string | null>(null);

  async function openCreate() {
    if (creating) return;
    setCreateErr(null);
    setAskCreate(true);
    setCreating(true);
    try {
      setCaps(await api.getCapabilities());
      clearErr?.();
    } catch (e) {
      setAskCreate(false);
      setErr(String(e));
    } finally {
      setCreating(false);
    }
  }

  async function create(choice: { preset?: string; capabilities?: string[]; prompt?: string }) {
    setCreating(true);
    try {
      const r = await api.createSession(
        undefined, choice.preset, choice.capabilities, choice.prompt,
      );
      setAskCreate(false);
      setCreateErr(null);
      clearErr?.();
      onCreated?.();
      navigate(`/s/${r.session_id}`);
    } catch (e) {
      setCreateErr(String(e));
    } finally {
      setCreating(false);
    }
  }

  async function saveSet(body: Parameters<typeof api.savePreset>[0]) {
    setCreating(true);
    try {
      await api.savePreset(body);
      setCaps(await api.getCapabilities());
      setCreateErr(null);
      clearErr?.();
    } catch (e) {
      setCreateErr(String(e));
    } finally {
      setCreating(false);
    }
  }

  async function deleteSet(id: string) {
    setCreating(true);
    try {
      await api.deletePreset(id);
      setCaps(await api.getCapabilities());
      setCreateErr(null);
      clearErr?.();
    } catch (e) {
      setCreateErr(String(e));
    } finally {
      setCreating(false);
    }
  }

  function cancelCreate() {
    setAskCreate(false);
    setCreateErr(null);
    clearErr?.();
  }

  return { creating, askCreate, caps, createErr, openCreate, create, saveSet, deleteSet, cancelCreate };
}

// release() is the single cleanup path and kills any live run itself, so a
// running session needs no separate abort before a manual delete. A sweep
// that cannot verify the slot clean leaves the row draining and quarantines
// the slot: the release is retryable, not done.
export function useSessionDelete(
  load: () => Promise<void>,
  setErr: (msg: string) => void,
  clearErr?: () => void,
) {
  const [askDelete, setAskDelete] = useState<SessionRow | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [deleteErr, setDeleteErr] = useState<string | null>(null);

  function askDeleteSession(s: SessionRow) {
    setDeleting(false);
    setDeleteErr(null);
    setAskDelete(s);
  }

  async function doDelete() {
    if (!askDelete) return;
    setDeleting(true);
    setDeleteErr(null);
    clearErr?.();
    try {
      const out = await api.releaseSession(askDelete.id, "user delete");
      if (out.quarantined || !out.released) {
        setDeleteErr(
          out.errors.join("; ") ||
            "sweep could not verify the slot clean; the session is still draining",
        );
      } else {
        setAskDelete(null);
      }
      await load();
      if (out.released && !out.quarantined && out.errors.length)
        setErr(out.errors.join("; "));
      else if (out.released && !out.quarantined) clearErr?.();
    } catch (e) {
      setDeleteErr(String(e));
    } finally {
      setDeleting(false);
    }
  }

  function cancelDelete() {
    setAskDelete(null);
    setDeleteErr(null);
  }

  return { askDelete, deleting, deleteErr, askDeleteSession, doDelete, cancelDelete };
}
