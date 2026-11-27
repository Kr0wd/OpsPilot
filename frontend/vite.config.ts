import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// The browser talks to /api; Vite forwards it to FastAPI, so no CORS setup is needed.
const proxy = {
  "/api": {
    target: "http://localhost:8000",
    changeOrigin: true,
    rewrite: (path: string) => path.replace(/^\/api/, ""),
  },
};

export default defineConfig({
  plugins: [react()],
  server: { proxy },
  preview: { proxy },
  test: { environment: "jsdom", setupFiles: ["./src/test/setup.ts"], css: false },
});
