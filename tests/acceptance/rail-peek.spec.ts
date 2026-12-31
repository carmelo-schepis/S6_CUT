/**
 * The folded rail peeks open over the page, and must never be left covering it.
 *
 * Between 821 and 1180px (and on a desktop with the rail folded) the rail is
 * icon-only and widens to 224px over the page while the pointer rests on it.
 * As a plain :hover peek it stayed open after a destination was clicked: the
 * pointer was still inside the now-wide rail, so the controls at the left of
 * the new page sat underneath it and could not be clicked.
 */
import { expect, test, type Page } from "@playwright/test";

const railWidth = (page: Page) => page.locator(".app-rail").evaluate((rail) => rail.getBoundingClientRect().width);

test.describe("rail peek", () => {
  for (const viewport of [{ width: 1024, height: 768 }, { width: 1180, height: 820 }]) {
    test(`at ${viewport.width}px a chosen page is never left under the peeking rail`, async ({ page }) => {
      await page.setViewportSize(viewport);
      await page.goto("/", { waitUntil: "domcontentloaded" });
      const rail = page.locator(".app-rail");
      await expect(rail).toBeVisible();
      // The pointer starts at (0, 0), which is on the rail; start from the page.
      await page.mouse.move(viewport.width - 5, viewport.height - 5);
      await expect.poll(() => railWidth(page)).toBeLessThan(100);
      const folded = await railWidth(page);
      expect(folded, "the rail is folded to icons at this width").toBeLessThan(100);

      // Resting on the rail peeks it open…
      await page.getByRole("button", { name: "Library", exact: true }).hover();
      await expect.poll(() => railWidth(page)).toBeGreaterThan(200);
      await expect(rail).toHaveAttribute("data-peek", "open");

      // …and choosing a page folds it at once, with the pointer still inside.
      await page.getByRole("button", { name: "Projects", exact: true }).click();
      await expect(rail).not.toHaveAttribute("data-peek", "open");
      await expect.poll(() => railWidth(page)).toBeLessThan(100);

      // The control at the left of the page is reachable straight away.
      const auto = page.getByRole("button", { name: "Auto", exact: true });
      await auto.click({ timeout: 5_000 });
      await expect(auto).toHaveClass(/active/);
    });
  }

  test("crossing the rail without resting does not open it", async ({ page }) => {
    await page.setViewportSize({ width: 1024, height: 768 });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const rail = page.locator(".app-rail");
    await expect(rail).toBeVisible();
    await page.mouse.move(1000, 700);
    await expect.poll(() => railWidth(page)).toBeLessThan(100);
    const box = (await rail.boundingBox())!;
    await page.mouse.move(box.x + box.width + 300, box.y + 300);
    await page.mouse.move(box.x + 10, box.y + 300, { steps: 2 });
    await page.mouse.move(box.x + box.width + 300, box.y + 320, { steps: 2 });
    await page.waitForTimeout(300);
    await expect(rail).not.toHaveAttribute("data-peek", "open");
    expect(await railWidth(page)).toBeLessThan(100);
  });

  test("keyboard focus still opens the folded rail", async ({ page }) => {
    await page.setViewportSize({ width: 1024, height: 768 });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".app-rail")).toBeVisible();
    await expect(page.locator("#root")).not.toHaveAttribute("inert");
    await page.mouse.move(1000, 700);
    await expect.poll(() => railWidth(page)).toBeLessThan(100);
    await page.getByRole("button", { name: "Library", exact: true }).focus();
    await page.keyboard.press("Shift+Tab");
    await page.keyboard.press("Tab");
    await expect.poll(() => railWidth(page)).toBeGreaterThan(200);
  });

  for (const width of [1024, 1440]) {
    test(`at ${width}px an icon keeps its place while the rail opens and folds`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      await page.goto("/", { waitUntil: "domcontentloaded" });
      await expect(page.locator("#root")).not.toHaveAttribute("inert");
      await expect(page.locator("#startup-screen")).toHaveCount(0);
      await page.mouse.move(width - 5, 800);
      // Tablet widths are always folded and have no toggle.
      const collapse = page.getByRole("button", { name: "Collapse sidebar" });
      if (await collapse.isVisible()) await collapse.click();
      await page.mouse.move(width - 5, 800);
      await expect.poll(() => railWidth(page)).toBeLessThan(100);
      const last = page.locator(".app-rail .nav-item").last();
      expect((await page.locator(".help-launcher").boundingBox())!.height, "Help is as high as a page's row").toBeCloseTo((await last.boundingBox())!.height, 0);
      // The last page and Help: how far each moved or shrank from its first box.
      await page.evaluate(() => {
        const store = window as unknown as { furthest: number };
        store.furthest = 0;
        const icons = [[...document.querySelectorAll(".app-rail .nav-item svg")].at(-1)!, document.querySelector(".help-launcher svg")!];
        const places = () => icons.map((icon) => { const box = icon.getBoundingClientRect(); return [box.left, box.top, box.width]; }).flat();
        const first = places();
        const read = () => { store.furthest = Math.max(store.furthest, ...places().map((value, index) => Math.abs(value - first[index]))); requestAnimationFrame(read); };
        read();
      });
      await last.hover();
      await expect.poll(() => railWidth(page)).toBeGreaterThan(220);
      await page.mouse.move(width - 5, 800);
      await expect.poll(() => railWidth(page)).toBeLessThan(100);
      // Pinning it open and folding it again moves nothing either.
      for (const name of width >= 1181 ? ["Expand sidebar", "Collapse sidebar"] : []) {
        const pin = page.getByRole("button", { name, exact: true });
        await last.hover();
        await expect.poll(() => railWidth(page)).toBeGreaterThan(220);
        await pin.click();
        await page.waitForTimeout(300);
      }
      expect(await page.evaluate(() => (window as unknown as { furthest: number }).furthest), "furthest an icon moved or shrank, in px").toBeLessThanOrEqual(1);
    });
  }
});
