import { describe, expect, it } from "vitest";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { SHOT_NAMES, parseArgs } from "../demo/screenshot.mjs";

const HERE = fileURLToPath(new URL("../demo/", import.meta.url));

describe("screenshot harness arguments", () => {
  it("defaults output to ui/demo/screenshots", () => {
    const old = process.argv;
    try {
      process.argv = [old[0], "screenshot.mjs"];
      const { out, only } = parseArgs();
      expect(out).toBe(join(HERE, "screenshots"));
      expect(only).toBeNull();
    } finally {
      process.argv = old;
    }
  });

  it("resolves an explicit --out and accepts --only", () => {
    const old = process.argv;
    try {
      process.argv = [
        old[0],
        "screenshot.mjs",
        "--out",
        "/tmp/desktop-shots",
        "--only",
        "desktop-chat",
      ];
      const { out, only } = parseArgs();
      expect(out).toBe(resolve("/tmp/desktop-shots"));
      expect(only).toBe("desktop-chat");
    } finally {
      process.argv = old;
    }
  });

  it("refuses unknown flags and missing values", () => {
    const old = process.argv;
    try {
      process.argv = [old[0], "screenshot.mjs", "--bogus"];
      expect(() => parseArgs()).toThrow(/unknown argument/);
      process.argv = [old[0], "screenshot.mjs", "--out"];
      expect(() => parseArgs()).toThrow(/--out needs/);
      process.argv = [old[0], "screenshot.mjs", "--only"];
      expect(() => parseArgs()).toThrow(/--only needs/);
      process.argv = [old[0], "screenshot.mjs", "--only", "not-a-shot"];
      expect(() => parseArgs()).toThrow(/unknown screenshot job/);
    } finally {
      process.argv = old;
    }
  });

  it("lists the review set of screenshot jobs", () => {
    expect(SHOT_NAMES.length).toBe(15);
    expect(SHOT_NAMES).toEqual([
      "desktop-sessions", "desktop-chat", "desktop-chat-top",
      "desktop-chat-expanded", "desktop-files", "desktop-browser",
      "desktop-dialog", "desktop-dialog-browser", "desktop-kept",
      "desktop-learnings", "desktop-new-session", "desktop-model-picker",
      "desktop-capabilities", "mobile-sessions", "mobile-chat",
    ]);
  });
});
