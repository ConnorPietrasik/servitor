import { useEffect } from "react";
import type { ModelCatalog, ModelEntry, ModelSel } from "../types";
import { modelKey } from "../types";

// The model sheet: this session's catalog only — it never lists a model it
// cannot be switched to. A failed switch stays open with the reason.
interface Props {
  catalog: ModelCatalog;
  // the model in effect, or null when nobody switched — the config default
  // is what runs
  current: ModelSel | null;
  busy: boolean;
  error: string | null;
  onPick: (m: ModelEntry) => void;
  onClose: () => void;
}

export default function ModelPicker({
  catalog,
  current,
  busy,
  error,
  onPick,
  onClose,
}: Props) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const effectiveKey = current
    ? modelKey(current)
    : catalog.default
      ? modelKey(catalog.default)
      : null;

  return (
    <div className="sheet-scrim" onClick={onClose}>
      <div
        className="sheet"
        role="dialog"
        aria-modal="true"
        aria-label="Model for this session"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="sheet-title">Model</div>
        <div className="sheet-detail">
          switches from the next request (a run in flight is not interrupted),
          for this session only — new sessions boot{" "}
          <b>{catalog.default ? catalog.default.name : "the config default"}</b>.
          <br />
          config {catalog.version}
        </div>
        {error && <div className="sheet-error">{error}</div>}
        <div className="model-list">
          {catalog.models.map((m) => {
            const on = modelKey(m) === effectiveKey;
            return (
              <button
                key={modelKey(m)}
                className={`model-row ${on ? "on" : ""}`}
                disabled={busy || on}
                onClick={() => onPick(m)}
              >
                <span className="model-name">
                  {on ? "✓ " : ""}
                  {m.name}
                </span>
                <span className="model-cap">
                  {m.provider}
                  {m.contextWindow ? ` · ${Math.round(m.contextWindow / 1000)}k ctx` : ""}
                  {m.input.includes("image") ? " · image" : ""}
                </span>
              </button>
            );
          })}
        </div>
        <button className="btn wide" onClick={onClose} disabled={busy} autoFocus>
          close
        </button>
      </div>
    </div>
  );
}
