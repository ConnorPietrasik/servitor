// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { useChatSession } from "../src/chatCore";
import type { SessionRow } from "../src/types";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const hoisted = vi.hoisted(() => ({
  eventSubs: 0,
  globalSubs: 0,
  globalHandlers: [] as {
    onEvent: (name: string, data: unknown) => void;
    onGap: () => void;
    kinds?: string[];
  }[],
  releaseOut: { released: true, quarantined: false, errors: [] as string[],
    config_pruned: [] as string[] },
}));

beforeEach(() => {
  hoisted.eventSubs = 0;
  hoisted.globalSubs = 0;
  hoisted.globalHandlers = [];
  hoisted.releaseOut = { released: true, quarantined: false, errors: [],
    config_pruned: [] };
});

const rowFor = (sid: string): SessionRow => ({
  id: sid,
  display_name: `Session ${sid}`,
  named: true,
  slot: "slot01",
  state: "live",
  busy: false,
  stable: false,
  capabilities: {
    capabilities: [],
    tools: null,
    prompt: null,
    browser: false,
    lib: false,
    preset: null,
    catalogue_sha: "",
  },
  read_only: false,
  browser: false,
  browser_handoff: null,
  interrupted: false,
  session_file: null,
  config_version: null,
  model: null,
  update_waiting: false,
  new_extensions: [],
  learnings_pending: 0,
  last_activity: null,
  live_process: false,
  dialogs_pending: 0,
});

vi.mock("../src/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api")>();
  return {
    ...actual,
    getSession: vi.fn(async (sid: string) => rowFor(sid)),
    getDialogs: vi.fn(async () => ({ dialogs: [] })),
    getMessages: vi.fn(async () => ({
      leaf_id: null,
      cursor: 0,
      messages: [],
      model: null,
    })),
    catalogFor: vi.fn(async () => null),
    subscribeEvents: vi.fn(() => {
      hoisted.eventSubs += 1;
      return () => {};
    }),
    subscribeGlobal: vi.fn((
      onEvent: (name: string, data: unknown) => void,
      onGap: () => void,
      kinds?: string[],
    ) => {
      hoisted.globalSubs += 1;
      hoisted.globalHandlers.push({ onEvent, onGap, kinds });
      return () => {};
    }),
    releaseSession: vi.fn(async () => hoisted.releaseOut),
    renameSession: vi.fn(async (_sid: string, name: string) =>
      ({ display_name: name, named: true })),
    requestAutoName: vi.fn(),
    browserWatch: vi.fn(async () => null),
    browserFrame: vi.fn(async () => null),
  };
});

function Harness({
  sid,
  controls,
}: {
  sid: string;
  controls: { current: ReturnType<typeof useChatSession> | null };
}) {
  const chat = useChatSession(sid);
  controls.current = chat;
  const state = {
    subview: chat.subview,
    showCaps: chat.showCaps,
    dropping: chat.dropping,
    banner: chat.banner,
    text: chat.text,
    running: chat.running,
    sending: chat.sending,
    jobs: chat.jobs.length,
    pending: chat.pending.length,
    dialogs: chat.dialogs.length,
    msgs: chat.msgs.length,
    rowId: chat.row?.id ?? null,
  };
  return <pre data-testid="chat-state">{JSON.stringify(state)}</pre>;
}

function readState(container: HTMLElement) {
  return JSON.parse(container.querySelector('[data-testid="chat-state"]')!.textContent!);
}

async function settle(ms = 20) {
  await act(async () => {
    await new Promise((r) => setTimeout(r, ms));
  });
}

describe("chatCore session switching", () => {
  it("clears every session-scoped field when the route changes sid", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useChatSession> | null } = { current: null };
    try {
      await act(async () => {
        root.render(
          <MemoryRouter>
            <Harness sid="a" controls={controls} />
          </MemoryRouter>,
        );
      });
      await settle();
      expect(readState(container)).toEqual({
        subview: "chat", showCaps: false, dropping: false, banner: null,
        text: "", running: false, sending: false, jobs: 0, pending: 0,
        dialogs: 0, msgs: 0, rowId: "a",
      });

      await act(async () => {
        controls.current!.setSubview("files");
        controls.current!.setShowCaps(true);
        controls.current!.setDropping(true);
        controls.current!.setText("old draft");
        controls.current!.setBanner("old banner");
      });
      expect(readState(container)).toMatchObject({
        subview: "files", showCaps: true, dropping: true,
        text: "old draft", banner: "old banner",
      });

      await act(async () => {
        root.render(
          <MemoryRouter>
            <Harness sid="b" controls={controls} />
          </MemoryRouter>,
        );
      });
      await settle();
      const after = readState(container);
      expect(after).toMatchObject({
        subview: "chat", showCaps: false, dropping: false, banner: null,
        text: "", running: false, sending: false, jobs: 0, pending: 0,
        dialogs: 0, msgs: 0,
      });
      expect(after.rowId).toBe("b");
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });

  it("a tab that mounts hidden holds no stream until shown", async () => {
    const prev = Object.getOwnPropertyDescriptor(document, "hidden");
    let hidden = true;
    Object.defineProperty(document, "hidden", {
      configurable: true,
      get: () => hidden,
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useChatSession> | null } = {
      current: null,
    };
    try {
      await act(async () => {
        root.render(
          <MemoryRouter>
            <Harness sid="a" controls={controls} />
          </MemoryRouter>,
        );
      });
      await settle();
      expect(hoisted.eventSubs).toBe(0);
      expect(hoisted.globalSubs).toBe(0);
      expect(readState(container).rowId).toBeNull();

      hidden = false;
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await settle();
      expect(hoisted.eventSubs).toBeGreaterThan(0);
      expect(hoisted.globalSubs).toBeGreaterThan(0);
      expect(readState(container).rowId).toBe("a");
    } finally {
      await act(async () => root.unmount());
      container.remove();
      if (prev) Object.defineProperty(document, "hidden", prev);
      else delete (document as { hidden?: boolean }).hidden;
    }
  });

  it("updates the header findings badge from learnings_changed without a fetch", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useChatSession> | null } = {
      current: null,
    };
    try {
      await act(async () => {
        root.render(
          <MemoryRouter>
            <Harness sid="a" controls={controls} />
          </MemoryRouter>,
        );
      });
      await settle();
      expect(hoisted.globalSubs).toBeGreaterThan(0);
      const handler = hoisted.globalHandlers.find(
        (h) => h.kinds?.includes("learnings_changed"),
      );
      expect(handler).toBeTruthy();
      // the app's global hub publishes an envelope whose detail is a JSON
      // string, not a raw payload
      const envelope = (sessions: Record<string, number>) => ({
        session_id: null,
        detail: JSON.stringify({ action: "accept", total: 0, sessions }),
        ts: 123,
      });
      await act(async () => {
        handler!.onEvent("learnings_changed", envelope({ a: 2 }));
      });
      expect(controls.current!.row?.learnings_pending).toBe(2);
      await act(async () => {
        handler!.onEvent("learnings_changed", envelope({}));
      });
      expect(controls.current!.row?.learnings_pending).toBe(0);
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });

  it("an empty rename says so and leaves the editor open", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useChatSession> | null } = {
      current: null,
    };
    try {
      await act(async () => {
        root.render(
          <MemoryRouter>
            <Harness sid="a" controls={controls} />
          </MemoryRouter>,
        );
      });
      await settle();
      await act(async () => {
        controls.current!.setRenaming(true);
        controls.current!.setNameDraft("");
      });
      await act(async () => {
        await controls.current!.commitName();
      });
      expect(controls.current!.renaming).toBe(true);
      expect(controls.current!.nameDraft).toBe("");
      expect(controls.current!.banner).toBe("The name cannot be empty");
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });

  it("a successful or unchanged rename clears the stale name-error banner", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useChatSession> | null } = {
      current: null,
    };
    try {
      await act(async () => {
        root.render(
          <MemoryRouter>
            <Harness sid="a" controls={controls} />
          </MemoryRouter>,
        );
      });
      await settle();
      await act(async () => {
        controls.current!.setRenaming(true);
        controls.current!.setNameDraft("");
      });
      await act(async () => {
        await controls.current!.commitName();
      });
      expect(controls.current!.banner).toBe("The name cannot be empty");
      await act(async () => {
        controls.current!.setNameDraft("Session a");
      });
      await act(async () => {
        await controls.current!.commitName();
      });
      expect(controls.current!.renaming).toBe(false);
      expect(controls.current!.banner).toBeNull();

      await act(async () => {
        controls.current!.setRenaming(true);
        controls.current!.setNameDraft("");
      });
      await act(async () => {
        await controls.current!.commitName();
      });
      expect(controls.current!.banner).toBe("The name cannot be empty");
      await act(async () => {
        controls.current!.setNameDraft("Renamed session");
      });
      await act(async () => {
        await controls.current!.commitName();
      });
      expect(controls.current!.renaming).toBe(false);
      expect(controls.current!.banner).toBeNull();
      expect(controls.current!.row?.display_name).toBe("Renamed session");
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });

  it("keeps a released-with-errors banner instead of navigating away", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useChatSession> | null } = {
      current: null,
    };
    try {
      await act(async () => {
        root.render(
          <MemoryRouter>
            <Harness sid="a" controls={controls} />
          </MemoryRouter>,
        );
      });
      await settle();
      hoisted.releaseOut = {
        released: true, quarantined: false, errors: ["leftover cleanup"],
        config_pruned: [],
      };
      const onError = vi.fn();
      let result: unknown;
      await act(async () => {
        result = await controls.current!.closeSession(onError);
      });
      expect(result).toMatchObject({ released: true, errors: ["leftover cleanup"] });
      expect(controls.current!.banner).toBe("leftover cleanup");
      expect(onError).toHaveBeenCalledWith("leftover cleanup");
      expect(controls.current!.closing).toBe(false);

      hoisted.releaseOut = {
        released: true, quarantined: true, errors: ["sweep failed"],
        config_pruned: [],
      };
      await act(async () => {
        result = await controls.current!.closeSession(onError);
      });
      expect(result).toBeNull();
      expect(controls.current!.banner).toBe("sweep failed");
      expect(onError).toHaveBeenCalledWith("sweep failed");
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });
});
