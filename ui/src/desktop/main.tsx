import React from "react";
import ReactDOM from "react-dom/client";
import { HashRouter } from "react-router-dom";
import DesktopApp from "./App";
import "../styles.css";
import "./desktop.css";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <HashRouter>
      <DesktopApp />
    </HashRouter>
  </React.StrictMode>,
);
