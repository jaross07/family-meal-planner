import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

/** API_WRITE_SECRET from the environment or the repo's .env, for the dev server only. */
function devWriteSecret(): string {
  if (process.env.API_WRITE_SECRET) return process.env.API_WRITE_SECRET;
  for (const file of [resolve(__dirname, "../../.env"), resolve(__dirname, "../.env")]) {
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
    headers: secret ? { "X-Api-Write-Secret": secret } : undefined,
  };
  return {
    plugins: [react(), tailwindcss()],
    server: { port: 5173, proxy: { "/api": proxy, "/calendar": proxy } },
    build: { outDir: "dist", sourcemap: false },
  };
});
