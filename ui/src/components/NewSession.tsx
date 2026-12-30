import { useMemo, useState } from "react";
import type { CapabilitiesResp, CapabilityAtom, Preset } from "../types";

/** The capability sheet: pick a saved set, build one atom by atom,
 * or manage saved sets. The server-side rules are mirrored here only to warn
 * before the request. */
interface Props {
  caps: CapabilitiesResp;
  busy: boolean;
  error: string | null;
  onCreate: (choice: {
    preset?: string;
    capabilities?: string[];
    prompt?: string;
  }) => void;
  onSave: (body: {
    id: string;
    title: string;
    doc: string;
    capabilities: string[];
    tools: null; // a saved set derives its allowlist — the server refuses "*"
    prompt: string | null;
  }) => void;
  onDelete: (id: string) => void;
  onCancel: () => void;
}

type Pane = "sets" | "build" | "manage";

export default function NewSession({ caps, busy, error, onCreate, onSave, onDelete, onCancel }: Props) {
  const [pane, setPane] = useState<Pane>("sets");
  const atoms = useMemo(
    () => new Map(caps.groups.flatMap((g) => g.capabilities).map((a) => [a.id, a])),
    [caps],
  );
  const [picked, setPicked] = useState<string[]>([]);
  const [from, setFrom] = useState<string | null>(null);
  const [prompt, setPrompt] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [naming, setNaming] = useState(false);
  const [newId, setNewId] = useState("");
  const [newTitle, setNewTitle] = useState("");
  const [askDel, setAskDel] = useState<string | null>(null);

  // UI convenience: pull required atoms into the draft; the server's closure
  // verifies completeness and refuses a missing dependency, never expands it
  const withDeps = (ids: string[]) => {
    const out = new Set<string>();
    const add = (id: string) => {
      if (out.has(id)) return;
      out.add(id);
      (atoms.get(id)?.requires ?? []).forEach(add);
    };
    ids.forEach(add);
    return [...out];
  };
  const needers = (id: string) =>
    picked.filter((p) => (atoms.get(p)?.requires ?? []).includes(id));

  const toggle = (id: string) => {
    setNotice(null);
    if (picked.includes(id)) {
      const kept = needers(id);
      if (kept.length) {
        // dropping the dependents silently would build a different set
        setNotice(`${id} is what ${kept.join(", ")} runs on — drop those first`);
        return;
      }
      setPicked(picked.filter((p) => p !== id));
    } else {
      setPicked(withDeps([...picked, id]));
    }
    setFrom(null);
  };

  const startFrom = (p: Preset) => {
    setPicked(withDeps(p.capabilities));
    setPrompt(p.prompt);
    setFrom(p.id);
    // a "*" set inherits the config's defaultTools; a copy built here can
    // only carry an explicit allowlist — say so BEFORE the session starts:
    // it is a tools-MODE change the copy does not echo anywhere else
    setNotice(
      p.tools === "*"
        ? `“${p.title}” inherits the config's default tools — this copy can ` +
            `only carry an explicit --tools allowlist. Start the saved set ` +
            `itself (back on the saved sets) to keep the inheritance.`
        : null,
    );
    setNaming(false);
    setNewId("");
    setNewTitle("");
    setPane("build");
  };

  const tools = useMemo(
    () => [...new Set(picked.flatMap((id) => atoms.get(id)?.tools ?? []))].sort(),
    [picked, atoms],
  );
  const readOnly =
    tools.length > 0 && tools.every((t) => caps.read_only_tools.includes(t));
  const lib = picked.some((id) => atoms.get(id)?.lib);
  const browser = picked.some((id) => atoms.get(id)?.browser);
  // mirrors the server's create check: a set must derive a NON-EMPTY tool
  // allowlist, and a read-only one carries its own prompt
  const blocked =
    picked.length === 0 || tools.length === 0 || (readOnly && !prompt);

  // the server accepts a prompt on ANY explicit set (it is only REQUIRED
  // for a read-only one), so a chosen prompt always rides
  const start = () =>
    onCreate({ capabilities: picked, ...(prompt ? { prompt } : {}) });

  return (
    <div className="sheet-scrim" onClick={busy ? undefined : onCancel}>
      <div className="sheet" onClick={(e) => e.stopPropagation()}>
        <div className="sheet-title">
          {pane === "sets" ? "Start a session" : pane === "build" ? "Choose capabilities" : "Saved sets"}
        </div>
        <div className="cap-row">
          <span className="cap-label">from the config</span>
          <span className="chip">{caps.config_version ?? "none active"}</span>
        </div>
        {error && <div className="sheet-error">{error}</div>}

        {pane === "sets" && (
          <>
            <div className="sheet-detail">
              A session's capabilities are fixed at creation. {caps.presets.length}{" "}
              saved sets.
            </div>
            <div className="model-list">
              {caps.presets.map((p) => (
                <button
                  key={p.id}
                  className="model-row"
                  disabled={busy}
                  onClick={() => onCreate({ preset: p.id })}
                >
                  <div className="model-name">
                    {p.title}
                    {p.id === caps.default_preset && (
                      <span className="chip">default</span>
                    )}
                    {p.origin === "repo" ? null : <span className="chip">yours</span>}
                  </div>
                  <div className="model-cap">
                    {p.doc}
                    {p.capabilities.length > 0 && (
                      <div className="cap-chips">
                        {p.capabilities.map((id) => (
                          <span key={id} className="chip">{atoms.get(id)?.title ?? id}</span>
                        ))}
                      </div>
                    )}
                  </div>
                </button>
              ))}
              <button className="btn wide" disabled={busy} onClick={() => setPane("build")}>
                Build a set yourself
              </button>
              {caps.presets.some((p) => p.origin === "human") && (
                <button className="btn wide ghost" disabled={busy} onClick={() => setPane("manage")}>
                  Manage your sets
                </button>
              )}
            </div>
          </>
        )}

        {pane === "build" && (
          <>
            <div className="sheet-detail">
              The set you pick decides the session's tools, extensions, skills,
              env keys, and mounts.{" "}
              {from ? `Started from “${from}”.` : "This set is its own."}
            </div>
            {caps.groups
              .filter((g) => g.capabilities.length)
              .map((g) => (
                <div key={g.id} className="cap-list">
                  <div className="cap-row">
                    <span className="cap-label">{g.id}</span>
                  </div>
                  {g.capabilities.map((a: CapabilityAtom) => (
                    <label key={a.id} className="mini cap-check" title={a.doc}>
                      <input
                        type="checkbox"
                        checked={picked.includes(a.id)}
                        disabled={busy}
                        onChange={() => toggle(a.id)}
                      />
                      <b>{a.title}</b>
                      <span className="mini-hint">
                        {[
                          a.tools.length ? a.tools.join(" ") : null,
                          a.extensions.length ? `${a.extensions.length} ext` : null,
                          a.skills.length ? `${a.skills.length} skill` : null,
                          a.env.length ? a.env.join(" ") : null,
                          a.browser ? "browser" : null,
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </span>
                    </label>
                  ))}
                </div>
              ))}
            <div className="cap-list">
              <div className="cap-row">
                <span className="cap-label">tools</span>
                <span className="cap-value mini-hint">
                  {tools.length
                    ? `an explicit allowlist of exactly what these grant: ${tools.join(", ")}`
                    : "none — every capability picked so far declares no tool"}
                  . A session started this way never inherits the config's
                  defaultTools; start it from a saved set that does. Sets
                  saved from this pane derive the same allowlist.
                </span>
              </div>
              {picked.length > 0 && tools.length === 0 && (
                <div className="mini-hint">
                  the server refuses a set that grants no tool: pick one that
                  declares a tool (or start from a saved set)
                </div>
              )}
            </div>
            <div className="cap-list">
              <div className="cap-row">
                <span className="cap-label">prompt</span>
                <span className="cap-value">
                  <div className="cap-chips">
                    <button
                      className="mini-btn"
                      disabled={busy}
                      onClick={() => setPrompt(null)}
                    >
                      the config's SYSTEM.md
                    </button>
                    {caps.prompts.map((p) => (
                      <button
                        key={p}
                        className="mini-btn"
                        disabled={busy}
                        onClick={() => setPrompt(p)}
                      >
                        {p}
                      </button>
                    ))}
                  </div>
                  {readOnly && !prompt && (
                    <div className="mini-hint">
                      a read-only session needs its own prompt — the config's
                      SYSTEM.md promises editing, writing and the web
                    </div>
                  )}
                </span>
              </div>
              <div className="cap-row">
                <span className="cap-label">mounts</span>
                <span className="cap-value">
                  ./lib {lib ? "read-only" : "not mounted"}
                  {browser ? " · a browser of its own" : ""}
                </span>
              </div>
            </div>
            {notice && <div className="sheet-error">{notice}</div>}
            <div className="model-list">
              <button className="btn wide" disabled={busy || blocked} onClick={start}>
                {busy ? "starting…" : `Start with ${picked.length} capabilities`}
              </button>
              {readOnly && !prompt && (
                <div className="mini-hint">
                  this set is read-only: pick the prompt it runs under first
                </div>
              )}
              {naming ? (
                <>
                  <input
                    className="input"
                    placeholder="set id (lowercase, e.g. research)"
                    value={newId}
                    onChange={(e) => setNewId(e.target.value)}
                  />
                  <input
                    className="input"
                    placeholder="name (shown in the picker)"
                    value={newTitle}
                    onChange={(e) => setNewTitle(e.target.value)}
                  />
                  <button
                    className="btn wide"
                    disabled={busy || blocked || !/^[a-z][a-z0-9_-]*$/.test(newId) || !newTitle.trim()}
                    onClick={() =>
                      onSave({
                        id: newId,
                        title: newTitle.trim(),
                        doc: picked.map((id) => atoms.get(id)?.title ?? id).join(", "),
                        capabilities: picked,
                        tools: null,
                        prompt,
                      })
                    }
                  >
                    Save it as a set
                  </button>
                  <button className="btn wide ghost" disabled={busy} onClick={() => setNaming(false)}>
                    Keep it for this session only
                  </button>
                </>
              ) : (
                <button className="btn wide ghost" disabled={busy || blocked} onClick={() => setNaming(true)}>
                  Save this set for later…
                </button>
              )}
              <button className="btn wide ghost" disabled={busy} onClick={() => setPane("sets")}>
                Back to the saved sets
              </button>
            </div>
          </>
        )}

        {pane === "manage" && (
          <>
            <div className="sheet-detail">
              The sets the config ships come and go with the config; yours live
              in the registry. Deleting a set never touches a session — each one
              carries its own resolution.
            </div>
            <div className="model-list">
              {caps.presets.map((p) => (
                <div key={p.id} className="cap-list">
                  <div className="cap-row">
                    <span className="cap-label">{p.title}</span>
                    <span className="cap-value">
                      <span className="chip">{p.origin === "repo" ? "the config's" : "yours"}</span>
                      {p.origin === "repo" ? null : askDel === p.id ? (
                        <>
                          <button
                            className="mini-btn danger"
                            disabled={busy}
                            onClick={() => onDelete(p.id)}
                          >
                            delete {p.id}
                          </button>
                          <button className="mini-btn" disabled={busy} onClick={() => setAskDel(null)}>
                            keep
                          </button>
                        </>
                      ) : (
                        <button className="mini-btn" disabled={busy} onClick={() => setAskDel(p.id)}>
                          delete…
                        </button>
                      )}
                    </span>
                  </div>
                  <div className="model-cap">
                    {p.doc}
                    <button className="mini-btn" disabled={busy} onClick={() => startFrom(p)}>
                      edit a copy…
                    </button>
                  </div>
                </div>
              ))}
              <button className="btn wide ghost" disabled={busy} onClick={() => setPane("sets")}>
                Back
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
