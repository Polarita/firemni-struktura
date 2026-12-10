import { defineConfig } from "astro/config";
import tailwindcss from "@tailwindcss/vite";

export default defineConfig({
  base: process.env.POLARITA_WEB_BASE || "/",
  output: "static",
  trailingSlash: "always",
  build: { inlineStylesheets: "always" },
  vite: { plugins: [tailwindcss()] }
});
