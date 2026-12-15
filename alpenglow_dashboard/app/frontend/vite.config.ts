import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Dev workflow: `uv run fastapi dev` serves the API on :8000; Vite proxies it.
export default defineConfig({
  plugins: [react()],
  // Tags data the browser keeps between visits (api/hooks.ts), so a new build
  // never renders a payload stored by an older one with a different shape.
  define: {
    __BUILD_ID__: JSON.stringify(new Date().toISOString()),
  },
  server: {
    proxy: {
      "/api": {
        target: "http://localhost:8000",
        changeOrigin: true,
      },
    },
  },
});
