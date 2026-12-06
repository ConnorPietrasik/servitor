import { Route, Routes } from "react-router-dom";
import Sessions from "./views/Sessions";
import Chat from "./views/Chat";
import Kept from "./views/Kept";
import Learnings from "./views/Learnings";

export default function App() {
  return (
    <Routes>
      <Route path="/" element={<Sessions />} />
      <Route path="/s/:sid" element={<Chat />} />
      <Route path="/kept" element={<Kept />} />
      <Route path="/learnings" element={<Learnings />} />
    </Routes>
  );
}
