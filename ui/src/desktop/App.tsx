import { Route, Routes, useNavigate } from "react-router-dom";
import Confirm from "../components/Confirm";
import NewSession from "../components/NewSession";
import DesktopSidebar from "./Sidebar";
import DesktopSessions from "./views/Sessions";
import DesktopChat from "./views/Chat";
import DesktopKept from "./views/Kept";
import DesktopLearnings from "./views/Learnings";
import { confirmDetail } from "../sessionHelpers";
import { useSessionsData, useSessionCreate, useSessionDelete } from "../sessionsCore";

export default function DesktopApp() {
  const nav = useNavigate();
  const { sessions, usage, err, setErr, clearErr, load, toggleStable } = useSessionsData();
  const {
    creating, askCreate, caps, createErr, openCreate, create, saveSet, deleteSet, cancelCreate,
  } = useSessionCreate(nav, setErr, () => void load(), clearErr);
  const {
    askDelete, deleting, deleteErr, askDeleteSession, doDelete, cancelDelete,
  } = useSessionDelete(load, setErr, clearErr);

  return (
    <div className="desktop-app">
      <DesktopSidebar
        sessions={sessions}
        usage={usage}
        err={err}
        creating={creating}
        onNewSession={() => void openCreate()}
      />
      <div className="d-main">
        <Routes>
          <Route
            path="/"
            element={
              <DesktopSessions
                sessions={sessions}
                usage={usage}
                creating={creating}
                deleting={deleting}
                deletingId={askDelete?.id ?? null}
                onOpenCreate={() => void openCreate()}
                onToggleStable={(s) => void toggleStable(s)}
                onDelete={askDeleteSession}
              />
            }
          />
          <Route
            path="/s/:sid"
            element={<DesktopChat usage={usage} onRowChanged={() => void load()} />}
          />
          <Route path="/kept" element={<DesktopKept />} />
          <Route path="/learnings" element={<DesktopLearnings />} />
        </Routes>
      </div>

      {askCreate && caps && (
        <NewSession
          caps={caps}
          busy={creating}
          error={createErr}
          onCreate={(choice) => void create(choice)}
          onSave={(body) => void saveSet(body)}
          onDelete={(id) => void deleteSet(id)}
          onCancel={cancelCreate}
        />
      )}

      {askDelete && (
        <Confirm
          title="Delete this session?"
          detail={confirmDetail(askDelete, usage)}
          confirmLabel="delete session"
          busy={deleting}
          error={deleteErr}
          onCancel={cancelDelete}
          onConfirm={() => void doDelete()}
        />
      )}
    </div>
  );
}
