import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createVideoOnlyDownload, getVideoOnlyDownload, listVideoOnlyDownloads } from "../api";
import type { VideoDownloadTask } from "../types";
import { DownloaderView } from "./downloader-view";

vi.mock("../api", () => ({
  createVideoOnlyDownload: vi.fn(),
  getVideoOnlyDownload: vi.fn(),
  listVideoOnlyDownloads: vi.fn(),
  readableError: (error: unknown) => error instanceof Error ? error.message : "Request failed",
}));

const url = "https://www.youtube.com/watch?v=8xEuFQz4E4A";
const task = (overrides: Partial<VideoDownloadTask> = {}): VideoDownloadTask => ({
  id: "t1", url, state: "queued", phase: "queued", downloadedBytes: 0,
  createdAt: "2026-01-01T00:00:00Z", updatedAt: "2026-01-01T00:00:00Z", ...overrides,
});
const done = (overrides: Partial<VideoDownloadTask> = {}) => task({ state: "complete", phase: "complete", downloadedBytes: 2048, totalBytes: 2048, title: "A video", ...overrides });

const list = vi.mocked(listVideoOnlyDownloads);
const create = vi.mocked(createVideoOnlyDownload);
const get = vi.mocked(getVideoOnlyDownload);
let clicks: string[];

const settle = () => act(async () => { await Promise.resolve(); await Promise.resolve(); });
const submit = (value = url) => {
  fireEvent.change(screen.getByLabelText("YouTube URL"), { target: { value } });
  fireEvent.click(screen.getByRole("button", { name: "Download video" }));
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  clicks = [];
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) { clicks.push(this.href); });
  list.mockResolvedValue([]);
  get.mockImplementation(async (id) => done({ id, downloadUrl: `https://files.test/${id}.mp4?sig=1` }));
});
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

describe("downloader page", () => {
  it("shows a loading line first, then the empty state", async () => {
    render(<DownloaderView />);
    expect(screen.getByText("Loading downloads…")).toBeInTheDocument();
    expect(screen.queryByText("No downloads yet")).not.toBeInTheDocument();
    expect(await screen.findByText("No downloads yet")).toBeInTheDocument();
  });

  it("sends no request for an invalid link", async () => {
    render(<DownloaderView />);
    await screen.findByText("No downloads yet");
    submit("https://example.com/watch?v=8xEuFQz4E4A");
    expect(await screen.findByRole("alert")).toHaveTextContent("Enter a valid HTTPS YouTube URL.");
    expect(screen.getByLabelText("YouTube URL")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByLabelText("YouTube URL")).toHaveAccessibleDescription("Enter a valid HTTPS YouTube URL.");
    expect(create).not.toHaveBeenCalled();
  });

  it("creates one task on a double submit and clears the input", async () => {
    create.mockResolvedValue(task());
    render(<DownloaderView />);
    await screen.findByText("No downloads yet");
    fireEvent.change(screen.getByLabelText("YouTube URL"), { target: { value: url } });
    const form = screen.getByLabelText("YouTube URL").closest("form")!;
    fireEvent.submit(form);
    fireEvent.submit(form);
    await waitFor(() => expect(screen.getByLabelText("YouTube URL")).toHaveValue(""));
    expect(create).toHaveBeenCalledTimes(1);
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
  });

  it("keeps the input and shows the error when creation fails", async () => {
    create.mockRejectedValue(new Error("Download queue is full."));
    render(<DownloaderView />);
    await screen.findByText("No downloads yet");
    submit();
    expect(await screen.findByRole("alert")).toHaveTextContent("Download queue is full.");
    expect(screen.getByLabelText("YouTube URL")).toHaveValue(url);
  });

  it("renders progress and auto-saves a new download exactly once", async () => {
    create.mockResolvedValue(task());
    render(<DownloaderView />);
    await screen.findByText("No downloads yet");
    submit();
    await screen.findByRole("progressbar", { name: /Download progress: / });
    list.mockResolvedValue([task({ state: "active", phase: "downloading", downloadedBytes: 1024, totalBytes: 2048, percent: 50, title: "A video" })]);
    await act(async () => { await vi.advanceTimersByTimeAsync(1300); });
    expect(await screen.findByText("50%")).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: "Download progress: A video" })).toHaveAttribute("aria-valuenow", "50");
    // The bar's own label is the status: no separate badge repeats it on a live row.
    expect(screen.getAllByText("Downloading")).toHaveLength(1);
    expect(screen.getByRole("status")).toHaveTextContent("Downloading");
    expect(clicks).toHaveLength(0);

    list.mockResolvedValue([done()]);
    await act(async () => { await vi.advanceTimersByTimeAsync(1300); });
    await waitFor(() => expect(clicks).toHaveLength(1));
    expect(clicks[0]).toBe("https://files.test/t1.mp4?sig=1");
    // More polls and re-renders must not save again.
    await act(async () => { await vi.advanceTimersByTimeAsync(40_000); });
    expect(clicks).toHaveLength(1);
    expect(get).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Save MP4: A video" })).toBeInTheDocument();
  });

  it("labels a live row by its bar only and keeps the badge for finished rows", async () => {
    list.mockResolvedValue([task({ state: "active", phase: "preparing", message: "Preparing MP4" })]);
    render(<DownloaderView />);
    expect(await screen.findByRole("progressbar")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Preparing MP4");
    expect(screen.queryByText("Downloading")).not.toBeInTheDocument();
    expect(screen.getByRole("listitem").querySelector(".downloader-meta")).toBeNull();
  });

  it("saves a task that the POST returns already complete", async () => {
    create.mockResolvedValue(done());
    render(<DownloaderView />);
    await screen.findByText("No downloads yet");
    submit();
    await waitFor(() => expect(clicks).toHaveLength(1));
  });

  it("does not auto-save a task that was already complete on load", async () => {
    list.mockResolvedValue([done()]);
    render(<DownloaderView />);
    expect(await screen.findByRole("button", { name: "Save MP4: A video" })).toBeInTheDocument();
    await settle();
    expect(get).not.toHaveBeenCalled();
    expect(clicks).toHaveLength(0);
  });

  it("does not auto-save a submitted task that is still in flight after the page unmounts", async () => {
    create.mockResolvedValue(task());
    const view = render(<DownloaderView />);
    await screen.findByText("No downloads yet");
    submit();
    await screen.findByRole("progressbar");
    view.unmount();
    list.mockResolvedValue([done()]);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(clicks).toHaveLength(0);
    expect(get).not.toHaveBeenCalled();
  });

  it("does not click after unmount when the fresh link arrives late", async () => {
    let resolve!: (value: VideoDownloadTask) => void;
    get.mockReturnValue(new Promise((r) => { resolve = r; }));
    list.mockResolvedValue([done()]);
    const view = render(<DownloaderView />);
    fireEvent.click(await screen.findByRole("button", { name: /Save MP4/ }));
    view.unmount();
    await act(async () => { resolve(done({ downloadUrl: "https://files.test/late.mp4" })); });
    expect(clicks).toHaveLength(0);
  });

  it("requests a fresh link every time Save MP4 is pressed", async () => {
    list.mockResolvedValue([done()]);
    render(<DownloaderView />);
    const button = await screen.findByRole("button", { name: /Save MP4/ });
    fireEvent.click(button);
    await waitFor(() => expect(clicks).toHaveLength(1));
    fireEvent.click(button);
    await waitFor(() => expect(clicks).toHaveLength(2));
    expect(get).toHaveBeenCalledTimes(2);
    expect(get).toHaveBeenCalledWith("t1");
  });

  it("shows an inline error and keeps Save MP4 when an automatic save fails", async () => {
    create.mockResolvedValue(done());
    get.mockRejectedValueOnce(new Error("Network down"));
    render(<DownloaderView />);
    await screen.findByText("No downloads yet");
    submit();
    expect(await screen.findByText("Network down")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Save MP4/ })).toBeEnabled();
    expect(clicks).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: /Save MP4/ }));
    await waitFor(() => expect(clicks).toHaveLength(1));
    expect(screen.queryByText("Network down")).not.toBeInTheDocument();
  });

  it("reports a missing link and refreshes the list", async () => {
    list.mockResolvedValue([done()]);
    get.mockResolvedValue(done({ downloadUrl: null, error: "File was removed.\nmore" }));
    render(<DownloaderView />);
    fireEvent.click(await screen.findByRole("button", { name: /Save MP4/ }));
    expect(await screen.findByText("File was removed.")).toBeInTheDocument();
    await waitFor(() => expect(list.mock.calls.length).toBeGreaterThan(1));
    expect(clicks).toHaveLength(0);
  });

  it("retries a failed link with the same URL and shows only the newest task per URL", async () => {
    const failed = task({ id: "old", state: "failed", phase: "failed", error: "Sign in to confirm\nstack trace", createdAt: "2026-01-01T00:00:00Z" });
    list.mockResolvedValue([failed]);
    create.mockResolvedValue(task({ id: "new", createdAt: "2026-01-01T00:05:00Z", updatedAt: "2026-01-01T00:05:00Z" }));
    render(<DownloaderView />);
    expect(await screen.findByText("Sign in to confirm")).toBeInTheDocument();
    expect(screen.queryByText(/stack trace/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Retry download/ }));
    await waitFor(() => expect(create).toHaveBeenCalledWith(url));
    await waitFor(() => expect(screen.getAllByRole("listitem")).toHaveLength(1));
    expect(screen.getByRole("listitem")).toHaveAttribute("data-task-id", "new");
    // The server list now holds both entries; the older failure stays hidden.
    list.mockResolvedValue([task({ id: "new", createdAt: "2026-01-01T00:05:00Z" }), failed]);
    await act(async () => { await vi.advanceTimersByTimeAsync(1300); });
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
  });

  it("shows a failed Retry request on its own row, not by the URL input", async () => {
    list.mockResolvedValue([task({ id: "old", state: "failed", phase: "failed", error: "Sign in" })]);
    create.mockRejectedValue(new Error("Download queue is full.\nsecond line"));
    render(<DownloaderView />);
    fireEvent.click(await screen.findByRole("button", { name: /Retry download/ }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Download queue is full.");
    expect(alert).not.toHaveTextContent("second line");
    expect(screen.getByRole("listitem")).toContainElement(alert);
  });

  it("does not let an older in-flight list read drop a task just returned by POST", async () => {
    let finish!: (value: VideoDownloadTask[]) => void;
    list.mockReset();
    list.mockResolvedValueOnce([]).mockReturnValueOnce(new Promise((r) => { finish = r; })).mockResolvedValue([]);
    create.mockResolvedValue(task());
    render(<DownloaderView />);
    await screen.findByText("No downloads yet");
    await act(async () => { await vi.advanceTimersByTimeAsync(15_100); }); // second read starts and hangs
    submit();
    await screen.findByRole("progressbar");
    await act(async () => { finish([]); });
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
  });

  it("keeps existing rows and shows an error when the list read fails", async () => {
    list.mockResolvedValueOnce([done()]).mockRejectedValue(new Error("Engine unreachable"));
    render(<DownloaderView />);
    await screen.findByRole("button", { name: /Save MP4/ });
    await act(async () => { await vi.advanceTimersByTimeAsync(15_100); });
    expect(await screen.findByText("Engine unreachable")).toBeInTheDocument();
    expect(within(screen.getByRole("list", { name: "Recent downloads" })).getAllByRole("listitem")).toHaveLength(1);
  });

  it("uses the URL as the title until the real one arrives and shows file facts", async () => {
    list.mockResolvedValue([task({ state: "active", phase: "preparing", message: "Preparing file" }), done({ id: "t2", url: "https://www.youtube.com/watch?v=KNVr5pHAygI", title: "Second" })]);
    render(<DownloaderView />);
    expect(await screen.findByText(url)).toBeInTheDocument();
    expect(screen.getByText("Preparing file")).toBeInTheDocument();
    const facts = document.querySelector<HTMLElement>('[data-task-id="t2"] .downloader-meta')!;
    expect(within(facts).getByText("MP4")).toBeInTheDocument();
    expect(within(facts).getByText(/^2(\.0)? KB$/)).toBeInTheDocument();
  });
});
