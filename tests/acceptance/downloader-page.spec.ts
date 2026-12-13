import { expect, test, type Page, type Route } from "@playwright/test";
import { skipOnIOSStatusView } from "./support/ios-status-view";

// Service workers would answer before page.route can; block them so the stubs are deterministic.
test.use({ serviceWorkers: "block" });
test.beforeEach(({}, testInfo) => skipOnIOSStatusView(testInfo));

const videoUrl = "https://www.youtube.com/watch?v=8xEuFQz4E4A";
const ONE_PIXEL_PNG = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/zWQAAAAASUVORK5CYII=", "base64");
const iso = (offsetMs = 0) => new Date(Date.now() + offsetMs).toISOString();

type Task = {
  id: string; url: string; state: "queued" | "active" | "complete" | "failed"; phase: string;
  downloadedBytes: number; totalBytes: number | null; percent: number | null; message: string | null;
  filename: string | null; error: string | null; title: string | null; thumbnailUrl: string | null;
  createdAt: string; updatedAt: string;
};

/** A stub of the three video-download endpoints. Nothing here reaches the real engine. */
async function stubDownloads(page: Page, initial: Task[] = []) {
  const tasks: Task[] = [...initial];
  const calls = { posts: [] as string[], fileGets: 0, detailGets: 0, listGets: 0 };
  let nextPost: { status: number; body: unknown } | null = null;
  let counter = 0;
  const publicTask = (task: Task) => ({ ...task, downloadUrl: undefined });
  await page.route("**/api/v1/video-downloads**", async (route: Route) => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    const rest = pathname.replace(/^.*\/video-downloads\/?/, "");
    if (rest.endsWith("/thumbnail")) return route.fulfill({ contentType: "image/png", body: ONE_PIXEL_PNG });
    if (rest.endsWith("/file")) {
      calls.fileGets += 1;
      return route.fulfill({ contentType: "video/mp4", headers: { "content-disposition": 'attachment; filename="youtube-video.mp4"' }, body: Buffer.alloc(2048, 1) });
    }
    if (request.method() === "POST") {
      const body = request.postDataJSON() as { url: string };
      calls.posts.push(body.url);
      if (nextPost) {
        const reply = nextPost;
        nextPost = null;
        return route.fulfill({ status: reply.status, contentType: "application/json", body: JSON.stringify(reply.body) });
      }
      const existing = tasks.find((task) => task.url === body.url && task.state !== "failed");
      if (existing) return route.fulfill({ contentType: "application/json", body: JSON.stringify(publicTask(existing)) });
      counter += 1;
      const task: Task = {
        id: `task${counter}`.padEnd(32, "0"), url: body.url, state: "queued", phase: "queued", downloadedBytes: 0, totalBytes: null, percent: null,
        message: "Waiting for the download engine", filename: null, error: null, title: null, thumbnailUrl: null, createdAt: iso(), updatedAt: iso(),
      };
      tasks.unshift(task);
      return route.fulfill({ contentType: "application/json", body: JSON.stringify(publicTask(task)) });
    }
    if (rest) {
      calls.detailGets += 1;
      const task = tasks.find((item) => item.id === rest);
      if (!task) return route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ detail: "Not found" }) });
      return route.fulfill({ contentType: "application/json", body: JSON.stringify({ ...task, downloadUrl: `/api/v1/video-downloads/${task.id}/file?expires=9&signature=${calls.detailGets}` }) });
    }
    calls.listGets += 1;
    return route.fulfill({ contentType: "application/json", body: JSON.stringify(tasks.map(publicTask)) });
  });
  const update = (id: string, patch: Partial<Task>) => {
    const task = tasks.find((item) => item.id === id)!;
    Object.assign(task, patch, { updatedAt: iso() });
  };
  return {
    tasks, calls, update,
    failNextPost: (status: number, detail: string) => { nextPost = { status, body: { detail } }; },
    firstId: () => tasks[0].id,
  };
}

const downloading = (percent: number): Partial<Task> => ({
  state: "active", phase: "downloading", percent, downloadedBytes: percent * 100_000, totalBytes: 10_000_000, message: "Downloading",
  title: "A very good short video", thumbnailUrl: "/api/v1/video-downloads/x/thumbnail?expires=9&signature=a",
});
const complete: Partial<Task> = {
  state: "complete", phase: "complete", percent: 100, downloadedBytes: 10_000_000, totalBytes: 10_000_000, message: "Complete", filename: "youtube-video.mp4",
  title: "A very good short video", thumbnailUrl: "/api/v1/video-downloads/x/thumbnail?expires=9&signature=a",
};

function watchBrowser(page: Page) {
  const problems: string[] = [];
  const downloads: string[] = [];
  page.on("console", (message) => {
    if (message.type() !== "error") return;
    if (/Cross-Origin-Opener-Policy/i.test(message.text())) return;
    problems.push(`console: ${message.text()}`);
  });
  page.on("pageerror", (error) => problems.push(`pageerror: ${error.message}`));
  page.on("requestfailed", (request) => {
    const text = request.failure()?.errorText || "failed";
    if (text !== "net::ERR_ABORTED") problems.push(`requestfailed: ${request.url()} ${text}`);
  });
  page.on("download", (download) => downloads.push(download.suggestedFilename()));
  return { problems, downloads };
}

async function openDownloader(page: Page) {
  await page.goto("/");
  await page.getByRole("button", { name: "Downloader", exact: true }).first().click();
  await expect(page.getByRole("heading", { name: "Downloader", level: 1 })).toBeVisible();
}

const submit = async (page: Page, url = videoUrl) => {
  await page.getByRole("textbox", { name: "YouTube URL" }).fill(url);
  await page.getByRole("button", { name: "Download video" }).click();
};

test("a new download goes queued, downloading, preparing, complete and saves exactly once", async ({ page }) => {
  const watch = watchBrowser(page);
  const stub = await stubDownloads(page);
  await openDownloader(page);
  await expect(page.getByText("No downloads yet")).toBeVisible();

  await submit(page);
  const row = page.getByRole("listitem").first();
  await expect(row).toContainText("Waiting for the download engine");
  await expect(page.getByRole("textbox", { name: "YouTube URL" })).toHaveValue("");
  await expect(row.getByRole("progressbar")).not.toHaveAttribute("aria-valuenow", /.+/);

  stub.update(stub.firstId(), downloading(42));
  await expect(row).toContainText("42%");
  await expect(row.getByRole("progressbar", { name: "Download progress: A very good short video" })).toHaveAttribute("aria-valuenow", "42");
  await expect(row.locator("img:not(.downloader-glow)")).toBeVisible();
  // The bar's label is the only status on a live row.
  await expect(row.getByText("Downloading", { exact: true })).toHaveCount(1);
  await expect(row.locator(".downloader-meta")).toHaveCount(0);

  stub.update(stub.firstId(), { phase: "preparing", message: "Preparing the MP4", percent: 100 });
  await expect(row).toContainText("Preparing the MP4");
  await expect(row.getByText("Downloading", { exact: true })).toHaveCount(0);
  await expect(row.getByRole("progressbar")).not.toHaveAttribute("aria-valuenow", /.+/);
  expect(watch.downloads).toHaveLength(0);

  stub.update(stub.firstId(), complete);
  const save = row.getByRole("button", { name: "Save MP4: A very good short video" });
  await expect(save).toBeVisible();
  await expect.poll(() => watch.downloads.length).toBe(1);
  await expect(row).toContainText("MP4");
  await expect(save).toHaveClass(/secondary/);
  // Several more polls must not save again.
  await page.waitForTimeout(3_500);
  expect(watch.downloads).toHaveLength(1);

  await save.click();
  await expect.poll(() => watch.downloads.length).toBe(2);
  expect(watch.downloads).toEqual(["youtube-video.mp4", "youtube-video.mp4"]);
  expect(stub.calls.detailGets).toBe(2);
  expect(stub.calls.posts).toEqual([videoUrl]);
  expect(watch.problems).toEqual([]);
});

test("invalid link, a full queue, a failed task and Retry", async ({ page }) => {
  const watch = watchBrowser(page);
  const stub = await stubDownloads(page);
  await openDownloader(page);

  await submit(page, "https://example.com/not-youtube");
  await expect(page.getByRole("alert")).toHaveText("Enter a valid HTTPS YouTube URL.");
  expect(stub.calls.posts).toHaveLength(0);

  stub.failNextPost(429, "The download queue is full. Try again in a minute.");
  await submit(page, videoUrl);
  await expect(page.getByRole("alert")).toContainText("queue is full");
  await expect(page.getByRole("textbox", { name: "YouTube URL" })).toHaveValue(videoUrl);
  expect(stub.calls.posts).toHaveLength(1);

  await page.getByRole("button", { name: "Download video" }).click();
  await expect(page.getByRole("listitem")).toHaveCount(1);
  stub.update(stub.firstId(), { state: "failed", phase: "failed", error: "Sign in to confirm you are not a bot\nTraceback line two", message: null });
  const row = page.getByRole("listitem").first();
  await expect(row).toContainText("Sign in to confirm you are not a bot");
  await expect(row).not.toContainText("Traceback");
  expect(watch.downloads).toHaveLength(0);

  await row.getByRole("button", { name: /^Retry download/ }).click();
  await expect.poll(() => stub.calls.posts.length).toBe(3);
  expect(stub.calls.posts[2]).toBe(videoUrl);
  // The failed task and its retry share a URL: only one row is shown.
  await expect(page.getByRole("listitem")).toHaveCount(1);
  await expect(page.getByRole("listitem").first()).toContainText("Waiting for the download engine");
  expect(watch.problems.filter((line) => !/429/.test(line))).toEqual([]);
});

test("a Retry that fails shows its error on that row", async ({ page }) => {
  const stub = await stubDownloads(page, [{
    id: "f".repeat(32), url: videoUrl, state: "failed", phase: "failed", downloadedBytes: 0, totalBytes: null, percent: null, message: null, filename: null,
    error: "Video unavailable", title: null, thumbnailUrl: null, createdAt: iso(-60_000), updatedAt: iso(-60_000),
  }]);
  await openDownloader(page);
  stub.failNextPost(429, "Too many downloads, wait a minute.");
  await page.getByRole("button", { name: /^Retry download/ }).click();
  const rowAlert = page.getByRole("listitem").getByRole("alert");
  await expect(rowAlert).toContainText("Too many downloads");
  await expect(page.locator(".downloader-form").getByRole("alert")).toHaveCount(0);
});

test("a refresh mid-download keeps the row updating and never auto-saves", async ({ page }) => {
  const watch = watchBrowser(page);
  const stub = await stubDownloads(page);
  await openDownloader(page);
  await submit(page);
  stub.update(stub.firstId(), downloading(30));
  await expect(page.getByRole("listitem").first()).toContainText("30%");

  await page.reload();
  await page.getByRole("button", { name: "Downloader", exact: true }).first().click();
  const row = page.getByRole("listitem").first();
  await expect(row).toContainText("30%");
  stub.update(stub.firstId(), downloading(65));
  await expect(row).toContainText("65%");
  stub.update(stub.firstId(), complete);
  await expect(row.getByRole("button", { name: /^Save MP4/ })).toBeVisible();
  await page.waitForTimeout(3_000);
  expect(watch.downloads).toHaveLength(0);
  expect(stub.calls.detailGets).toBe(0);
  expect(watch.problems).toEqual([]);
});

test("leaving for Projects and coming back keeps the list and does not auto-save what finished meanwhile", async ({ page }) => {
  const watch = watchBrowser(page);
  const stub = await stubDownloads(page);
  await openDownloader(page);
  await submit(page);
  stub.update(stub.firstId(), downloading(20));
  await expect(page.getByRole("listitem").first()).toContainText("20%");

  await page.getByRole("button", { name: "Projects", exact: true }).first().click();
  await expect(page.getByRole("heading", { name: "Downloader", level: 1 })).toHaveCount(0);
  stub.update(stub.firstId(), complete);
  await page.waitForTimeout(2_500);
  await page.getByRole("button", { name: "Downloader", exact: true }).first().click();
  const row = page.getByRole("listitem").first();
  await expect(row.getByRole("button", { name: /^Save MP4/ })).toBeVisible();
  await page.waitForTimeout(3_000);
  expect(watch.downloads).toHaveLength(0);
  expect(stub.calls.detailGets).toBe(0);
  await row.getByRole("button", { name: /^Save MP4/ }).click();
  await expect.poll(() => watch.downloads.length).toBe(1);
  expect(watch.problems).toEqual([]);
});

test("a list failure keeps the last rows and shows an error", async ({ page }) => {
  const stub = await stubDownloads(page, [{
    id: "a".repeat(32), url: videoUrl, state: "complete", phase: "complete", downloadedBytes: 5_000_000, totalBytes: 5_000_000, percent: 100, message: null,
    filename: "youtube-video.mp4", error: null, title: "Kept row", thumbnailUrl: null, createdAt: iso(-60_000), updatedAt: iso(-60_000),
  }]);
  await openDownloader(page);
  await expect(page.getByRole("listitem")).toContainText("Kept row");
  await page.route("**/api/v1/video-downloads", (route) => route.request().method() === "GET" ? route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "Engine busy" }) }) : route.fallback());
  await expect(page.getByRole("alert")).toBeVisible({ timeout: 20_000 });
  await expect(page.getByRole("listitem")).toContainText("Kept row");
  expect(stub.calls.listGets).toBeGreaterThan(0);
});

test("a long unbroken title and URL do not overflow on a phone", async ({ page }) => {
  const long = "A".repeat(180);
  await stubDownloads(page, [{
    id: "b".repeat(32), url: `https://www.youtube.com/watch?v=${"x".repeat(11)}`, state: "complete", phase: "complete", downloadedBytes: 5_000_000, totalBytes: 5_000_000,
    percent: 100, message: null, filename: "youtube-video.mp4", error: null, title: long, thumbnailUrl: null, createdAt: iso(-60_000), updatedAt: iso(-60_000),
  }, {
    id: "c".repeat(32), url: `https://www.youtube.com/watch?v=${"y".repeat(11)}`, state: "failed", phase: "failed", downloadedBytes: 0, totalBytes: null,
    percent: null, message: null, filename: null, error: "E".repeat(300), title: null, thumbnailUrl: null, createdAt: iso(-30_000), updatedAt: iso(-30_000),
  }]);
  await page.setViewportSize({ width: 320, height: 700 });
  await openDownloader(page);
  await expect(page.getByRole("listitem")).toHaveCount(2);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow).toBeLessThanOrEqual(0);
});

test.describe("layout across widths", () => {
  for (const width of [320, 360, 390, 601, 640, 768, 1440]) {
    test(`${width}px: no horizontal overflow, nav targets, Help opens`, async ({ page }) => {
      const watch = watchBrowser(page);
      await stubDownloads(page, [{
        id: "a".repeat(32), url: videoUrl, state: "complete", phase: "complete", downloadedBytes: 5_000_000, totalBytes: 5_000_000, percent: 100, message: null,
        filename: "youtube-video.mp4", error: null, title: "A very good short video", thumbnailUrl: "/api/v1/video-downloads/x/thumbnail?expires=9&signature=a",
        createdAt: iso(-60_000), updatedAt: iso(-60_000),
      }]);
      await page.setViewportSize({ width, height: 844 });
      await openDownloader(page);
      await expect(page.getByRole("listitem")).toHaveCount(1);
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      expect(overflow).toBeLessThanOrEqual(0);

      const names = ["Projects", "Library", "Workspace", "Shorts Editor", "Downloader", "Jobs", "Settings"];
      const boxes = [];
      for (const name of names) {
        const box = await page.getByRole("navigation").getByRole("button", { name, exact: true }).first().boundingBox();
        expect(box, `${name} nav button`).not.toBeNull();
        boxes.push(box!);
      }
      if (width <= 820) for (const box of boxes) expect(box.width).toBeGreaterThanOrEqual(44);
      for (const box of boxes) { expect(box.x).toBeGreaterThanOrEqual(0); expect(box.x + box.width).toBeLessThanOrEqual(width + 0.5); }
      // The "Downloader" caption is never cut off where captions are shown.
      const label = page.getByRole("navigation").getByRole("button", { name: "Downloader", exact: true }).first().locator(".nav-label");
      if (await label.isVisible()) {
        const clipped = await label.evaluate((element) => element.scrollWidth > element.clientWidth + 1);
        expect(clipped).toBe(false);
      }

      const help = page.getByRole("button", { name: "Open S6 Cut Help" });
      const helpBox = await help.boundingBox();
      expect(helpBox).not.toBeNull();
      if (width < 360) { expect(helpBox!.y).toBeLessThan(48); expect(helpBox!.x + helpBox!.width).toBeGreaterThan(width - 4); }
      await help.click();
      await expect(page.getByRole("dialog", { name: "S6 Cut Help" })).toBeVisible();
      await page.keyboard.press("Escape");
      expect(watch.problems).toEqual([]);
    });
  }
});
