// A tool panel's open state, and what an open panel costs.
//
// The two panels of one call are separate rows — the call's own line (its
// arguments) and the result row that follows the message — so their open
// state is namespaced by row. The prefix is the namespace; the id behind it
// is the CALL, which is what the wire is asked for (see toolWants).
//
// Only a real call id can be named: a name or an entry id would be accepted
// by the server and match nothing. So an id-less call falls back to a key
// that carries a marker and names NO call — the row already carries that
// body's size, and buying it would mean the whole category.

import { wantCall, type Want } from "./api";

const ARGS = "t:";
const RESULT = "r:";
// the fallback namespace: "no call to name", keyed by whatever the row has
const ANON = "t?";
const ANON_RESULT = "r?";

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
