import { useLayoutEffect, useRef } from "react";
import type { ReactNode } from "react";

/**
 * A preformatted panel body that holds its bottom while the human is at
 * it: a growing body (a streamed thinking block, a running tool's
 * partial output) otherwise leaves the newest line below the fold.
 * `follow` only seeds that state — a human's scroll back to the tail
 * re-arms it either way. The growth IS the render: one scroll write per
 * delta, in a layout effect, before paint.
 */

// how close to the bottom still counts as "at the bottom" (px): a
// trackpad's last fling and a phone's rubber-band both land a few px
// short, and the human meant "I am here"
export const NEAR_TAIL = 48;

export function atTail(
  scrollTop: number,
  clientHeight: number,
  scrollHeight: number,
): boolean {
  return scrollTop + clientHeight + NEAR_TAIL >= scrollHeight;
}

// the children as plain text, or null when they hold something that
// cannot be compared
function bodyText(node: ReactNode): string | null {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string") return node;
  if (typeof node === "number") return String(node);
  if (Array.isArray(node)) {
    let s = "";
    for (const n of node) {
      const t = bodyText(n);
      if (t === null) return null;
      s += t;
    }
    return s;
  }
  return null;
}

export default function Tail({
  className,
  follow = false,
  children,
}: {
  className: string;
  follow?: boolean;
  children: ReactNode;
}) {
  const box = useRef<HTMLPreElement | null>(null);
  const stick = useRef(follow);
  // the position this component last wrote: a scroll landing there is
  // our own write, not the human's (NaN until the first write)
  const pinned = useRef(Number.NaN);
  // the children and the body this component last followed: two bodies
  // can land on the same height, so the write is gated on the content,
  // not the scrollHeight
  const seen = useRef<ReactNode | null>(null);
  const last = useRef<string | null>(null);

  // follow turning on re-sticks: a body that starts growing after mount
  // still follows its tail; letting go stays the human's scroll
  useLayoutEffect(() => {
    if (follow) stick.current = true;
  }, [follow]);

  useLayoutEffect(() => {
    const el = box.current;
    // only a real delta is a write: an unrelated re-render must not touch
    // the scroll position
    if (!el || !stick.current) return;
    if (children === seen.current) return; // same children, same body
    seen.current = children;
    const body = bodyText(children);
    if (body !== null && body === last.current) return;
    last.current = body;
    el.scrollTop = el.scrollHeight;
    pinned.current = el.scrollTop;
  });

  return (
    <pre
      ref={box}
      className={className}
      onScroll={() => {
        // scroll is a non-delegated React event: the transcript's own
        // follow never hears a panel's scroll
        const el = box.current;
        if (!el) return;
        // our own write, not a human's (sub-pixel readback tolerance)
        if (stick.current && Math.abs(el.scrollTop - pinned.current) <= 1) return;
        stick.current = atTail(el.scrollTop, el.clientHeight, el.scrollHeight);
      }}
    >
      {children}
    </pre>
  );
}
