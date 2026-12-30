// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { useKeptData } from "../src/keptCore";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const hoisted = vi.hoisted(() => ({
  failKept: false,
  failLib: false,
  failDeleteLib: false,
  keptCalls: 0,
  libCalls: 0,
  subscribers: [] as {
    onEvent: (name: string, data: unknown) => void;
    onGap: () => void;
    kinds?: string[];
  }[],
}));

vi.mock("../src/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api")>();
  return {
    ...actual,
    listKept: vi.fn(async () => {
      hoisted.keptCalls += 1;
      if (hoisted.failKept) throw new Error("keep down");
      return {
        keep: [{ path: "s/k.md", size: 1, mtime: 1, sha256: null, mime: null }],
      };
    }),
    listLib: vi.fn(async () => {
      hoisted.libCalls += 1;
      if (hoisted.failLib) throw new Error("lib down");
      return {
        lib: [{ path: "l.md", size: 2, mtime: 1, sha256: null, mime: null }],
      };
    }),
    deleteKept: vi.fn(async () => 5),
    deleteLibFile: vi.fn(async () => {
      if (hoisted.failDeleteLib) throw new Error("lib delete down");
      return 6;
    }),
    subscribeGlobal: vi.fn(
      (
        onEvent: (name: string, data: unknown) => void,
        onGap: () => void,
        kinds?: string[],
      ) => {
        hoisted.subscribers.push({ onEvent, onGap, kinds });
        return () => {};
      },
    ),
  };
});

beforeEach(() => {
  hoisted.failKept = false;
  hoisted.failLib = false;
  hoisted.failDeleteLib = false;
  hoisted.keptCalls = 0;
  hoisted.libCalls = 0;
  hoisted.subscribers = [];
});

function Harness({
  controls,
}: {
  controls: { current: ReturnType<typeof useKeptData> | null };
}) {
  const data = useKeptData();
  controls.current = data;
  return (
    <pre data-testid="kept-state">
      {JSON.stringify({ rows: data.rows, lib: data.lib, err: data.err })}
    </pre>
  );
}

async function wait(ms = 20) {
  await act(async () => {
    await new Promise((r) => setTimeout(r, ms));
  });
}

describe("keptCore error and stream handling", () => {
  it("does not clear one area's error when the other area's load succeeds", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useKeptData> | null } = {
      current: null,
    };
    try {
      hoisted.failKept = true;
      await act(async () => root.render(<Harness controls={controls} />));
      await wait();
      expect(hoisted.keptCalls).toBe(1);
      expect(hoisted.libCalls).toBe(1);
      expect(controls.current!.err).toBe("Error: keep down");
      expect(controls.current!.lib).toHaveLength(1);
      expect(controls.current!.rows).toBeNull();

      hoisted.failKept = false;
      await act(async () => {
        await controls.current!.load();
      });
      expect(controls.current!.err).toBeNull();
      expect(controls.current!.rows).toHaveLength(1);
      expect(controls.current!.lib).toHaveLength(1);
      expect(hoisted.keptCalls).toBe(2);
      expect(hoisted.libCalls).toBe(2);
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });

  it("revalidates the library on learnings_changed without touching the shelf", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useKeptData> | null } = {
      current: null,
    };
    try {
      await act(async () => root.render(<Harness controls={controls} />));
      await wait();
      expect(hoisted.subscribers.length).toBeGreaterThan(0);
      expect(hoisted.subscribers[0].kinds).toContain("learnings_changed");
      expect(hoisted.keptCalls).toBe(1);
      expect(hoisted.libCalls).toBe(1);

      await act(async () => {
        hoisted.subscribers[0].onEvent("learnings_changed", {});
      });
      await wait();
      expect(hoisted.libCalls).toBe(2);
      expect(hoisted.keptCalls).toBe(1);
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
    const controls: { current: ReturnType<typeof useKeptData> | null } = {
      current: null,
    };
    try {
      await act(async () => root.render(<Harness controls={controls} />));
      await wait();
      expect(hoisted.subscribers.length).toBe(0);
      expect(hoisted.keptCalls).toBe(1);
      expect(hoisted.libCalls).toBe(1);

      hidden = false;
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await wait();
      expect(hoisted.subscribers.length).toBeGreaterThan(0);
      expect(hoisted.keptCalls).toBe(2);
      expect(hoisted.libCalls).toBe(2);
    } finally {
      await act(async () => root.unmount());
      container.remove();
      if (prev) Object.defineProperty(document, "hidden", prev);
      else delete (document as { hidden?: boolean }).hidden;
    }
  });

  it("a file_kept event clears a stale shelf error without refetching the library", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useKeptData> | null } = {
      current: null,
    };
    try {
      hoisted.failKept = true;
      await act(async () => root.render(<Harness controls={controls} />));
      await wait();
      expect(controls.current!.err).toBe("Error: keep down");
      expect(controls.current!.rows).toBeNull();
      expect(controls.current!.lib).toHaveLength(1);
      expect(hoisted.keptCalls).toBe(1);
      expect(hoisted.libCalls).toBe(1);

      hoisted.failKept = false;
      await act(async () => {
        hoisted.subscribers[0].onEvent("file_kept", {
          session_id: "a", detail: JSON.stringify({
            source: "uploads/x.txt", path: "a/x.txt",
          }), ts: 1,
        });
      });
      await wait();
      expect(controls.current!.err).toBeNull();
      expect(controls.current!.rows).toHaveLength(1);
      expect(controls.current!.lib).toHaveLength(1);
      expect(hoisted.keptCalls).toBe(2);
      expect(hoisted.libCalls).toBe(1);
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });

  it("a lib_saved event clears a stale library error without refetching the shelf", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useKeptData> | null } = {
      current: null,
    };
    try {
      hoisted.failLib = true;
      await act(async () => root.render(<Harness controls={controls} />));
      await wait();
      expect(controls.current!.err).toBe("Error: lib down");
      expect(controls.current!.lib).toBeNull();
      expect(controls.current!.rows).toHaveLength(1);
      expect(hoisted.keptCalls).toBe(1);
      expect(hoisted.libCalls).toBe(1);

      hoisted.failLib = false;
      await act(async () => {
        hoisted.subscribers[0].onEvent("lib_saved", {
          session_id: "a", detail: JSON.stringify({
            source: "uploads/x.txt", path: "x.txt",
          }), ts: 1,
        });
      });
      await wait();
      expect(controls.current!.err).toBeNull();
      expect(controls.current!.lib).toHaveLength(1);
      expect(controls.current!.rows).toHaveLength(1);
      expect(hoisted.keptCalls).toBe(1);
      expect(hoisted.libCalls).toBe(2);
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });

  it("a successful delete clears the failed area's stale error", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useKeptData> | null } = {
      current: null,
    };
    try {
      hoisted.failKept = true;
      await act(async () => root.render(<Harness controls={controls} />));
      await wait();
      expect(controls.current!.err).toBe("Error: keep down");
      await act(async () => {
        controls.current!.openDelete("keep", { path: "s/k.md", size: 1 });
      });
      await wait();
      expect(controls.current!.ask).toEqual({
        kind: "keep", row: { path: "s/k.md", size: 1 },
      });
      await act(async () => {
        controls.current!.confirmDelete();
      });
      await wait();
      expect(controls.current!.err).toBeNull();
      expect(controls.current!.note).toBe("deleted s/k.md (5 B freed)");
      expect(controls.current!.ask).toBeNull();
      expect(controls.current!.busy).toBe(false);
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });

  it("the delete sheet shows the failing area's error, not a stale error from the other area", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useKeptData> | null } = {
      current: null,
    };
    try {
      hoisted.failKept = true;
      await act(async () => root.render(<Harness controls={controls} />));
      await wait();
      expect(controls.current!.err).toBe("Error: keep down");
      expect(controls.current!.lib).toHaveLength(1);

      hoisted.failDeleteLib = true;
      await act(async () => {
        controls.current!.openDelete("lib", { path: "l.md", size: 2 });
      });
      await wait();
      expect(controls.current!.askErr).toBeNull();
      await act(async () => {
        controls.current!.confirmDelete();
      });
      await wait();
      expect(controls.current!.ask).toEqual({
        kind: "lib", row: { path: "l.md", size: 2 },
      });
      expect(controls.current!.askErr).toBe("Error: lib delete down");
      expect(controls.current!.err).toBe(
        "Error: keep down; Error: lib delete down",
      );
      expect(controls.current!.busy).toBe(false);
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });
});
