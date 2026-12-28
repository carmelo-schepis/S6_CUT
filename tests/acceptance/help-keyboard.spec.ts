import { expect, test, type Page } from "@playwright/test";
import { skipOnIOSStatusView } from "./support/ios-status-view";

// Help lives in the desktop workspace; the iOS status view has no Help.
test.beforeEach(({}, testInfo) => skipOnIOSStatusView(testInfo));

const openHelp = async (page: Page) => {
  await page.getByRole("button", { name: "Open S6 Cut Help" }).click();
  const dialog = page.getByRole("dialog", { name: "S6 Cut Help" });
  await expect(dialog).toBeVisible();
  return dialog;
};

test.describe("Help keyboard use", () => {
  test("background polling leaves focus where the reader put it", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const dialog = await openHelp(page);
    const music = dialog.getByRole("button", { name: "Music mode", exact: true });
    await music.focus();
    // Two answered job polls, so the app has re-rendered behind the dialog.
    for (let poll = 0; poll < 2; poll += 1) await page.waitForResponse((response) => response.url().endsWith("/api/v1/jobs"), { timeout: 30_000 });
    await page.waitForTimeout(300);
    await expect(music).toBeFocused();
  });

  test("Tab reaches every preview video and never leaves the dialog", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const dialog = await openHelp(page);
    await dialog.locator("#help-subtitles-title").click();
    await page.keyboard.press("Tab");
    await expect(dialog.locator("video").first()).toBeFocused();
    await dialog.locator("#help-dialog-title").click();
    await page.keyboard.press("Shift+Tab");
    await expect(dialog.locator("video").last()).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(page.getByRole("button", { name: "Close S6 Cut Help" })).toBeFocused();
    // Each player is one stop, so Escape is never lost to its inner buttons.
    await dialog.getByRole("button", { name: "Troubleshooting", exact: true }).focus();
    const videos = dialog.locator("video");
    for (let index = 0; index < 4; index += 1) {
      await page.keyboard.press("Tab");
      await expect(videos.nth(index)).toBeFocused();
    }
    // Previews start themselves while loading, so let the last one settle first.
    await expect.poll(() => videos.last().evaluate((video: HTMLVideoElement) => video.readyState === 4 && !video.paused)).toBe(true);
    await page.waitForTimeout(300);
    const paused = () => videos.last().evaluate((video: HTMLVideoElement) => video.paused);
    await page.keyboard.press("Space");
    await expect.poll(paused).toBe(true);
    await page.keyboard.press("Space");
    await expect.poll(paused).toBe(false);
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
  });

  test("the first sidebar click after closing Help with Escape opens that page", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 850 });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await openHelp(page);
    await page.keyboard.press("Escape");
    const rail = page.locator(".app-rail");
    await expect.poll(async () => (await rail.boundingBox())!.width).toBeGreaterThan(200);
    // A real press takes time; the rail must not fold between press and release.
    const box = (await page.getByRole("button", { name: "Library", exact: true }).boundingBox())!;
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    await page.waitForTimeout(60);
    await page.mouse.up();
    await expect(page.getByRole("heading", { level: 1, name: "Library" })).toBeVisible();
    await expect(rail).not.toHaveAttribute("data-peek", "open");
  });
});
