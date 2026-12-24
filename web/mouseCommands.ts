/** The real mouse, a step at a time, for browser tests: Vitest's own
 *  `userEvent` has a click and a drag but no press that stays down. */

import type {} from "@vitest/browser-playwright";
import type { BrowserCommand } from "vitest/node";

/** Under a test's own timeout, whose message would not name the button. */
const HOVER_TIMEOUT_MS = 3000;

export const mouseDown: BrowserCommand<[selector: string]> = async ({ iframe, page }, selector) => {
  await iframe.locator(selector).hover({ timeout: HOVER_TIMEOUT_MS });
  await page.mouse.down();
};

/** Off every button, to the far corner of the page. */
export const mouseMoveAway: BrowserCommand<[]> = async ({ page }) => {
  const { width, height } = page.viewportSize()!;
  await page.mouse.move(width - 1, height - 1);
};

export const mouseUp: BrowserCommand<[]> = async ({ page }) => {
  await page.mouse.up();
};

declare module "vitest/browser" {
  interface BrowserCommands {
    mouseDown: (selector: string) => Promise<void>;
    mouseMoveAway: () => Promise<void>;
    mouseUp: () => Promise<void>;
  }
}
