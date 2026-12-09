import { useEffect, useState } from "react";
import * as api from "../api";
import type { SessionCapabilities } from "../types";

interface Props {
  sid: string;
  onClose: () => void;
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div className="cap-row">
      <span className="cap-label">{label}</span>
      <span className="cap-value mono">{value}</span>
    </div>
  );
}

export default function Capabilities({ sid, onClose }: Props) {
  const [caps, setCaps] = useState<SessionCapabilities | null>(null);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  useEffect(() => {
    let live = true;
    api
      .getSessionCapabilities(sid)
      .then((c) => live && setCaps(c))
      .catch((e) => live && setErr(String(e)));
    return () => {
      live = false;
    };
  }, [sid]);

  return (
    <div className="sheet-scrim" onClick={onClose}>
      <div
        className="sheet"
        role="dialog"
        aria-modal="true"
        aria-label="What this session can do"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="sheet-title">This session can</div>
        {err && <div className="sheet-error">{err}</div>}
        {!caps && !err && <div className="muted">reading the row…</div>}
        {caps && (
          <>
            <div className="sheet-detail">
              Chosen at creation; every respawn re-runs the same grant.
            </div>
            <div className="cap-list">
              <div className="cap-chips">
                {caps.capabilities.map((c) => (
                  <span key={c.id} className="chip idle" title={c.doc}>
                    {c.title}
                  </span>
                ))}
              </div>
              <Row label="tools" value={caps.tools.declared.join(", ") || "none"} />
              {caps.tools.mode === "inherit" && (
                <div className="model-cap">
                  no --tools on the line: the config's default tools plus what the
                  granted extensions register active
                  {caps.tools.granted_but_not_declared.length > 0 &&
                    ` — these are granted but not in the config's default tools, so the model is not shown them: ${caps.tools.granted_but_not_declared.join(", ")}`}
                </div>
              )}
              {caps.prompt && <Row label="prompt" value={caps.prompt} />}
              <Row
                label="extensions"
                value={caps.extensions.join(", ") || "none (nothing loads)"}
              />
              {caps.missing_extensions.length > 0 && (
                <div className="model-cap">
                  not installed on this guest, so not loaded:{" "}
                  {caps.missing_extensions.join(", ")}
                </div>
              )}
              <Row label="skills" value={caps.skills.join(", ") || "none"} />
              <Row label="env" value={caps.env.join(", ") || "no keys"} />
              <Row
                label="mounts"
                value={[
                  caps.lib ? "./lib (read-only)" : null,
                  caps.browser ? "browser" : null,
                  caps.mcp ? "mcp" : null,
                ]
                  .filter(Boolean)
                  .join(", ") || "nothing of its own"}
              />
              {caps.argv && (
                <>
                  <Row label="argv" value={caps.argv.join(" ")} />
                  <div className="model-cap">
                    the line this process was actually spawned with
                  </div>
                </>
              )}
            </div>
          </>
        )}
        <button className="btn wide" onClick={onClose} autoFocus>
          close
        </button>
      </div>
    </div>
  );
}
