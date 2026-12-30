import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";

// Two entry pages share one dist: index.html is the phone-first UI,
// desktop.html is the separate desktop console. The app serves both from
// the dist root on the same port and same origin — base "/", no proxy.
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
    rollupOptions: {
      input: {
        mobile: fileURLToPath(new URL("./index.html", import.meta.url)),
        desktop: fileURLToPath(new URL("./desktop.html", import.meta.url)),
      },
    },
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
