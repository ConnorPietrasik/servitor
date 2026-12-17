import { describe, expect, it } from "vitest";
import { NEAR_TAIL, atTail } from "../src/components/Tail";

// the panel-follow tolerance. A body of clientHeight 100 scrolled to its
// bottom sits at scrollTop 200; every case is that scroll minus a gap.
describe("atTail", () => {
  it("counts a body sitting at its bottom", () => {
    expect(atTail(200, 100, 300)).toBe(true);
  });

  it("tolerates a gesture that lands short", () => {
    expect(atTail(200 - NEAR_TAIL, 100, 300)).toBe(true); // exactly the gap
    expect(atTail(200 - NEAR_TAIL + 1, 100, 300)).toBe(true);
  });

  it("lets go once the human is meaningfully up", () => {
    expect(atTail(200 - NEAR_TAIL - 1, 100, 300)).toBe(false);
  });

  it("counts a body that does not overflow", () => {
    expect(atTail(0, 100, 40)).toBe(true);
  });
});
