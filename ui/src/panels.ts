// What an open panel costs, and the key its open state rides under.
//
// The two panels of one tool call are separate rows — the call's own line
// (its arguments) and the result row that follows the message — so their
// open state is namespaced by row. The prefix is the namespace; the id
// behind it is the CALL, which is what the wire is asked for (see
// toolWants).
//
// Only a real call id can be named: a name or an entry id would be accepted
// by the server and match no call. So an id-less call falls back to a key
// that carries a marker and names NO call — the row already carries that
// body's size, and buying it would mean the whole category.
//
// A thinking panel is asked for the other way: its body is the MESSAGE's
// accumulator, so the ask names the message (see thinkWants). A row this
// client minted names no message, so the panel asks for NOTHING and the
// branch read its own tap spends is what names it (see unnamedReasoning) —
// it never falls back to the category, which would buy the whole branch's
// reasoning for one open panel.
//
// The row keys live here too: the render and the ask are the same
// computation, so they share one derivation (panelRows) rather than each
// keeping a copy that could drift.

import { wantCall, wantMsg, type Want } from "./api";
import { thinkingPanels } from "./blocks";
import { fnv1a } from "./identity";
import { isLiveId, isSettledLiveId, roleOrdinals } from "./rows";
import type { Row } from "./types";

const ARGS = "t:";
const RESULT = "r:";
// the fallback namespace: "no call to name", keyed by whatever the row has
const ANON = "t?";
const ANON_RESULT = "r?";

// The tail's panel namespace: its text is still growing, so it cannot be
// keyed by content yet (Chat.tsx carries those states to the row's own key
// when the tail moves on).
export const TAIL_PANEL = "__tail__";

// A thinking panel's key grammar, owned here because the render and the
// wire ask both read it.
const THINK_PANEL = /^(.*):th(\d+)$/;

// The key a row's panel open state is remembered under. Not the message's
// id: a re-attach hands a live message the transcript's own id, and a panel
// the human opened must survive that. The content (assistant text is never
// projected) says WHICH message; the per-role ordinal says WHICH twin — a
// repeated exchange produces identical content, and a shared key would open
// and close both panels at once. A fork clears the state with the branch; a
// compaction renumbers the survivors and orphans an open panel's state,
// which the next fork or session change sweeps. The tail is keyed as the
// tail: its text is still growing.
//
// Not exported: `panelRows` is the one derivation, and a caller building its
// own key is exactly the drift this module exists to prevent.
function panelKey(m: Row, ordinal: number, tail: boolean): string {
  if (tail) return TAIL_PANEL;
  const ids = m.tool_calls.map((t) => t.id).join(",");
  return `${ordinal}.${m.role}.${m.text.length}.${fnv1a(`${m.text}|${ids}`)}`;
}

// A row's thinking panels, by the key each one's open state rides under:
// the render's own `thinkKey(row, block)`.
export const thinkKey = (row: string, block: number) => `${row}:th${block}`;
// The block a thinking panel's key names, or -1 when the key is not one.
export function thinkBlock(key: string): number {
  const m = THINK_PANEL.exec(key);
  return m ? Number(m[2]) : -1;
}

// One pass over the branch: every row with the key the render gives it.
// The render and the wire ask must agree about which row a key names, so
// they derive it in one place.
export interface PanelRow {
  m: Row;
  ord: number;
  /** the render's tail rule: last row and an assistant, its text growing */
  tail: boolean;
  key: string;
}

export function panelRows(msgs: Row[]): PanelRow[] {
  const ords = roleOrdinals(msgs);
  return msgs.map((m, i) => {
    const tail = i === msgs.length - 1 && m.role === "assistant";
    return { m, ord: ords[i], tail, key: panelKey(m, ords[i], tail) };
  });
}

// The id each thinking panel of each row can name on the wire, keyed by
// that panel's own key. Built from the SAME derivation the render keys its
// rows under (panelRows): a key the render never gives is an id nobody
// finds, and a panel that finds no id never fetches its body.
export function thinkIds(rows: PanelRow[]): Map<string, string> {
  const byKey = new Map<string, string>();
  for (const { m, key } of rows)
    for (let b = 0; b < thinkingPanels(m); b++)
      byKey.set(thinkKey(key, b), m.id);
  return byKey;
}

// the call's own line: its arguments
export const argsKey = (id: string, name: string) =>
  id ? `${ARGS}${id}` : `${ANON}${name}`;
// the row after the message: its output
export const resultKey = (toolCallId: string, id: string) =>
  toolCallId ? `${RESULT}${toolCallId}` : `${ANON_RESULT}${id}`;

// the call an open panel names, or null when the key is not a tool panel
// with a call behind it
export function callOfPanelKey(key: string): string | null {
  if (key.startsWith(ARGS)) return key.slice(ARGS.length) || null;
  if (key.startsWith(RESULT)) return key.slice(RESULT.length) || null;
  return null;
}

// What the open tool panels ask the server for: one entry per call with a
// panel open, and the CATEGORY when the "expanded by default" checkbox
// already puts it on the wire (then every call is bought, and naming them
// one by one would only lengthen the URL).
//
// The checkbox is the difference between LIVE and CLICK-TO-FETCH. Checked,
// the category is on the wire and every body streams as it happens. Not
// checked, a call is named for as long as its panel is open — which also
// puts the stream's own later frames for that call on the wire, so a call
// that has not settled yet delivers what it has (its args are final at
// `toolcall_end`, before it runs) and the rest as it lands.
export function toolWants(
  open: Map<string, boolean>,
  expandAll: boolean,
): Want[] {
  if (expandAll) return ["tools"];
  const calls = new Set<string>();
  for (const [key, on] of open) {
    if (!on) continue;
    const call = callOfPanelKey(key);
    if (call) calls.add(call);
  }
  return [...calls].map(wantCall);
}

// What the open thinking panels ask the server for: one `think:<entryId>`
// per open panel whose row the TRANSCRIPT has named. The checkbox is the
// only thing that puts a body still being written on the wire: pi mints an
// entry's id when it appends it, so a row this client minted names nothing
// — and neither does a key whose row is gone, nor an empty one, which the
// server would read as a bare prefix and 400 the whole snapshot over.
export function thinkWants(
  open: Map<string, boolean>,
  ids: Map<string, string>,
  expandAll: boolean,
): Want[] {
  if (expandAll) return ["thinking"];
  const asks = new Set<Want>();
  for (const [key, on] of open) {
    if (!on) continue;
    const id = ids.get(key);
    if (!id || isLiveId(id)) continue;
    asks.add(wantMsg(id));
  }
  return [...asks];
}

// What the open thinking panels cannot be served YET, as the ids of the rows
// they sit on: rows this client settled and a snapshot has not handed an
// entry id for yet. `think:<id>` asks by the transcript's own id, so these
// are exactly the panels whose body is one branch read away — and pi appends
// the entry a moment AFTER the `message_end` frame, so a read can still beat
// it (Chat.tsx spends one read per row that joins this list).
//
// A row still STREAMING is deliberately not one: pi has written no entry at
// all, so there is nothing to name, and the `thinking` category is that
// body's path.
//
// Nor is one while the box is checked: the category already puts every body
// on the wire, so the row being unnamed costs the panel nothing.
export function unnamedReasoning(
  ids: Map<string, string>,
  open: Map<string, boolean>,
  expandAll: boolean,
): string[] {
  if (expandAll) return [];
  const waiting: string[] = [];
  for (const [key, on] of open) {
    if (!on) continue;
    const id = ids.get(key);
    if (id && isSettledLiveId(id) && !waiting.includes(id)) waiting.push(id);
  }
  return waiting;
}
