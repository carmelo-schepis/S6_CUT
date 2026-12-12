import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import fs from "node:fs/promises";
import path from "node:path";
import { assertPlayback, checkPlayback, createClipProject, gateway, jobBoundaries, openProjects, openWorkspaceForProject, waitForProjectReady } from "./support/workspace";

test("long form accepts a source above the Short limit and Short form still rejects it", async ({ page }, testInfo) => {
  test.setTimeout(20 * 60_000);
  const acceptanceUrl = process.env.S6_ACCEPTANCE_URL;
  const composeProject = process.env.S6_ACCEPTANCE_COMPOSE_PROJECT;
  test.skip(process.env.S6_ACCEPTANCE_ISOLATED !== "1" || !acceptanceUrl || !composeProject || process.env.S6_ACCEPTANCE_LOWERED_SOURCE_LIMITS !== "1",
    "set isolated acceptance variables and S6_ACCEPTANCE_LOWERED_SOURCE_LIMITS=1 to run with reduced source limits");
  if (composeProject === "s6-cut") throw new Error("Long form source limit refuses the default s6-cut compose project.");
  const port = new URL(acceptanceUrl!).port;
  if (!port || port === "8080" || port === "8001") throw new Error("Long form source limit refuses the default application ports.");

  const consoleErrors: string[] = [];
  const pageErrors: string[] = [];
  const failedRequests: string[] = [];
  const errorResponses: number[] = [];
  page.on("console", (message) => { if (message.type() === "error") consoleErrors.push(message.text()); });
  page.on("pageerror", (error) => pageErrors.push(error.message));
  page.on("requestfailed", (request) => {
    const reason = request.failure()?.errorText || "failed";
    if (reason !== "net::ERR_ABORTED") failedRequests.push(`${request.method()} ${request.url()} ${reason}`);
  });
  page.on("response", (response) => {
    if (response.status() >= 400) errorResponses.push(response.status());
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.getByText("Local engine ready")).toBeVisible({ timeout: 90_000 });

  const sourcePath = testInfo.outputPath("long-form-source-90s.mp4");
  await fs.mkdir(path.dirname(sourcePath), { recursive: true });
  const containerSource = `/tmp/s6-long-source-${process.pid}-${Date.now()}.mp4`;
  execFileSync("docker", [
    "compose", "-p", composeProject!, "exec", "-T", "engine", "sh", "-lc",
    `ffmpeg -hide_banner -loglevel error -y -f lavfi -i testsrc2=size=1280x720:rate=24:duration=90 -f lavfi -i sine=frequency=440:sample_rate=48000:duration=90 -t 90 -c:v libx264 -preset ultrafast -pix_fmt yuv420p -c:a aac -shortest '${containerSource}'`,
  ], { cwd: process.cwd(), maxBuffer: 8 * 1024 * 1024 });
  execFileSync("docker", ["compose", "-p", composeProject!, "cp", `engine:${containerSource}`, sourcePath], { cwd: process.cwd() });

  const name = `Long limit ${Date.now()}`;
  const observed = new Set<string>();
  const longResponse = page.waitForResponse((response) => response.request().method() === "POST" && new URL(response.url()).pathname === "/api/v1/jobs/clip");
  await createClipProject(page, {
    name, count: 1, mode: "Fast", aspect: "16:9", min: 10, max: 20, captions: false,
    format: "long", source: { kind: "file", path: sourcePath },
  });
  expect((await longResponse).status()).toBe(202);
  await waitForProjectReady(page, observed, 10 * 60_000);
  const playback = await assertPlayback(page);
  checkPlayback(playback, "long-form clip");
  expect([playback.videoWidth, playback.videoHeight]).toEqual([1920, 1080]);
  const completed = await jobBoundaries(name, page);
  expect(completed.job.state).toBe("complete");
  expect(completed.job.clips.some((clip: { state: string }) => clip.state === "complete")).toBeTruthy();

  await page.reload({ waitUntil: "domcontentloaded" });
  await openWorkspaceForProject(page, name);
  await expect(page.getByRole("heading", { name })).toBeVisible();
  expect((await jobBoundaries(name, page)).job.state).toBe("complete");
  await page.screenshot({ path: testInfo.outputPath("finished-long-form-project.png"), fullPage: true });

  const projectsBefore = await page.request.get(`${gateway}/api/v1/projects`);
  expect(projectsBefore.ok()).toBeTruthy();
  const before = await projectsBefore.json() as { name: string }[];
  await openProjects(page);
  await page.locator('input[aria-label="Choose video file"]').setInputFiles(sourcePath);
  await expect(page.locator(".drop-zone.has-file")).toBeVisible();
  await page.getByLabel("Project name").fill(`${name} short rejection`);
  const shortForm = page.getByRole("button", { name: "Short form · 9:16", exact: true });
  await expect(shortForm).toHaveAttribute("aria-pressed", "true");
  const shortCount = page.locator(".count-control strong");
  for (let guard = 0; guard < 40 && Number(await shortCount.textContent()) > 1; guard += 1) {
    await page.getByRole("button", { name: "Fewer clips", exact: true }).click();
  }
  await expect(shortCount).toHaveText("1");
  const shortResponse = page.waitForResponse((response) => response.request().method() === "POST" && new URL(response.url()).pathname === "/api/v1/jobs/clip");
  await page.getByRole("button", { name: "Create 1 short clip", exact: true }).click();
  expect((await shortResponse).status()).toBe(422);
  await expect(page.locator(".form-error[role=alert]")).toContainText(/exceeds the configured 60-second limit/i);
  const projectsAfter = await page.request.get(`${gateway}/api/v1/projects`);
  expect(projectsAfter.ok()).toBeTruthy();
  const after = await projectsAfter.json() as { name: string }[];
  expect(after.map((project) => project.name).sort()).toEqual(before.map((project) => project.name).sort());

  expect(consoleErrors.filter((text) => !/status of 422/.test(text)), "console errors besides the expected 422").toEqual([]);
  expect(pageErrors, "browser runtime errors").toEqual([]);
  expect(failedRequests, "failed network requests").toEqual([]);
  expect(errorResponses, "only Short form's expected 422 response").toEqual([422]);
});
