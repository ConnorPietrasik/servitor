// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import DesktopChat from "../src/desktop/views/Chat";
import type { SessionRow, UsageResp } from "../src/types";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const hoisted = vi.hoisted(() => ({
  stableCalls: [] as [string, boolean][],
  releaseCalls: [] as [string, string][],
  rowChanged: 0,
}));

const rowFor = (sid: string): SessionRow => ({
  id: sid,
  display_name: "Alpha",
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

const usage: UsageResp = {
  areas: {},
  by_session: {},
  shared_bytes: 0,
  loose_bytes: 0,
  fs: {},
  at: 0,
  gc_idle_days: 14,
};

beforeEach(() => {
  hoisted.stableCalls = [];
  hoisted.releaseCalls = [];
  hoisted.rowChanged = 0;
});

vi.mock("../src/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api")>();
  return {
    ...actual,
    getSession: vi.fn(async (sid: string) => rowFor(sid)),
    getMessages: vi.fn(async () => ({
      leaf_id: null, cursor: 0, messages: [], model: null,
    })),
    getDialogs: vi.fn(async () => ({ dialogs: [] })),
    catalogFor: vi.fn(async () => null),
    subscribeEvents: vi.fn(() => () => {}),
    subscribeGlobal: vi.fn(() => () => {}),
    setStable: vi.fn(async (sid: string, stable: boolean) => {
      hoisted.stableCalls.push([sid, stable]);
      return { ok: true };
    }),
    releaseSession: vi.fn(async (sid: string, reason: string) => {
      hoisted.releaseCalls.push([sid, reason]);
      return {
        released: true, quarantined: false, errors: [], config_pruned: [],
      };
    }),
    requestAutoName: vi.fn(),
    browserWatch: vi.fn(async () => null),
    browserFrame: vi.fn(async () => null),
  };
});

async function wait(ms = 40) {
  await act(async () => {
    await new Promise((r) => setTimeout(r, ms));
  });
}

function buttonByText(container: HTMLElement, text: string): HTMLButtonElement {
  const b = Array.from(container.querySelectorAll("button"))
    .find((x) => x.textContent === text);
  if (!b) throw new Error(`no button ${text}`);
  return b as HTMLButtonElement;
}

describe("desktop chat interactions", () => {
  it("pins from the header and confirms a close through the sheet", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      await act(async () => {
        root.render(
          <MemoryRouter initialEntries={["/s/a"]}>
            <Routes>
              <Route
                path="/s/:sid"
                element={
                  <DesktopChat
                    usage={usage}
                    onRowChanged={() => { hoisted.rowChanged += 1; }}
                  />
                }
              />
              <Route path="/" element={<div data-testid="home">home</div>} />
            </Routes>
          </MemoryRouter>,
        );
      });
      await wait();
      expect(container.textContent).toContain("Alpha");

      await act(async () => { buttonByText(container, "pin").click(); });
      await wait();
      expect(hoisted.stableCalls).toEqual([["a", true]]);
      expect(hoisted.rowChanged).toBeGreaterThan(0);
      expect(hoisted.releaseCalls).toEqual([]);

      await act(async () => { buttonByText(container, "close").click(); });
      expect(container.textContent).toContain("Close this session?");
      await act(async () => { buttonByText(container, "close session").click(); });
      await wait();
      expect(hoisted.releaseCalls).toEqual([["a", "user close"]]);
      expect(container.querySelector('[data-testid="home"]')).not.toBeNull();
      expect(hoisted.rowChanged).toBeGreaterThan(0);
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });
});
