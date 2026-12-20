import type { ClientRequest, IncomingMessage } from "node:http";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

/** API_WRITE_SECRET from the environment or the repo's .env, for the dev server only. */
function devWriteSecret(): string {
  if (process.env.API_WRITE_SECRET) return process.env.API_WRITE_SECRET;
  for (const file of [resolve(import.meta.dirname, "../../.env"), resolve(import.meta.dirname, "../.env")]) {
    try {
      const line = readFileSync(file, "utf8")
        .split(/\r?\n/)
        .find((l) => /^\s*API_WRITE_SECRET\s*=/.test(l));
      if (line) return line.split("=").slice(1).join("=").trim().replace(/^["']|["']$/g, "");
    } catch {
      /* no .env there */
    }
  }
  return "";
}

const backend = process.env.TRACKER_API ?? "http://127.0.0.1:8790";

export default defineConfig(({ command }) => {
  // Behind Cloudflare Access the browser's requests carry the Access JWT. Locally there is no
  // Access, so the dev proxy adds the write secret on the server side; it never reaches the
  // bundle or the browser.
  const secret = command === "serve" ? devWriteSecret() : "";
  const proxy = {
    target: backend,
    changeOrigin: false,
    // Only requests from this dev page get the secret. A form on another website posting to
    // localhost:5173 must not be able to make changes.
    configure: (p: { on: (event: "proxyReq", fn: (proxyReq: ClientRequest, req: IncomingMessage) => void) => void }) => {
      p.on("proxyReq", (proxyReq, req) => {
        if (!secret) return;
        const site = req.headers["sec-fetch-site"];
        const origin = req.headers.origin;
        const sameSite = site === undefined || site === "same-origin" || site === "none";
        const originOk = origin === undefined || /^http:\/\/(localhost|127\.0\.0\.1):5173$/.test(origin);
        if (sameSite && originOk) proxyReq.setHeader("X-Api-Write-Secret", secret);
      });
    },
  };
  return {
    plugins: [react(), tailwindcss()],
    server: { port: 5173, proxy: { "/api": proxy, "/calendar": proxy } },
    build: { outDir: "dist", sourcemap: false },
  };
});
