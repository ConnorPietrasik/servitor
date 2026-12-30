// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { useLearningsData } from "../src/learningsCore";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const hoisted = vi.hoisted(() => ({
  calls: 0,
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
    listLearnings: vi.fn(async () => {
      hoisted.calls += 1;
      return {
        learnings: [],
        installed: {},
        counts: { pending: 0, accepted: 0, rejected: 0 },
      };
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
  hoisted.calls = 0;
  hoisted.subscribers = [];
});

function Harness({
  controls,
}: {
  controls: { current: ReturnType<typeof useLearningsData> | null };
}) {
  const data = useLearningsData();
  controls.current = data;
  return <pre data-testid="learnings-state">{JSON.stringify(data.data)}</pre>;
}

async function wait(ms = 20) {
  await act(async () => {
    await new Promise((r) => setTimeout(r, ms));
  });
}

describe("learningsCore stream kinds", () => {
  it("subscribes to released so session_live refreshes when a session is released", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const controls: { current: ReturnType<typeof useLearningsData> | null } = {
      current: null,
    };
    try {
      await act(async () => root.render(<Harness controls={controls} />));
      await wait();
      expect(hoisted.calls).toBe(1);
      expect(hoisted.subscribers.length).toBeGreaterThan(0);
      const kinds = hoisted.subscribers[0].kinds ?? [];
      expect(kinds).toContain("released");
      expect(kinds).toContain("learnings_changed");
      expect(kinds).toContain("learnings_staged");

      await act(async () => {
        hoisted.subscribers[0].onEvent("released", { detail: "s-dialog" });
      });
      await wait();
      expect(hoisted.calls).toBe(2);

      await act(async () => {
        hoisted.subscribers[0].onEvent("learnings_changed", {
          action: "accept", total: 0, sessions: {},
        });
      });
      await wait();
      expect(hoisted.calls).toBe(3);
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });
});
