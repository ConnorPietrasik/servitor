import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The built app is served BY the servitor app (same port, same origin):
// base "/" with no proxy — /api/* is same-origin.
export default defineConfig({
  plugins: [react()],
  base: "/",
  build: {
    outDir: "dist",
    // hashed asset names: safe long-term cache
    assetsDir: "assets",
    // noVNC 1.7 measures WebCodecs support at import time with a top-level
    // await, which es2020 has no syntax for. The app already needs a modern
    // browser (ESM, SSE, WS); this just says so to the bundler.
    target: "es2022",
  },
  server: {
    // dev convenience: proxy the API to a local app instance
    proxy: {
      "/api": "http://127.0.0.1:8471",
      "/panel": "http://127.0.0.1:8471",
      "/healthz": "http://127.0.0.1:8471",
    },
  },
});
