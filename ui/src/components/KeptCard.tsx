import * as api from "../api";
import type { KeepRow, LibRow } from "../types";
import { fmtBytes } from "../format";

export function KeptCard({
  row,
  kind,
  time,
  onDelete,
}: {
  row: KeepRow | LibRow;
  kind: "keep" | "lib";
  time: string;
  onDelete: () => void;
}) {
  return (
    <li className="card">
      <div className="card-main">
        <div className="card-title">
          <span className="name">{row.path}</span>
        </div>
        <div className="card-meters">
          <span>{fmtBytes(row.size)}</span>
          <span>{time}</span>
          <span>{row.mime}</span>
        </div>
        <div className="row btn-row">
          <a
            className="btn primary sm"
            href={kind === "keep" ? api.keptDownloadUrl(row.path) : api.libDownloadUrl(row.path)}
            download
          >
            ↓ download
          </a>
          <button className="btn ghost sm" onClick={onDelete}>
            delete
          </button>
        </div>
      </div>
    </li>
  );
}
