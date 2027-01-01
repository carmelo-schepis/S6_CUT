import { readFileSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";
import { skipOnIOSStatusView } from "./support/ios-status-view";

test.use({ serviceWorkers: "block" });
test.beforeEach(({}, testInfo) => skipOnIOSStatusView(testInfo));
// A test can end while a request it changes is still on its way; that answer no longer matters.
test.afterEach(({ page }) => page.unrouteAll({ behavior: "ignoreErrors" }));

const PAGES = ["Projects", "Music", "Library", "Import", "Shorts Editor", "Downloader", "Jobs", "Settings"];

async function open(page: Page, name: string) {
  const tab = { Music: "Projects", Import: "Library" }[name] ?? name;
  await page.locator("nav").getByRole("button", { name: tab, exact: true }).locator("visible=true").first().click();
  if (name === "Music") await page.locator(".projects-page button").filter({ hasText: /Music mode/ }).first().click();
  if (name === "Import") await page.getByRole("button", { name: "Import asset", exact: true }).first().click();
  await page.waitForTimeout(500);
}

/** Boxes that mark out a region: a fill with corners or an edge, four edges, or a shadow. Controls and pictures keep theirs. */
const cards = (page: Page, inside = "main") => page.locator(inside).evaluate((main) => {
  const clear = (color: string) => /rgba\(.*, 0\)|transparent/.test(color);
  const control = "button, a, input, select, textarea, svg, img, video, canvas, [role=dialog], .segmented, .mini-tabs, .panel-tabs, .inspector-tabs, .downloader-bar, .viewer-frame, .help-reference-frame, .count-control, [class*='thumb'], [class*='preview']";
  return [...main.querySelectorAll("*")].filter((element) => {
    const owner = element.closest(control);
    if (owner && owner !== main && main.contains(owner)) return false;
    const rect = element.getBoundingClientRect();
    if (rect.width < 120 || rect.height < 40) return false;
    const style = getComputedStyle(element);
    if (style.visibility === "hidden" || style.opacity === "0") return false;
    const edges = (["Top", "Right", "Bottom", "Left"] as const).filter((side) => parseFloat(style[`border${side}Width`]) > 0 && !clear(style[`border${side}Color`])).length;
    const painted = !clear(style.backgroundColor) || style.boxShadow !== "none";
    return edges === 4 || (painted && (edges > 0 || parseFloat(style.borderTopLeftRadius) > 0));
  }).map((element) => `${element.tagName.toLowerCase()}.${String(element.className).trim().replaceAll(/\s+/g, ".")}`);
});

test("pages group their content with space, never with a card", async ({ page }) => {
  for (const [width, height] of [[390, 844], [1024, 768], [1920, 1080]] as const) {
    await page.setViewportSize({ width, height });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#startup-screen")).toHaveCount(0);
    for (const name of PAGES) {
      await open(page, name);
      if (width > 700) await page.mouse.move(width - 2, 2);
      expect(await cards(page), `${name} at ${width}px`).toEqual([]);
      expect(await page.evaluate(() => document.documentElement.scrollWidth), `${name} scrolls sideways at ${width}px`).toBe(width);
    }
  }
});

test("windows group their content with space too", async ({ page }) => {
  for (const [width, height] of [[390, 844], [1440, 900]] as const) {
    await page.setViewportSize({ width, height });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#startup-screen")).toHaveCount(0);
    await page.getByRole("button", { name: /help/i }).locator("visible=true").first().click();
    await expect(page.locator(".help-dialog")).toBeVisible();
    expect(await cards(page, ".help-dialog .help-content"), `Help at ${width}px`).toEqual([]);
    await page.keyboard.press("Escape");

    await open(page, "Library");
    const clip = page.locator(".asset-card .asset-preview-trigger").first();
    await expect(clip.or(page.locator(".empty-state")).first()).toBeVisible();
    test.skip(await clip.count() === 0, "needs a clip in the Library");
    await clip.click();
    const dialog = page.locator(".asset-preview-dialog");
    await expect(dialog).toBeVisible();
    expect(await cards(page, ".asset-preview-dialog .asset-inspector"), `clip window at ${width}px`).toEqual([]);
    for (const part of [".video-preview-stage", ".video-preview-header"]) await expect(dialog.locator(part), `${part} at ${width}px`).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");

    const video = dialog.locator("video");
    if (width < 900 && await video.count()) await expect.poll(async () => {
      const [picture, fields] = [await video.boundingBox(), await dialog.locator(".asset-inspector").boundingBox()];
      return fields!.y - (picture!.y + picture!.height);
    }, { message: "the fields cover the video's controls" }).toBeGreaterThanOrEqual(0);

    await page.route("**/api/v1/**", (route) => route.request().method() === "GET" ? route.continue() : route.fulfill({ status: 500, json: { detail: "The star could not be saved." } }));
    await dialog.getByRole("button", { name: /^(Star|Undo star)$/ }).click();
    const alert = dialog.locator(".library-preview-action-error");
    await expect(alert).toBeVisible();
    await expect(alert).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
    await expect(alert.locator("svg")).toBeVisible();
    await page.unroute("**/api/v1/**");
  }
});

test("every sidebar button works right after a window closes", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  for (const name of ["Library", "Jobs", "Settings"]) {
    await page.getByRole("button", { name: "Open S6 Cut Help" }).click();
    await expect(page.locator(".help-dialog")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.locator(".help-dialog")).toHaveCount(0);
    await page.waitForTimeout(500);
    await page.locator("nav").getByRole("button", { name, exact: true }).click();
    await expect(page.locator("nav").getByRole("button", { name, exact: true }), `${name} opens`).toHaveAttribute("aria-current", "page");
    await page.mouse.move(1438, 2);
  }
});

test("a file's name never widens the page", async ({ page }) => {
  for (const width of [320, 390, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#startup-screen")).toHaveCount(0);
    await open(page, "Music");
    await page.getByRole("button", { name: "Background song", exact: true }).click();
    for (const name of ["2025–2026 remaster.mp3", `${"a".repeat(180)}.mp3`]) {
      await page.locator("input[type=file][accept*='mp3'], input[type=file][accept*='audio']").first().setInputFiles({ name, mimeType: "audio/mpeg", buffer: Buffer.from("ID3") });
      await expect(page.locator(".projects-page").getByText(name.slice(0, 20)).first()).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth), `${name.slice(0, 24)} at ${width}px`).toBe(width);
    }
  }
});

test("a clip's title and folder keep to their tile, whatever their length", async ({ page }) => {
  const word = "james_webb_telescope_".repeat(9);
  // Every clip and folder name the server sends becomes one long word.
  await page.route(/\/library\/(recent-clips|folders)(\?|$)/, async (route) => {
    const response = await route.fetch();
    const rename = (value: unknown, key = ""): unknown => Array.isArray(value) ? value.map((item) => rename(item, key))
      : value && typeof value === "object" ? Object.fromEntries(Object.entries(value).map(([name, item]) => [name, rename(item, name)]))
        : typeof value === "string" && /^(title|name|folderName|folderPath|folder)$/.test(key) ? word : value;
    await route.fulfill({ response, json: rename(await response.json()) });
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Projects");
  const tiles = page.locator(".recent-clip-card");
  await expect(tiles.first().or(page.getByText(/No (recent )?clips/).first()).first()).toBeVisible();
  test.skip(await tiles.count() === 0, "needs a finished clip");
  for (const width of [320, 390, 900, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await expect.poll(() => tiles.evaluateAll((all) => [
      document.documentElement.scrollWidth - innerWidth,
      // The facts under a title wrap whole, with no dot left at the end of a line.
      ...all.map((tile) => (tile.querySelector(".recent-clip-facts") as HTMLElement).innerText.trim().endsWith("·") ? 1 : 0),
      ...all.map((tile) => Math.max(...[...tile.querySelectorAll(".recent-clip-content > *")].map((part) => Math.round(part.getBoundingClientRect().right - tile.getBoundingClientRect().right)))),
    ].filter((over) => over > 0)), { message: `past the tile at ${width}px` }).toEqual([]);
  }
});

test("the space between parts grows with the page, and each step stays bigger than the last", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  const gaps: { field: number; group: number; section: number; column: number }[] = [];
  for (const width of [390, 1024, 1440, 1920]) {
    await page.setViewportSize({ width, height: 900 });
    gaps.push(await page.locator(".app-shell").evaluate((shell) => {
      const probe = document.createElement("div");
      shell.append(probe);
      const read = (name: string) => { probe.style.width = `var(${name})`; return probe.getBoundingClientRect().width; };
      const values = { field: read("--gap-field"), group: read("--gap-group"), section: read("--gap-section"), column: read("--gap-column") };
      probe.remove();
      return values;
    }));
  }
  for (const gap of gaps) {
    expect(gap.group).toBeGreaterThanOrEqual(gap.field * 1.5);
    expect(gap.section).toBeGreaterThanOrEqual(gap.group * 1.5);
  }
  for (const name of ["group", "section", "column"] as const) {
    expect(gaps.at(-1)![name], `--gap-${name} ignores the page width`).toBeGreaterThan(gaps[0][name]);
    for (let index = 1; index < gaps.length; index += 1) expect(gaps[index][name]).toBeGreaterThanOrEqual(gaps[index - 1][name]);
  }
});

test("a running download lights the page without widening it", async ({ page }) => {
  const now = new Date().toISOString();
  await page.route("**/video-downloads**", (route) => route.fulfill({ json: [{
    id: "a".repeat(32), url: "https://www.youtube.com/watch?v=fTVN19h4nMg", state: "active", phase: "downloading", percent: 46,
    downloadedBytes: 48_000_000, totalBytes: 104_000_000, message: "Downloading video", title: "A running download",
    thumbnailUrl: "/projects-wallpaper.jpg", createdAt: now, updatedAt: now,
  }] }));
  for (const [width, height] of [[390, 844], [768, 1024], [1440, 900]] as const) {
    await page.setViewportSize({ width, height });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#startup-screen")).toHaveCount(0);
    await open(page, "Downloader");
    await expect(page.locator(".downloader-row.is-live .downloader-glow")).toBeAttached();
    const moved = await page.evaluate(() => { const scroller = document.scrollingElement!; scroller.scrollLeft = 200; return scroller.scrollLeft; });
    expect(moved, `the page scrolls sideways at ${width}px`).toBe(0);
  }
});

test("messages are a mark and words on the page, never a band", async ({ page, context }) => {
  const open = async (selector: string) => {
    const message = page.locator(selector);
    await expect(message).toBeVisible({ timeout: 40_000 });
    await expect(message, selector).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
    await expect(message, selector).toHaveCSS("box-shadow", "none");
    await expect(message, selector).toHaveCSS("border-top-width", "0px");
    return (await message.locator("svg").first().boundingBox())!.x;
  };
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await page.mouse.move(1438, 2);
  const edge = (await page.locator(".topbar-context > strong").boundingBox())!.x;

  await context.setOffline(true);
  expect(await open(".pwa-status-offline"), "the mark starts on the page's edge").toBeCloseTo(edge, 0);
  await context.setOffline(false);
  await open(".pwa-status-online");

  await page.route("**/api/v1/health", (route) => route.fulfill({ status: 503, json: { detail: "Engine unavailable" } }));
  expect(await open(".global-alert"), "the mark starts on the page's edge").toBeCloseTo(edge, 0);
});

test("a failed Workspace action says so on the page, never on a band", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Jobs");
  const ready = page.locator("[data-job-id]").filter({ hasText: /ready|complete/i }).getByRole("button", { name: "Open", exact: true });
  test.skip(await ready.count() === 0, "needs a finished project");
  await ready.last().click();
  const include = page.locator(".clip-tile input[type=checkbox]").first();
  await expect(include).toBeVisible();
  await page.route("**/api/v1/**", (route) => route.request().method() === "GET" ? route.continue() : route.fulfill({ status: 500, json: { detail: "The clip selection could not be saved." } }));
  await include.click();
  const alert = page.locator(".workspace-alert");
  await expect(alert).toBeVisible();
  await expect(alert).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
  const [mark, title] = [await alert.locator("svg").boundingBox(), await page.locator(".workspace-page h1").boundingBox()];
  expect(mark!.x, "the mark starts on the page's edge").toBeCloseTo(title!.x, 0);
});

const past = new Date(Date.now() - 300_000).toISOString();
const unfinished = { steps: [], clips: [], downloadProgress: null, updatedAt: past };
const MESSAGES: [string, string, object | null][] = [
  ["a failed project", ".failure-strip", { ...unfinished, state: "failed", stage: "failed", stageLabel: "Render failed", error: `FFmpeg could not read /data/${"a".repeat(90)}.mp4. Import the source again.` }],
  ["a stalled project", ".stalled-callout", { ...unfinished, state: "active", processingMode: "smart", stage: "hook_text", stageLabel: "Writing hook text", progress: 38 }],
  ["a stopped import", ".warning-strip", { ...unfinished, state: "cancelled_kept", stage: "cancelled", stageLabel: "Stopped", canRetryImport: true }],
  ["an app update", ".pwa-status-update", null],
];
for (const [name, selector, job] of MESSAGES) test(`${name} keeps its words and actions beside its mark`, async ({ page }) => {
  if (job) {
    await page.route("**/jobs/*/events", (route) => route.abort());
    await page.route(/\/api\/v1\/jobs(\/[^/?]+)?(\?.*)?$/, async (route) => {
      if (route.request().method() !== "GET") return route.abort();
      const response = await route.fetch();
      const fake = (item: { state?: string }) => item?.state === "complete" ? { ...item, ...job } : item;
      const json = await response.json();
      // The list keeps only the projects this test dresses up, so the one it opens is never a real failure.
      await route.fulfill({ response, json: Array.isArray(json) ? json.filter((item: { state?: string }) => item.state === "complete").map(fake) : fake(json) });
    });
  }
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  if (job) {
    await open(page, "Jobs");
    const row = page.locator("[data-job-id]").getByRole("button", { name: "Open", exact: true });
    test.skip(await row.count() === 0, "needs a project");
    await row.last().click();
  } else await page.evaluate(() => window.dispatchEvent(new CustomEvent("s6-cut:pwa-update-ready", { detail: { waiting: { postMessage() {} } } })));
  const message = page.locator(selector);
  await expect(message).toBeVisible();
  // With no clip to show, the place where it goes is not boxed in either.
  if (job && await page.locator(".viewer-placeholder").count()) await expect(page.locator(".viewer-placeholder")).toHaveCSS("background-image", "none");
  for (const width of [320, 600, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    const starts = () => message.evaluate((element) => {
      const mark = element.querySelector("svg")!.getBoundingClientRect();
      const first = element.querySelector(".message-text")!;
      const line = (first.querySelector("strong") ?? first).getClientRects()[0];
      return {
        left: Math.min(...[...element.querySelectorAll(".message-text, button")].map((part) => Math.round(part.getBoundingClientRect().left - mark.left))),
        onFirstLine: mark.top >= line.top - 2 && mark.bottom <= line.top + 24,
        page: document.documentElement.scrollWidth - innerWidth,
      };
    });
    await expect.poll(starts, { message: `${width}px` }).toEqual({ left: 28, onFirstLine: true, page: 0 });
  }
});

test("a page that cannot load its content says so beside a mark, with a whole button", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Jobs");
  const row = page.locator("[data-job-id]").getByRole("button", { name: "Open", exact: true });
  test.skip(await row.count() === 0, "needs a project");
  await row.last().click();
  await expect(page.locator(".clip-tile").first()).toBeVisible();
  await page.route(/\/api\/v1\/(library|jobs)\/.*|\/api\/v1\/library/, (route) => route.request().resourceType() === "image" ? route.continue() : route.fulfill({ status: 500, json: { detail: `Could not read /data/${"library-".repeat(12)}.json` } }));
  // The source panel only has a place from 1181px up.
  await page.setViewportSize({ width: 1181, height: 900 });
  await page.locator(".panel-tabs").getByText("Media", { exact: true }).click();
  await check(".source-error", [1181, 1440]);
  await open(page, "Library");
  await check(".library-page .library-error", [320, 390, 1440]);
  await open(page, "Projects");
  await check(".projects-page .library-error", [320, 390, 1440]);

  async function check(selector: string, widths: number[]) {
    const message = page.locator(selector);
    for (const width of widths) {
      await page.setViewportSize({ width, height: 900 });
      await expect(message, `${selector} at ${width}px`).toBeVisible({ timeout: 20_000 });
      await expect.poll(() => message.evaluate((element) => {
        const [mark, words, action] = ["svg", ".message-text", ".button"].map((part) => element.querySelector(part)!.getBoundingClientRect());
        const button = element.querySelector(".button")!;
        return { words: Math.round(words.left - mark.left), near: action.left - words.right <= 24, whole: button.scrollWidth <= button.clientWidth, page: document.documentElement.scrollWidth - innerWidth };
      }), { message: `${selector} at ${width}px` }).toEqual({ words: 28, near: true, whole: true, page: 0 });
    }
  }
});

test("a page-level error stands clear of the first section below it", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await page.route(/\/api\/v1\/(library|profiles|provider|openrouter|settings)/, (route) => route.request().resourceType() === "image" ? route.continue() : route.fulfill({ status: 500, json: { detail: `Could not read /data/${"a".repeat(110)}.json` } }));
  for (const [name, selector] of [["Settings", ".settings-page > :is(.message, .form-error)"], ["Library", ".library-page > .message"]]) {
    await open(page, name);
    for (const width of [390, 1440]) {
      await page.setViewportSize({ width, height: 900 });
      await expect(page.locator(selector), `${name} at ${width}px`).toBeVisible({ timeout: 20_000 });
      const gaps = await page.locator(selector).evaluate((element) => {
        const [above, own, below] = [element.previousElementSibling!, element, element.nextElementSibling!].map((part) => part.getBoundingClientRect());
        return [own.top - above.bottom, below.top - own.bottom].map(Math.round);
      });
      expect(gaps[1], `${name} at ${width}px: gap to the section below`).toBeGreaterThanOrEqual(28);
      expect(gaps[1], `${name} at ${width}px: the same gap above and below`).toBe(gaps[0]);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth), `${name} at ${width}px: a long path scrolls the page sideways`).toBe(0);
    }
  }
});

test("a project that is still loading stands on the page, not on cards", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Jobs");
  const row = page.locator("[data-job-id]").getByRole("button", { name: "Open", exact: true });
  test.skip(await row.count() === 0, "needs a project");
  await page.evaluate(() => { const seen = window as unknown as { loadingFills?: string[] }; new MutationObserver(() => {
    const tile = document.querySelector(".skeleton-tile");
    if (!tile || seen.loadingFills) return;
    const edge = document.querySelector(".board-header")!.getBoundingClientRect().left;
    seen.loadingFills = [getComputedStyle(tile).backgroundColor, String(Math.round(tile.querySelector("span")!.getBoundingClientRect().left - edge))];
  }).observe(document.body, { childList: true, subtree: true }); });
  await row.last().click();
  await expect(page.locator(".clip-tile").first()).toBeVisible();
  const seen = await page.evaluate(() => (window as unknown as { loadingFills?: string[] }).loadingFills);
  test.skip(!seen, "the project loaded before a placeholder was drawn");
  expect(seen).toEqual(["rgba(0, 0, 0, 0)", "0"]);
});

for (const credit of [null, "@creator"]) test(`opening a project ${credit ? "with a creator credit " : ""}moves nothing down once its details arrive`, async ({ page }) => {
  // Answers slow enough that the page is always drawn before the project is here.
  await page.route(/\/api\/v1\/jobs\/[^/?]+(\/events)?$/, async (route) => { await new Promise((resolve) => setTimeout(resolve, 700)); await route.continue(); });
  // The credit has to be in every answer, or the page rightly changes when the two disagree.
  if (credit) await page.route(/\/api\/v1\/jobs(\/[^/?]+(\/events)?)?$/, async (route) => {
    const url = route.request().url();
    if (url.endsWith("/events")) return; // Left unanswered: the details come from the job itself.
    const response = await route.fetch();
    const body = (await response.text()).replace(/"creatorCredit":\s*null/g, `"creatorCredit":"${credit}"`);
    if (!url.endsWith("/jobs")) await new Promise((resolve) => setTimeout(resolve, 700));
    await route.fulfill({ response, body });
  });
  for (const width of [390, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#startup-screen")).toHaveCount(0);
    await open(page, "Jobs");
    const row = page.locator("[data-job-id]").getByRole("button", { name: "Open", exact: true });
    test.skip(await row.count() === 0, "needs a project");
    await row.last().click();
    const loading = page.getByText("Loading project…");
    await expect(loading).toBeVisible();
    const top = () => page.evaluate(() => [".workspace-grid", ".viewer-stage"].map((part) => Math.round(document.querySelector(part)!.getBoundingClientRect().top + scrollY)));
    const before = await top();
    await expect(page.locator(".clip-tile").first()).toBeVisible();
    await expect(loading).toHaveCount(0);
    if (credit) await expect(page.locator(".viewer-credit")).toHaveText(credit);
    expect(await top(), `at ${width}px`).toEqual(before);
  }
});

for (const [state, clipState] of [["active", "queued"], ["active", "complete"], ["failed", "failed"]]) test(`opening a project that is ${state} with its first clip ${clipState} moves nothing down once its details arrive`, async ({ page }) => {
  const at = "2026-01-01T00:00:00Z";
  const score = { hook: 80, coherence: 70, ending: 60, energy: 50, practicalValue: 40, visualPotential: 30, completeness: 90, penalties: 0, llmContribution: null, total: 72, explanation: "Opens on a clear line and ends on a finished thought." };
  await page.route(/\/api\/v1\/jobs(\/[^/?]+(\/events)?)?$/, async (route) => {
    const url = route.request().url();
    if (url.endsWith("/events")) return; // Left unanswered: the details come from the job itself.
    const response = await route.fetch();
    const change = (job: { clips: object[] }) => ({ ...job, state, stageLabel: "Rendering clips", progress: 60, error: state === "failed" ? "The render stopped before it finished." : null,
      clips: job.clips.map((clip, index) => ({ ...clip, score, state: index ? "queued" : clipState })),
      steps: [{ id: "source", label: "Source received", status: "complete", startedAt: at, completedAt: at }, { id: "render", label: "Clips rendered", status: state, startedAt: at, completedAt: state === "failed" ? at : null }] });
    const body = await response.json();
    if (!url.endsWith("/jobs")) await new Promise((resolve) => setTimeout(resolve, 700));
    await route.fulfill({ response, json: Array.isArray(body) ? body.map(change) : change(body) });
  });
  for (const width of [320, 390, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#startup-screen")).toHaveCount(0);
    await open(page, "Jobs");
    const row = page.locator("[data-job-id]").getByRole("button", { name: "Open", exact: true });
    test.skip(await row.count() === 0, "needs a project");
    await row.last().click();
    await expect(page.locator(".workspace-grid[aria-busy]")).toBeVisible();
    const top = () => page.evaluate(() => [".workspace-grid", ".viewer-stage", ".board-panel"].map((part) => Math.round(document.querySelector(part)!.getBoundingClientRect().top + scrollY)));
    const before = await top();
    await expect(page.locator(".clip-tile").first()).toBeVisible();
    await expect(page.locator(".workspace-grid[aria-busy]")).toHaveCount(0);
    expect(await top(), `at ${width}px`).toEqual(before);
  }
});

test("the viewer's controls stay in their own column at every width", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Jobs");
  const ready = page.locator("[data-job-id]").filter({ hasText: /ready|complete/i }).getByRole("button", { name: "Open", exact: true });
  test.skip(await ready.count() === 0, "needs a finished project");
  await ready.last().click();
  await expect(page.locator(".viewer-toolbar")).toBeVisible();
  // The columns are narrowest just after each one is added: 821px and 1181px.
  for (const width of [320, 390, 821, 860, 1024, 1181, 1240, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await expect.poll(() => page.locator(".viewer-panel").evaluate((panel) => {
      const edge = panel.getBoundingClientRect().right + 1;
      const stops = [...panel.querySelectorAll(".viewer-toolbar button")].map((stop) => stop.getBoundingClientRect());
      if (stops.some((stop, index) => index > 0 && stop.top < stops[index - 1].top - 4)) return ["Tab goes back up"];
      return [...panel.querySelectorAll(".viewer-toolbar *, .transport *")].filter((part) => part.getBoundingClientRect().right > edge)
        .map((part) => part.getAttribute("aria-label") ?? part.textContent);
    }), { message: `past the column at ${width}px` }).toEqual([]);
  }
});

test("the Editor's timeline reaches the page's edge and stands apart from the source picker", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Shorts Editor");
  await page.getByRole("button", { name: /^Clips & assistant/ }).click();
  const clip = page.locator(".clip-select-button").last();
  await expect(clip.or(page.getByText("No clips yet", { exact: false })).first()).toBeVisible();
  test.skip(await clip.count() === 0, "needs a finished clip");
  await clip.click();
  await expect(page.locator(".shorts-track-list")).toBeVisible();
  const toggle = page.locator("[data-property-toggle]");
  for (const shown of ["Hide properties", "Show properties"]) {
    if (await toggle.getAttribute("aria-label") !== shown) await toggle.click();
    for (const width of [390, 900, 1440]) {
      await page.setViewportSize({ width, height: 900 });
      await expect.poll(() => page.evaluate(() => {
        const box = (selector: string) => document.querySelector(selector)!.getBoundingClientRect();
        return {
          edge: Math.round(box(".shorts-editor-panel").right - box(".shorts-track-list").right),
          apart: box(".shorts-source-switcher").top - box(".shorts-track-list").bottom >= 24,
        };
      }), { message: `${shown} at ${width}px` }).toEqual({ edge: 0, apart: true });
    }
  }
});

test("a long project status is read in full, in the Editor and in the Workspace, and the batch line sits with its project", async ({ page }) => {
  // The longest fixed label the engine writes.
  const label = "Previous output retained; caption rerender failed";
  await page.route("**/jobs/*/events", (route) => route.abort());
  await page.route(/\/api\/v1\/(jobs|projects)(\/[^/?]+)?(\?.*)?$/, async (route) => {
    if (route.request().method() !== "GET") return route.abort();
    const response = await route.fetch();
    const dress = (item: object) => ({ ...item, batchMode: "high_volume", capExplanation: "Limited by the length of the source.", ...("stageLabel" in item ? { stageLabel: label } : {}) });
    const json = await response.json();
    await route.fulfill({ response, json: Array.isArray(json) ? json.map(dress) : dress(json) });
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Jobs");
  const ready = page.locator("[data-job-id]").filter({ hasText: label }).getByRole("button", { name: "Open", exact: true });
  test.skip(await ready.count() === 0, "needs a finished project");
  await ready.last().click();
  const whole = async (selector: string, width: number) => expect.poll(() => page.locator(selector).filter({ hasText: label }).evaluate((status) => {
    const words = document.createRange();
    words.selectNodeContents(status.lastElementChild!);
    const mark = status.querySelector("svg")!.getBoundingClientRect();
    const line = words.getClientRects()[0];
    return { past: Math.max(0, Math.round(words.getBoundingClientRect().right - (innerWidth - 12))), level: Math.abs((mark.top + mark.bottom - line.top - line.bottom) / 2) <= 2 };
  }), { message: `${selector} at ${width}px` }).toEqual({ past: 0, level: true });
  for (const width of [320, 390, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await whole(".workspace-controls > .status", width);
    await expect.poll(() => page.evaluate(() => {
      const box = (selector: string) => document.querySelector(selector)!.getBoundingClientRect();
      const line = box(".batch-summary");
      const above = line.top - box(".workspace-commandbar").bottom;
      return above >= 8 && above < document.querySelector(".batch-summary")!.nextElementSibling!.getBoundingClientRect().top - line.bottom;
    }), { message: `the batch line at ${width}px` }).toBe(true);
  }
  // However long the status, the project's name keeps its share of the row.
  await page.setViewportSize({ width: 900, height: 900 });
  await expect.poll(() => page.locator(".workspace-commandbar").evaluate((bar) => parseFloat(getComputedStyle(bar).gridTemplateColumns) / bar.clientWidth)).toBeGreaterThan(0.35);
  await open(page, "Shorts Editor");
  await page.getByRole("button", { name: /^Clips & assistant/ }).click();
  await page.locator(".clip-select-button").last().click();
  await expect(page.locator(".shorts-track-list")).toBeVisible();
  for (const width of [320, 390, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await whole(".shorts-editor-panel > .workspace-panel-heading > .status", width);
    // The sliders under the picture start and end on the page's column.
    expect(await page.evaluate(() => [...document.querySelectorAll(".shorts-bottom-controls input[type=range]")].map((slider) => getComputedStyle(slider).marginInline))).toEqual(["0px", "0px"]);
  }
});

test("a focus ring is never cut off by the part that holds its control", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  const cut = () => page.evaluate(() => {
    const found: string[] = [];
    let measured = 0;
    for (const control of document.querySelectorAll<HTMLElement>("main :is(a[href], button, input, select, summary, [tabindex='0'])")) {
      if (!control.checkVisibility({ visibilityProperty: true, contentVisibilityAuto: true })) continue;
      control.focus({ preventScroll: true, focusVisible: true } as FocusOptions);
      const style = getComputedStyle(control);
      const reach = parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset);
      if (document.activeElement !== control || style.outlineStyle === "none") continue;
      measured += 1;
      const box = control.getBoundingClientRect();
      const name = control.getAttribute("aria-label") ?? control.textContent ?? control.tagName;
      // A ring drawn inside must not run through the control's own words.
      const inner = Math.max(0, -parseFloat(style.outlineOffset));
      const words = document.createTreeWalker(control, NodeFilter.SHOW_TEXT);
      while (inner && words.nextNode()) {
        const range = document.createRange();
        range.selectNodeContents(words.currentNode);
        const line = range.getBoundingClientRect();
        if (line.width && (line.left < box.left + inner - 0.6 || line.right > box.right - inner + 0.6)) { found.push(`${name} has its ring through its words`); break; }
      }
      if (reach <= 0) continue;
      for (let part = control.parentElement; part && part.tagName !== "MAIN"; part = part.parentElement) {
        const clip = getComputedStyle(part);
        if (clip.overflowX === "visible") continue;
        const edge = part.getBoundingClientRect();
        const room = clip.overflowX === "clip" ? parseFloat(clip.overflowClipMargin) || 0 : 0;
        if ((box.left >= edge.left - 1 && box.left - reach < edge.left - room - 0.6) || (box.right <= edge.right + 1 && box.right + reach > edge.right + room + 0.6)) found.push(`${name} in .${part.className}`);
      }
    }
    return measured > 5 ? found : [`only ${measured} controls measured`];
  });
  await expect(page.locator(".count-control").first()).toBeVisible();
  expect(await cut(), "Projects").toEqual([]);
  await open(page, "Library");
  expect(await cut(), "Library").toEqual([]);
  await open(page, "Jobs");
  const row = page.locator("[data-job-id]").getByRole("button", { name: "Open", exact: true });
  if (await row.count()) {
    await row.last().click();
    await expect(page.locator(".workspace-grid:not([aria-busy])")).toBeVisible();
    expect(await cut(), "Workspace").toEqual([]);
  }
  await open(page, "Shorts Editor");
  // On the narrowest phone a short status still fits beside its heading.
  await page.setViewportSize({ width: 320, height: 844 });
  await expect.poll(() => page.locator(".shorts-editor-panel > .workspace-panel-heading").evaluate((heading) => heading.getBoundingClientRect().height)).toBeLessThanOrEqual(33);
  await page.locator(".shorts-editor-panel input[type=file]").first().setInputFiles({ name: "clip.mp4", mimeType: "video/mp4", buffer: readFileSync("tests/fixtures/youtube-credit-known.mp4") });
  await expect(page.locator(".shorts-track-list")).toBeVisible();
  for (const width of [390, 900, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    expect(await cut(), `the Editor at ${width}px`).toEqual([]);
  }
});

test("the recording is a line of film, and only the list below it scrolls", async ({ page }) => {
  let cuts = [[0, 8], [300, 480]];
  let states = ["complete"];
  await page.route("**/jobs/*/events", (route) => route.abort());
  await page.route(/\/api\/v1\/jobs(\/[^/?]+)?(\?.*)?$/, async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const response = await route.fetch();
    const dress = (job: { clips: object[]; steps: { id: string }[] }) => job.clips.length ? { ...job, ...(states.length > 1 ? { state: "active", steps: job.steps.filter((step) => step.id !== "ready") } : {}), sourceDurationSeconds: 1200, clips: cuts.map(([start, end], index) => ({ ...job.clips[index % job.clips.length], id: `cut-${index}`, index: index + 1, state: states[index % states.length], start, end, duration: end - start, openingLine: `What the speaker says first in cut number ${index + 1} of this recording` })) } : job;
    const json = await response.json();
    await route.fulfill({ response, json: Array.isArray(json) ? json.map(dress) : dress(json) });
  });
  const show = async () => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await open(page, "Jobs");
    await page.locator("[data-job-id]").getByRole("button", { name: "Open", exact: true }).last().click();
    await expect(page.locator(".source-strip-cut").nth(cuts.length - 1)).toBeAttached();
  };
  // Tall enough to hold the whole column.
  await page.setViewportSize({ width: 1440, height: 1200 });
  await show();
  const widths = (part: string) => page.locator(part).evaluateAll((parts) => parts.map((item) => Math.round(item.getBoundingClientRect().width)));
  const line = await page.locator(".source-strip-line").evaluate((item) => item.getBoundingClientRect().width);
  // Eight seconds are 2px of line, but the picture above them is a whole 9:16 still.
  expect((await widths(".source-strip-cut"))[0]).toBe(54);
  expect((await widths(".source-strip-span"))[1]).toBe(Math.round(line * 0.15));
  // Nothing in the column is a filled block any more.
  expect(await page.locator(".source-strip, .source-strip-line, .source-strip-scroll").evaluateAll((parts) => parts.map((part) => getComputedStyle(part).backgroundColor))).toEqual(Array(3).fill("rgba(0, 0, 0, 0)"));

  // Cuts that share footage, start together or sit at the very end each keep a whole picture of their own.
  cuts = [[20, 65], [52, 97], [600, 630], [600, 630], [1150, 1190]];
  await show();
  const boxes = await page.locator(".source-strip-cut").evaluateAll((parts) => parts.map((part) => part.getBoundingClientRect()).map(({ left, right, width }) => ({ left, right, width })));
  boxes.forEach((box, index) => {
    expect(box.width).toBeGreaterThan(45);
    if (index) expect(box.left).toBeGreaterThan(boxes[index - 1].right);
  });

  // A cut chosen by hand stays chosen while the job goes on, finished or not.
  states = ["complete", "rendering", "failed", "queued", "queued"];
  await show();
  await page.locator(".source-strip-list button").nth(2).click();
  await page.waitForResponse(/\/api\/v1\/jobs\//);
  await page.waitForResponse(/\/api\/v1\/jobs\//);
  await expect(page.locator(".source-strip-list button").nth(2)).toHaveAttribute("aria-pressed", "true");
  states = ["complete"];

  for (const count of [11, 90]) {
    cuts = Array.from({ length: count }, (_, index) => [index * 13, index * 13 + 10]);
    await show();
    const room = () => page.locator(".source-content").evaluate((box) => box.scrollHeight - box.clientHeight);
    expect(await room(), `${count} cuts stay inside their column`).toBe(0);
    const before = await page.locator(".source-strip-line").boundingBox();
    // Choosing the last cut on the line brings its row into view and leaves the line where it was.
    const box = (await page.locator(".source-strip-cut").last().boundingBox())!;
    await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
    const chosen = page.locator(".source-strip-list button[aria-pressed=true]");
    await expect(chosen).toContainText(`cut number ${count} of`);
    await expect(chosen).toBeInViewport({ ratio: 1 });
    expect(await page.locator(".source-strip-line").boundingBox()).toEqual(before);
    // The keyboard keeps its place however far the list is scrolled.
    const rows = page.locator(".source-strip-list button");
    await rows.first().focus();
    for (let press = 0; press < 6; press += 1) await page.keyboard.press("PageDown");
    await expect(rows.first()).toBeFocused();
    await rows.last().focus();
    await page.keyboard.press("Tab");
    await page.keyboard.press("Shift+Tab");
    await expect(rows.last()).toBeFocused();
  }
});

test("an older script project lists its source as text, not as cards", async ({ page }) => {
  const beats = [1, 2, 3].map((index) => ({ id: `beat-${index}`, start: index * 4, end: index * 4 + 4, charStart: 0, charEnd: 9, text: `The telescope sits where the pull of the Sun and the Earth balance, part ${index}.`, concept: index === 2 ? `The telescope reaches its orbit and looks back at ${"Earth".repeat(12)} before the first long observation` : `Balance ${index}`, source: "generated", confidence: 0.8, matchReason: "No library match" }));
  await page.route("**/jobs/*/events", (route) => route.abort());
  await page.route(/\/api\/v1\/(jobs|projects)(\/[^/?]+)?(\?.*)?$/, async (route) => {
    if (route.request().method() !== "GET") return route.abort();
    const response = await route.fetch();
    const dress = (item: object) => ({ ...item, mode: "script", ...("stageLabel" in item ? { beats } : {}) });
    const json = await response.json();
    await route.fulfill({ response, json: Array.isArray(json) ? json.map(dress) : dress(json) });
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Jobs");
  const row = page.locator("[data-job-id]").getByRole("button", { name: "Open", exact: true });
  test.skip(await row.count() === 0, "needs a project");
  await row.last().click();
  // The source panel only has a place from 1181px up.
  await page.setViewportSize({ width: 1280, height: 720 });
  const list = page.locator(".beat-source-list");
  await expect(list.getByRole("listitem")).toHaveCount(3);
  await expect(list.getByRole("button")).toHaveCount(0);
  expect(await cards(page)).toEqual([]);
  const [board, heading] = [await page.locator(".beat-tile").first().boundingBox(), await page.locator(".board-header strong").boundingBox()];
  expect(board!.x, "the timeline starts under its heading").toBeCloseTo(heading!.x, 0);
  // Space tells one part from the next: more between two than inside one.
  const spaces = await page.locator(".beat-tile").evaluateAll(([first, second]) => {
    const [picture, words] = [...first.children].map((part) => part.getBoundingClientRect());
    return { inside: words.left - picture.right, between: second.getBoundingClientRect().left - words.right };
  });
  expect(spaces.between, `${spaces.inside}px inside a part`).toBeGreaterThanOrEqual(spaces.inside * 2);
  // The row scrolls when it is full and is a Tab stop then, so its ring needs room beside the first picture.
  expect(await page.locator(".beat-board").evaluate((row) => row.querySelector(".beat-visual")!.getBoundingClientRect().left - row.getBoundingClientRect().left)).toBeGreaterThanOrEqual(4);
  // Beats share the width of the page, and a long title moves neither its neighbours' status nor its picture.
  for (const width of [320, 1440, 1920]) {
    await page.setViewportSize({ width, height: 900 });
    const beatsAt = await page.locator(".beat-tile").evaluateAll((tiles) => tiles.map((tile) => {
      const [picture, , status] = [...tile.children].map((part) => part.getBoundingClientRect());
      const { left, right } = tile.getBoundingClientRect();
      return { wide: right - left, picture: picture.height, gap: status.top - Math.max(picture.bottom, tile.children[1].lastElementChild!.getBoundingClientRect().bottom), past: tile.children[1].scrollWidth - tile.children[1].clientWidth };
    }));
    for (const beat of beatsAt) {
      expect(beat.picture, `picture at ${width}px`).toBe(74);
      expect(beat.gap, `status at ${width}px`).toBeLessThanOrEqual(16);
      expect(beat.past, `words at ${width}px`).toBe(0);
    }
    if (width === 1920) expect(beatsAt[0].wide, "wider on a wide page").toBeGreaterThan(400);
  }
});

test("a long file name stays clear of the source picker, and the properties button follows the Editor's tools", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Shorts Editor");
  await page.locator(".shorts-editor-panel input[type=file]").first().setInputFiles({ name: `${"james_webb_telescope_".repeat(9)}.mp4`, mimeType: "video/mp4", buffer: readFileSync("tests/fixtures/youtube-credit-known.mp4") });
  const status = page.locator(".shorts-editor-panel > .shorts-inline-status");
  await expect(status).toContainText("Loaded local video");
  const toggle = page.locator("[data-property-toggle]");
  for (const width of [390, 700, 1101, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    // A pointer left where the sidebar now is would open it over the tools.
    await page.mouse.move(width - 5, 5);
    await expect.poll(() => status.evaluate((line) => {
      const box = line.getBoundingClientRect();
      const panel = line.parentElement!.getBoundingClientRect();
      const picker = document.querySelector(".shorts-source-switcher")!.getBoundingClientRect();
      const parts = [...line.children].map((part) => part.getBoundingClientRect());
      return {
        inside: parts.every((part) => part.left >= panel.left - 1 && part.right <= panel.right + 1) && line.scrollWidth <= line.clientWidth + 1,
        clear: box.top >= picker.bottom - 1 || parts.every((part) => part.left >= picker.right),
      };
    }), { message: `the file name at ${width}px` }).toEqual({ inside: true, clear: true });

    // Shut, the button is drawn on the tools' row and is the next stop after them; pressing it keeps focus on it.
    await page.getByRole("tab", { name: "Media", exact: true }).click();
    await expect(toggle).toHaveAttribute("aria-label", "Hide properties");
    await toggle.focus();
    await page.keyboard.press("Enter");
    await expect(toggle).toHaveAttribute("aria-label", "Show properties");
    await expect(toggle).toBeFocused();
    const rows = await page.evaluate(() => [".shorts-tool-rail button", "[data-property-toggle]"].map((selector) => { const box = document.querySelector(selector)!.getBoundingClientRect(); return (box.top + box.bottom) / 2; }));
    expect(Math.abs(rows[0] - rows[1]), `rows apart at ${width}px`).toBeLessThanOrEqual(1);
    await page.keyboard.press("Shift+Tab");
    await expect(page.getByRole("tab", { name: "Text", exact: true })).toBeFocused();
    await page.keyboard.press("Tab");
    await page.keyboard.press("Enter");
    await expect(toggle).toBeFocused();
    await expect(page.locator(".shorts-property-inspector")).toBeInViewport({ ratio: 1 });
    // On narrow screens the fixed tab bar covers the foot of the window: open them again with the tools just above it.
    if (width <= 700) {
      await page.keyboard.press("Enter");
      await page.evaluate(() => {
        const bar = document.querySelector(".app-rail")!.getBoundingClientRect();
        scrollBy({ top: document.querySelector(".shorts-tool-rail")!.getBoundingClientRect().bottom - bar.top + 4, behavior: "instant" });
      });
      await toggle.click();
      await expect.poll(() => page.evaluate(() => document.querySelector(".app-rail")!.getBoundingClientRect().top - document.querySelector(".shorts-property-inspector")!.getBoundingClientRect().bottom), { message: `room above the tab bar at ${width}px` }).toBeGreaterThanOrEqual(0);
    }

    // Tab reads the Editor as it is drawn: in one column the picture's own controls come first.
    expect(await page.evaluate(() => [...document.querySelectorAll(".shorts-tool-rail, .shorts-tool-pane, .shorts-property-inspector, .video-editing-stage .shorts-collapsible-panel, .shorts-bottom-controls, .shorts-track-list")].map((part) => part.classList.item(part.classList.length - 1)))).toEqual(width <= 700
      ? ["shorts-bottom-controls", "shorts-track-list", "shorts-tool-rail", "shorts-tool-pane", "shorts-property-inspector", "shorts-collapsible-panel"]
      : ["shorts-tool-rail", "shorts-tool-pane", "shorts-property-inspector", "shorts-collapsible-panel", "shorts-bottom-controls", "shorts-track-list"]);
    const firstField = () => page.evaluate(() => document.querySelector(".shorts-property-inspector label")!.getBoundingClientRect().top - document.querySelector(".shorts-property-inspector")!.getBoundingClientRect().top);
    const video = await firstField();

    // Tools without properties have no button to show them.
    for (const tool of ["Filters", "Text"]) {
      await page.getByRole("tab", { name: tool, exact: true }).click();
      await expect(toggle).toHaveCount(0);
    }
    // Text properties start where Video's do.
    await page.getByRole("button", { name: "Add text overlay" }).click();
    await expect(page.getByRole("region", { name: "Text properties" })).toBeVisible();
    expect(await firstField(), `first Text field at ${width}px`).toBeCloseTo(video, 0);
    await page.getByRole("button", { name: /^Delete text overlay/ }).click();
  }
});

test("a preview that cannot play says so in full, whatever the length of its title", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Library");
  const trigger = page.locator(".asset-card").filter({ has: page.locator(".asset-preview-trigger") }).locator(".asset-preview-trigger").first();
  await expect(trigger.or(page.getByRole("heading", { name: /No (media|assets)/ })).first()).toBeVisible();
  test.skip(await trigger.count() === 0, "needs a video in the Library");
  await trigger.click();
  const dialog = page.getByRole("dialog");
  await dialog.locator("video").evaluate((video: HTMLVideoElement) => { video.play = () => Promise.reject(new Error("blocked")); });
  const heading = dialog.getByRole("heading").first();
  await expect(heading).toHaveAttribute("title", await heading.innerText());
  await dialog.getByRole("button", { name: "Play video" }).click();
  await heading.evaluate((title) => { title.textContent = "What are Lagrange points and why does the telescope sit there? ".repeat(5); });
  for (const [width, height] of [[320, 568], [1024, 600], [1440, 900]]) {
    await page.setViewportSize({ width, height });
    await expect(dialog.locator(".video-preview-error"), `at ${width}x${height}`).toBeInViewport({ ratio: 1 });
    // What the three lines cannot show scrolls, and the keyboard can reach it.
    if (await heading.evaluate((title) => title.scrollHeight > title.clientHeight + 1)) {
      await dialog.getByRole("button", { name: "Close video preview" }).focus();
      await page.keyboard.press("Shift+Tab");
      await expect(heading).toBeFocused();
      await page.keyboard.press("End");
      await expect.poll(() => heading.evaluate((title) => Math.round(title.scrollHeight - title.clientHeight - title.scrollTop))).toBeLessThanOrEqual(1);
    } else expect(width, "a long title scrolls on a narrow screen").toBeGreaterThan(320);
    expect(await dialog.evaluate((box) => box.querySelector(".asset-preview-body")!.getBoundingClientRect().bottom - box.querySelector(".video-preview-error")!.getBoundingClientRect().bottom), `cut off at ${width}x${height}`).toBeGreaterThanOrEqual(-1);
  }
  // A window made wide enough for the whole title keeps the keyboard inside the dialog.
  await heading.evaluate((title) => { title.textContent = "What are Lagrange points and why does the telescope sit there? ".repeat(2); });
  await page.setViewportSize({ width: 320, height: 700 });
  await expect(heading).toHaveAttribute("tabindex", "0");
  await heading.focus();
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(heading).toHaveAttribute("tabindex", "-1");
  const inside = () => dialog.evaluate((box) => box.contains(document.activeElement));
  expect(await inside(), "focus stays in the dialog").toBe(true);
  await page.keyboard.press("Shift+Tab");
  expect(await inside(), "Shift+Tab stays in the dialog").toBe(true);
});

test("a waiting draft is a message like any other, clear of the heading below it", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Shorts Editor");
  await page.locator(".shorts-editor-panel input[type=file]").first().setInputFiles({ name: `${"interview_final_cut_".repeat(5)}.mp4`, mimeType: "video/mp4", buffer: readFileSync("tests/fixtures/youtube-credit-known.mp4") });
  await page.getByLabel("Project name").fill("A short to come back to");
  await page.waitForTimeout(1500);
  page.on("dialog", (dialog) => dialog.accept());
  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Shorts Editor");
  const draft = page.locator(".message").filter({ hasText: "Draft available" });
  await expect(draft).toBeVisible();
  for (const width of [320, 390, 900, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await expect.poll(() => draft.evaluate((message) => {
      const box = message.getBoundingClientRect();
      const mark = message.querySelector("svg")!.getBoundingClientRect();
      const words = document.createRange();
      words.selectNodeContents(message.querySelector(".message-text > span")!);
      const line = words.getClientRects()[0];
      return {
        edge: Math.round(mark.left - document.querySelector(".shorts-workspace-header")!.getBoundingClientRect().left),
        level: Math.abs((mark.top + mark.bottom) / 2 - (line.top + line.bottom) / 2) <= 2,
        clear: document.querySelector(".shorts-workspace")!.getBoundingClientRect().top - box.bottom >= 16,
        whole: [...message.querySelectorAll("button")].every((button) => button.scrollWidth <= button.clientWidth),
        wide: document.documentElement.scrollWidth - innerWidth,
      };
    }), { message: `the draft at ${width}px` }).toEqual({ edge: 0, level: true, clear: true, whole: true, wide: 0 });
  }
  await draft.getByRole("button", { name: "Discard draft" }).click();
  await expect(draft).toHaveCount(0);
});

test("each part of the Editor's drawer has its title next to its own content, not the part above", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Shorts Editor");
  await page.getByRole("button", { name: /Clips & assistant/ }).first().click();
  const drawer = page.locator(".shorts-clip-drawer");
  await expect(drawer.getByText("Local editing assistant")).toBeVisible();
  for (const width of [320, 390, 900, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await expect.poll(() => drawer.evaluate((element) => {
      const [first, second] = [...element.querySelectorAll<HTMLElement>(":scope > details")];
      const words = (node: Element) => { const range = document.createRange(); range.selectNodeContents(node); return range.getBoundingClientRect(); };
      const title = words(second.querySelector("summary")!);
      const above = title.top - first.getBoundingClientRect().bottom;
      const below = words(second.querySelector("section")!).top - title.bottom;
      return { nearer: below > 0 && above - below >= 8, wide: element.scrollWidth - element.clientWidth };
    }), { message: `the drawer at ${width}px` }).toEqual({ nearer: true, wide: 0 });
  }
});

test("choices never break a word in two, at any width", async ({ page }) => {
  for (const width of [320, 390, 1024, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#startup-screen")).toHaveCount(0);
    await open(page, "Music");
    await page.getByRole("button", { name: "Background song", exact: true }).click();
    const broken = await page.locator(".projects-page").evaluate((root) => {
      const found: string[] = [];
      for (const part of root.querySelectorAll(".mode-tabs button, .create-option-value")) {
        if (!part.getClientRects().length) continue;
        if (part.scrollWidth > part.clientWidth + 1) found.push(`cut: ${part.textContent}`);
        const walker = document.createTreeWalker(part, NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) for (const word of (walker.currentNode as Text).data.matchAll(/\S+/g)) {
          const range = document.createRange();
          range.setStart(walker.currentNode, word.index);
          range.setEnd(walker.currentNode, word.index + word[0].length);
          if (new Set([...range.getClientRects()].map((rect) => Math.round(rect.top))).size > 1) found.push(`split: ${word[0]}`);
        }
      }
      return found;
    });
    expect(await page.locator(".projects-page .create-option-value").count(), "choices to check").toBeGreaterThan(0);
    expect(broken, `${width}px`).toEqual([]);
  }
});

test("title suggestions that fail say so where they can be seen", async ({ page }) => {
  const suggestions = Array.from({ length: 12 }, (_, index) => ({ kind: "clip", assetId: `a${index}`, projectId: null, currentTitle: `Clip ${index}`, suggestedTitle: `A better title ${index}`, suggestedDescription: "", revision: 1 }));
  let fails = true;
  await page.route(/title-suggestions$/, (route) => route.fulfill(fails ? { status: 500, json: { detail: "Could not reach the model." } } : { json: { suggestions, skipped: [], costUsd: 0, costKind: "actual", model: null, requests: 0, aiAvailable: true, warning: null } }));
  let reason = "Could not write the titles.";
  await page.route(/title-suggestions\/apply$/, (route) => route.fulfill({ status: 500, json: { detail: reason } }));
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Library");
  const suggest = page.getByTestId("suggest-seo-titles");
  test.skip(await suggest.isDisabled(), "needs a video in the Library");
  await suggest.click();
  await expect(page.locator(".message.library-title-error")).toContainText("Could not reach the model.");
  fails = false;
  await suggest.click();
  const dialog = page.getByTestId("seo-title-review");
  // The heading's words, and those of every title, start on one line.
  const starts = await dialog.evaluate((element) => ["h2", ".seo-title-row-body"].map((part) => Math.round(element.querySelector(part)!.getBoundingClientRect().left)));
  expect(starts[0]).toBe(starts[1]);
  for (const [width, height] of [[390, 844], [1440, 900]]) {
    await page.setViewportSize({ width, height });
    await dialog.getByRole("button", { name: /^Apply selected/ }).click();
    await expect(dialog.locator(".message").filter({ hasText: "Could not write the titles." }), `at ${width}px`).toBeInViewport({ ratio: 1 });
  }
  // However long the reason and small the window, the actions stay in view and the keyboard stays inside.
  reason = `Could not write /data/${"library/".repeat(150)}titles.json`;
  await page.setViewportSize({ width: 320, height: 568 });
  await dialog.getByRole("button", { name: /^Apply selected/ }).focus();
  await page.keyboard.press("Enter");
  await expect(dialog.locator(".seo-title-error")).toBeFocused();
  for (const name of ["Cancel", /^Apply selected/]) {
    const button = dialog.getByRole("button", { name });
    await expect(button).toBeInViewport({ ratio: 1 });
    expect(await button.evaluate((element) => element.getBoundingClientRect().bottom <= element.closest("[role=dialog]")!.getBoundingClientRect().bottom)).toBe(true);
  }
  expect(await dialog.locator(".seo-title-dialog-body").evaluate((list) => list.clientHeight), "room for the list").toBeGreaterThan(200);
  // It opens at its first line, and its ring and the ticks' are whole and clear of what they hold.
  const rings = await dialog.evaluate((element) => {
    const body = element.querySelector(".seo-title-dialog-body")!.getBoundingClientRect();
    const found: string[] = [];
    for (const target of element.querySelectorAll<HTMLElement>('.seo-title-error, .seo-title-row > input[type="checkbox"]')) {
      if (target.matches(".seo-title-error") && target.getBoundingClientRect().top < body.top) found.push("the first line is out of view");
      target.focus({ preventScroll: true, focusVisible: true } as FocusOptions);
      const style = getComputedStyle(target);
      const box = target.getBoundingClientRect();
      const reach = parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset);
      if (style.outlineStyle === "none") found.push(`${target.className} has no ring`);
      if (box.left - reach < body.left - 0.6 || box.right + reach > body.right + 0.6) found.push(`${target.className || target.tagName} has its ring cut`);
      const mark = target.querySelector("svg")?.getBoundingClientRect();
      if (mark && mark.left < box.left - parseFloat(style.outlineOffset) - 0.6) found.push("the ring runs through the mark");
    }
    return [...new Set(found)];
  });
  expect(rings).toEqual([]);
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
});

test("Tab stays in the title window while titles are being written", async ({ page }) => {
  const suggestions = [{ kind: "project", assetId: null, projectId: "p1", currentTitle: "A project", suggestedTitle: "A better title", suggestedDescription: "", revision: 1 }];
  await page.route(/title-suggestions$/, (route) => route.fulfill({ json: { suggestions, skipped: [], costUsd: 0, costKind: "actual", model: null, requests: 0, aiAvailable: true, warning: null } }));
  let finish = () => {};
  const held = new Promise<void>((resolve) => { finish = resolve; });
  await page.route(/title-suggestions\/apply$/, async (route) => { await held; await route.fulfill({ status: 500, json: { detail: "Could not write the titles." } }); });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Library");
  const suggest = page.getByTestId("suggest-seo-titles");
  test.skip(await suggest.isDisabled(), "needs a video in the Library");
  await suggest.click();
  const dialog = page.getByTestId("seo-title-review");
  await dialog.getByRole("button", { name: /^Apply selected/ }).focus();
  await page.keyboard.press("Enter");
  await expect(dialog.getByRole("button", { name: "Applying…" })).toBeDisabled();
  await expect(dialog).toBeFocused();
  expect(await dialog.evaluate((element) => getComputedStyle(element).outlineStyle), "the window shows it has the keyboard").not.toBe("none");
  for (const key of ["Tab", "Shift+Tab"]) {
    await page.keyboard.press(key);
    expect(await dialog.evaluate((element) => element.contains(document.activeElement)), key).toBe(true);
  }
  finish();
  await expect(dialog.locator(".seo-title-error")).toBeFocused();
});

test("a clip started from the keyboard keeps the keyboard in its window", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#startup-screen")).toHaveCount(0);
  await open(page, "Library");
  const trigger = page.locator(".asset-preview-trigger").first();
  await expect(trigger.or(page.getByRole("heading", { name: /No (media|assets)/ })).first()).toBeVisible();
  test.skip(await trigger.count() === 0, "needs a video in the Library");
  await trigger.click();
  const dialog = page.getByRole("dialog");
  await dialog.locator("video").evaluate((video: HTMLVideoElement) => { video.play = async () => { video.dispatchEvent(new Event("play")); }; });
  await dialog.getByRole("button", { name: "Play video" }).focus();
  await page.keyboard.press("Enter");
  await expect(dialog.locator("video")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
});
