// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import DesktopSessions from "../src/desktop/views/Sessions";
import DesktopSidebar from "../src/desktop/Sidebar";
import DesktopKept from "../src/desktop/views/Kept";
import DesktopLearnings from "../src/desktop/views/Learnings";
import DesktopChat from "../src/desktop/views/Chat";
import type { SessionRow, UsageResp } from "../src/types";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const row = (over: Partial<SessionRow> = {}): SessionRow => ({
  id: "abcdef0123456789",
  display_name: null,
  named: false,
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
  live_process: true,
  dialogs_pending: 0,
  ...over,
});

const usage: UsageResp = {
  areas: {},
  by_session: { abcdef0123456789: { files: 1, sessions: 100 } },
  shared_bytes: 0,
  loose_bytes: 0,
  fs: {},
  at: 0,
  gc_idle_days: 14,
};

function sessionsMarkup(
  sessions: SessionRow[] | null,
  usageResp: UsageResp | null,
  opts: { deleting?: boolean; deletingId?: string | null } = {},
) {
  return renderToStaticMarkup(
    <MemoryRouter>
      <DesktopSessions
        sessions={sessions}
        usage={usageResp}
        creating={false}
        deleting={opts.deleting ?? false}
        deletingId={opts.deletingId ?? null}
        onOpenCreate={() => {}}
        onToggleStable={() => {}}
        onDelete={() => {}}
      />
    </MemoryRouter>,
  );
}

function sidebarMarkup(props: {
  sessions: SessionRow[] | null;
  err: string | null;
  usageResp?: UsageResp | null;
}) {
  return renderToStaticMarkup(
    <MemoryRouter>
      <DesktopSidebar
        sessions={props.sessions}
        usage={props.usageResp ?? null}
        err={props.err}
        creating={false}
        onNewSession={() => {}}
      />
    </MemoryRouter>,
  );
}

describe("desktop sessions view", () => {
  it("says it is loading instead of counting zero sessions before the fetch lands", () => {
    const loading = sessionsMarkup(null, null);
    expect(loading).toContain("loading sessions…");
    expect(loading).not.toContain("0 sessions");
  });

  it("counts loaded rows and the active ones", () => {
    const loaded = sessionsMarkup([row()], usage);
    expect(loaded).toContain("1 session · 1 active");
    const empty = sessionsMarkup([], usage);
    expect(empty).toContain("0 sessions");
    expect(empty).toContain("No sessions yet");
  });

  it("does not repeat slot/cfg prefixes or the browser chip word", () => {
    const html = sessionsMarkup([
      row({
        config_version: "v2",
        capabilities: {
          capabilities: [],
          tools: null,
          prompt: null,
          browser: true,
          lib: true,
          preset: "browser",
          catalogue_sha: "",
        },
        browser: true,
      }),
    ], usage);
    expect(html).toContain("slot01");
    expect(html).not.toContain("slot slot01");
    expect(html).toContain("v2");
    expect(html).not.toContain("cfg v2");
    expect(html).toContain("◆ browser");
    expect(html).toContain("🌐");
    expect(html).not.toContain(">browser</span>");
  });

  it("disables the delete button while that row's release is in flight", () => {
    const idle = sessionsMarkup([row()], usage, { deleting: true, deletingId: null });
    expect(idle).not.toContain("disabled");
    const busy = sessionsMarkup([row()], usage, {
      deleting: true,
      deletingId: "abcdef0123456789",
    });
    expect(busy).toMatch(/<button[^>]*disabled=""/);
    const other = sessionsMarkup([row()], usage, {
      deleting: true,
      deletingId: "other-id",
    });
    expect(other).not.toContain("disabled");
  });
});

describe("desktop sidebar", () => {
  it("renders the session error where every route can see it", () => {
    const html = sidebarMarkup({ sessions: null, err: "capability catalogue unavailable" });
    expect(html).toContain("capability catalogue unavailable");
    expect(html).toContain("loading…");
  });

  it("counts pending findings and shows the meters", () => {
    const html = sidebarMarkup({
      sessions: [row({ learnings_pending: 3 }), row({ id: "fedcba9876543210", learnings_pending: 1 })],
      err: null,
      usageResp: usage,
    });
    expect(html).toContain("4");
    expect(html).toContain("100 B");
    expect(html).toContain("14d");
  });
});

describe("desktop route views", () => {
  it("renders kept, findings and chat route views", () => {
    const kept = renderToStaticMarkup(
      <MemoryRouter><DesktopKept /></MemoryRouter>,
    );
    expect(kept).toContain("Kept");
    expect(kept).toContain("loading");
    const findings = renderToStaticMarkup(
      <MemoryRouter><DesktopLearnings /></MemoryRouter>,
    );
    expect(findings).toContain("Findings");
    expect(findings).toContain("loading");
    const chat = renderToStaticMarkup(
      <MemoryRouter initialEntries={["/s/abcdef0123456789"]}>
        <Routes>
          <Route path="/s/:sid" element={<DesktopChat usage={usage} />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(chat.length).toBeGreaterThan(0);
  });
});

describe("desktop sessions interactions", () => {
  it("filters rows, routes pin/delete to their callbacks, and opens a row", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const rows = [
      row({ display_name: "Alpha" }),
      row({ id: "fedcba9876543210", display_name: "Beta", slot: "slot02" }),
    ];
    const toggled: SessionRow[] = [];
    const deleted: SessionRow[] = [];
    try {
      await act(async () => {
        root.render(
          <MemoryRouter initialEntries={["/"]}>
            <Routes>
              <Route
                path="/"
                element={
                  <DesktopSessions
                    sessions={rows}
                    usage={usage}
                    creating={false}
                    deleting={false}
                    deletingId={null}
                    onOpenCreate={() => {}}
                    onToggleStable={(s) => toggled.push(s)}
                    onDelete={(s) => deleted.push(s)}
                  />
                }
              />
              <Route path="/s/:sid" element={<div data-testid="opened">opened</div>} />
            </Routes>
          </MemoryRouter>,
        );
      });
      expect(container.textContent).toContain("2 sessions");

      const input = container.querySelector("input.d-search") as HTMLInputElement;
      await act(async () => {
        // React's value tracker ignores a plain assignment; go through the
        // native setter so the input event is a real change
        const setter = Object.getOwnPropertyDescriptor(
          HTMLInputElement.prototype,
          "value",
        )!.set!;
        setter.call(input, "Beta");
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
      expect(container.textContent).toContain("1 shown");
      expect(container.textContent).not.toContain("Alpha");

      const pin = Array.from(container.querySelectorAll("button"))
        .find((b) => b.textContent === "pin")!;
      await act(async () => { pin.click(); });
      expect(toggled.map((s) => s.display_name)).toEqual(["Beta"]);
      const del = Array.from(container.querySelectorAll("button"))
        .find((b) => b.textContent === "delete")!;
      await act(async () => { del.click(); });
      expect(deleted.map((s) => s.id)).toEqual(["fedcba9876543210"]);
      expect(container.querySelector('[data-testid="opened"]')).toBeNull();

      await act(async () => {
        (container.querySelector(".d-session-row") as HTMLElement).click();
      });
      expect(container.querySelector('[data-testid="opened"]')).not.toBeNull();
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });
});
