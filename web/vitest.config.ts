import { svelte } from "@sveltejs/vite-plugin-svelte";
import { playwright } from "@vitest/browser-playwright";
import { fileURLToPath } from "node:url";
import { configDefaults, defineConfig } from "vitest/config";

import { mouseDown, mouseMoveAway, mouseUp } from "./mouseCommands.ts";

const BROWSER_TESTS = "**/*.browser.test.ts";

export default defineConfig({
  plugins: [svelte()],
  resolve: {
    // Without it Svelte resolves to its server build, which cannot mount.
    conditions: ["browser"],
    alias: {
      $lib: fileURLToPath(new URL("./src/lib", import.meta.url)),
    },
  },
  test: {
    projects: [
      {
        extends: true,
        test: {
          name: "node",
          environment: "node",
          exclude: [...configDefaults.exclude, BROWSER_TESTS],
        },
      },
      {
        extends: true,
        test: {
          name: "browser",
          include: [BROWSER_TESTS],
          browser: {
            enabled: true,
            headless: true,
            screenshotFailures: false,
            provider: playwright(),
            instances: [{ browser: "chromium" }],
            commands: { mouseDown, mouseMoveAway, mouseUp },
          },
        },
      },
    ],
  },
});
