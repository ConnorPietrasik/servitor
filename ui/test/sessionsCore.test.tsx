// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { useSessionCreate, useSessionDelete, useSessionsData } from "../src/sessionsCore";
import type { SessionRow, UsageResp } from "../src/types";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const hoisted = vi.hoisted(() => ({
  subscribers: [] as { onChange: () => void; onGap: () => void }[],
  listCalls: 0,
  capCalls: 0,
  releaseOut: { released: true, quarantined: false, errors: [] as string[] },
}));

beforeEach(() => {
  hoisted.subscribers = [];
  hoisted.listCalls = 0;
  hoisted.capCalls = 0;
  hoisted.releaseOut = { released: true, quarantined: false, errors: [] };
});

const emptyUsage: UsageResp = {
  areas: {},
  by_session: {},
  shared_bytes: 0,
  loose_bytes: 0,
  fs: {},
  at: 0,
  gc_idle_days: null,
};

vi.mock("../src/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api")>();
  return {
    ...actual,
    listSessions: vi.fn(async () => {
      hoisted.listCalls += 1;
      return { sessions: [] };
    }),
    usage: vi.fn(async () => emptyUsage),
    subscribeGlobal: vi.fn(
      (onChange: () => void, onGap: () => void) => {
        hoisted.subscribers.push({ onChange, onGap });
        return () => {};
      },
    ),
    getCapabilities: vi.fn(async () => {
      hoisted.capCalls += 1;
      throw new Error("catalogue down");
    }),
    releaseSession: vi.fn(async () => hoisted.releaseOut),
  };
});

function SessionsHarness({
  controls,
}: {
  controls: { current: ReturnType<typeof useSessionsData> | null };
}) {
  const data = useSessionsData();
  controls.current = data;
  return (
    <pre data-testid="sessions-state">
      {JSON.stringify({ sessions: data.sessions, err: data.err })}
    </pre>
  );
}

async function wait(ms = 20) {
  await act(async () => {
    await new Promise((r) => setTimeout(r, ms));
  });
}

describe("sessionsCore visibility and create errors", () => {
  it("drops a queued refetch when the tab hides, so a hidden tab never fires it", async () => {
    const prev = Object.getOwnPropertyDescriptor(document, "hidden");
    let hidden = false;
    Object.defineProperty(document, "hidden", {
      configurable: true,
      get: () => hidden,
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useSessionsData> | null } = { current: null };
    try {
      await act(async () => {
        root.render(<SessionsHarness controls={controls} />);
      });
      await wait();
      expect(hoisted.listCalls).toBe(1);
      expect(hoisted.subscribers.length).toBeGreaterThan(0);

      // a global event queues the 600 ms refetch; hiding the tab must cancel it
      hoisted.subscribers[0].onChange();
      hidden = true;
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await wait(650);
      expect(hoisted.listCalls).toBe(1);

      // coming back loads immediately and re-attaches the stream
      hidden = false;
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await wait();
      expect(hoisted.listCalls).toBe(2);
    } finally {
      await act(async () => root.unmount());
      container.remove();
      if (prev) Object.defineProperty(document, "hidden", prev);
      else delete (document as { hidden?: boolean }).hidden;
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
    const controls: { current: ReturnType<typeof useSessionsData> | null } = { current: null };
    try {
      await act(async () => {
        root.render(<SessionsHarness controls={controls} />);
      });
      await wait();
      expect(hoisted.listCalls).toBe(1);
      expect(hoisted.subscribers.length).toBe(0);

      hidden = false;
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await wait();
      expect(hoisted.subscribers.length).toBeGreaterThan(0);
      expect(hoisted.listCalls).toBe(2);
    } finally {
      await act(async () => root.unmount());
      container.remove();
      if (prev) Object.defineProperty(document, "hidden", prev);
      else delete (document as { hidden?: boolean }).hidden;
    }
  });

  it("keeps a released-with-errors banner through the global refetch", async () => {
    hoisted.releaseOut = {
      released: true, quarantined: false, errors: ["leftover cleanup"],
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: {
      current: {
        data: ReturnType<typeof useSessionsData>;
        del: ReturnType<typeof useSessionDelete>;
      } | null;
    } = { current: null };
    try {
      await act(async () => root.render(<DeleteHarness controls={controls} />));
      await wait();
      expect(hoisted.listCalls).toBe(1);
      expect(controls.current!.data.err).toBeNull();
      await act(async () => {
        controls.current!.del.askDeleteSession({ id: "s-x", stable: false } as SessionRow);
      });
      await act(async () => {
        await controls.current!.del.doDelete();
      });
      expect(hoisted.listCalls).toBe(2);
      expect(controls.current!.data.err).toBe("leftover cleanup");
      await act(async () => {
        hoisted.subscribers[0].onChange();
      });
      await wait(650);
      expect(hoisted.listCalls).toBe(3);
      expect(controls.current!.data.err).toBe("leftover cleanup");
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });

  it("surfaces a capability fetch failure through setErr instead of failing silently", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useSessionCreate> | null } = { current: null };
    const setErr = vi.fn();
    try {
      await act(async () => {
        root.render(
          <CreateHarness
            controls={controls}
            nav={() => {}}
            setErr={setErr}
            onCreated={() => {}}
          />,
        );
      });
      await act(async () => {
        await controls.current!.openCreate();
      });
      expect(hoisted.capCalls).toBe(1);
      expect(setErr).toHaveBeenCalledWith("Error: catalogue down");
      expect(controls.current!.askCreate).toBe(false);
      expect(controls.current!.creating).toBe(false);
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });
});

function CreateHarness({
  controls,
  nav,
  setErr,
  onCreated,
}: {
  controls: { current: ReturnType<typeof useSessionCreate> | null };
  nav: (path: string) => void;
  setErr: (msg: string) => void;
  onCreated: () => void;
}) {
  const create = useSessionCreate(nav, setErr, onCreated);
  controls.current = create;
  return <div />;
}

function DeleteHarness({
  controls,
}: {
  controls: {
    current: {
      data: ReturnType<typeof useSessionsData>;
      del: ReturnType<typeof useSessionDelete>;
    } | null;
  };
}) {
  const data = useSessionsData();
  const del = useSessionDelete(data.load, data.setErr, data.clearErr);
  controls.current = { data, del };
  return <div />;
}
