/**
 * How the built app travels from nginx to the browser.
 *
 * Text files arrive compressed, files with a content hash in their name are
 * kept, and a repeat visit through the service worker downloads no script or
 * style again. API answers stay uncompressed: they carry signed media links.
 */
import { expect, test, type APIRequestContext } from "@playwright/test";
import { createServer, request as proxyRequest } from "node:http";
import { request as proxyRequestHttps } from "node:https";
import type { AddressInfo } from "node:net";

const gzip = { headers: { "Accept-Encoding": "gzip" } };

async function bundle(request: APIRequestContext) {
  const html = await (await request.get("/")).text();
  return [...html.matchAll(/(?:src|href)="(\/assets\/[^"]+)"/g)].map((match) => match[1]);
}

test("scripts and styles are compressed and kept, and API answers are neither", async ({ request }) => {
  const assets = await bundle(request);
  expect(assets.some((asset) => asset.endsWith(".js"))).toBe(true);
  expect(assets.some((asset) => asset.endsWith(".css"))).toBe(true);
  for (const asset of assets) {
    const headers = (await request.get(asset, gzip)).headers();
    expect(headers["content-encoding"], asset).toBe("gzip");
    expect(headers["cache-control"], asset).toBe("max-age=31536000");
    // nginx drops inherited headers from a location that adds its own.
    expect(headers["content-security-policy"], asset).toContain("default-src 'self'");
    expect(headers["x-content-type-options"], asset).toBe("nosniff");
  }

  // The shell names the current bundle, so it is checked on every visit.
  const shell = (await request.get("/", gzip)).headers();
  expect(shell["content-encoding"]).toBe("gzip");
  expect(shell["cache-control"]).toBe("no-cache");

  const health = await request.get("/api/v1/health", gzip);
  expect(health.ok()).toBe(true);
  expect(health.headers()["content-encoding"]).toBeUndefined();
});

test("a repeat visit through the service worker downloads no script or style again", async ({ page, request, baseURL }) => {
  const upstream = new URL(baseURL!);
  let served: { path: string; status: number }[] = [];
  const proxy = createServer((incoming, response) => {
    const send = upstream.protocol === "https:" ? proxyRequestHttps : proxyRequest;
    const forward = send({ protocol: upstream.protocol, hostname: upstream.hostname, port: upstream.port, path: incoming.url, method: incoming.method, headers: { ...incoming.headers, host: upstream.host } }, (result) => {
      served.push({ path: incoming.url!, status: result.statusCode! });
      response.writeHead(result.statusCode!, result.headers);
      result.pipe(response);
    });
    forward.on("error", () => response.destroy());
    response.on("close", () => forward.destroy());
    incoming.pipe(forward);
  });
  await new Promise<void>((resolve) => proxy.listen(0, "127.0.0.1", resolve));
  const origin = `http://127.0.0.1:${(proxy.address() as AddressInfo).port}`;
  const opened = () => expect(page.locator("#startup-screen")).toHaveCount(0, { timeout: 30_000 });

  try {
    await page.goto(origin, { waitUntil: "domcontentloaded" });
    await opened();
    await expect.poll(() => page.evaluate(() => navigator.serviceWorker?.controller?.scriptURL || ""), { timeout: 15_000 }).toContain("/sw.js");
    await expect.poll(async () => page.evaluate(async (assets) => (await Promise.all(assets.map((asset) => caches.match(asset)))).every(Boolean), await bundle(request))).toBe(true);

    served = [];
    await page.reload({ waitUntil: "domcontentloaded" });
    await opened();
    expect(served.some((item) => item.path === "/"), "the shell is still checked").toBe(true);
    expect(served.filter((item) => item.path.startsWith("/assets/")), "kept files are not requested").toEqual([]);
    // Files whose names never change are checked, and sent only when they differ.
    const startup = served.filter((item) => item.path.startsWith("/startup.css"));
    expect(startup.map((item) => item.status)).toEqual([304]);
  } finally {
    proxy.closeAllConnections();
    await new Promise<void>((resolve, reject) => proxy.close((error) => error ? reject(error) : resolve()));
  }
});
