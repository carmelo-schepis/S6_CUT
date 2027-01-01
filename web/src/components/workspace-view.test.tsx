import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Job, LibraryAsset, LibraryFolder, Project } from "../types";
import { WorkspaceView } from "./workspace-view";

// ---------------------------------------------------------------
// Mock API module so no real fetch is attempted.
// ---------------------------------------------------------------
vi.mock("../api", () => {
  const readableError = (e: unknown) =>
    e instanceof Error ? e.message : "Something went wrong. Try again.";
  return { readableError, getJob: vi.fn(), controlJob: vi.fn(), jobEventsUrl: vi.fn(() => ""), createZip: vi.fn(), retryClip: vi.fn(), setClipSelection: vi.fn(), listAssets: vi.fn(), listFolders: vi.fn().mockResolvedValue([]), changeProjectFolder: vi.fn(), generateYoutubeMetadata: vi.fn(), updateYoutubeMetadata: vi.fn() };
});

import { controlJob, createZip, generateYoutubeMetadata, getJob, listAssets, listFolders, setClipSelection, updateYoutubeMetadata } from "../api";
const mockGetJob = vi.mocked(getJob);
const mockControlJob = vi.mocked(controlJob);
const mockListAssets = vi.mocked(listAssets);
const mockListFolders = vi.mocked(listFolders);

const project: Project = {
  schemaVersion: 1, id: "p1", name: "Test", mode: "clip", style: "serious",
  state: "complete", sourceName: "test.mp4", sourceKind: "upload", requestedCount: 3,
  latestJobId: "j1", createdAt: "2026-08-13T00:00:00Z", updatedAt: "2026-08-13T00:00:00Z",
};

// Reference point: 2026-08-13T00:00:00Z, exactly 120s after staleSmartJob.updatedAt
const REFERENCE_NOW = new Date("2026-08-13T00:00:00Z").getTime();

const staleSmartJob: Job = {
  schemaVersion: 1, id: "j1", projectId: "p1", mode: "clip", state: "active",
  stage: "planning", stageLabel: "Planning with provider", progress: 15,
  currentItem: 1, totalItems: 3, style: "serious", processingMode: "smart",
  warnings: [], error: null, clips: [], beats: [], steps: [],
  createdAt: "2026-08-13T00:00:00Z",
  updatedAt: "2026-08-12T23:58:00Z",
};

const freshSmartJob: Job = {
  ...staleSmartJob,
  updatedAt: "2026-08-13T00:00:00Z",
};

const staleFastJob: Job = {
  ...staleSmartJob, processingMode: "fast",
};

const staleSmartJobWithOutputs: Job = {
  ...staleSmartJob,
  clips: [
    {
      id: "c1", index: 1, state: "complete", start: 0, end: 10, duration: 10,
      openingLine: "Hello world", score: null, selected: true, fallbackUsed: false,
      provenance: [],
    },
  ],
};

const responsiveJob: Job = {
  ...staleSmartJobWithOutputs,
  state: "complete",
  stage: "done",
  stageLabel: "Complete",
  progress: 100,
  clips: [{ ...staleSmartJobWithOutputs.clips[0], downloadUrl: "/clip.mp4" }],
};

// Stub EventSource for jsdom
class TestEventSource {
  static instances: TestEventSource[] = [];
  onmessage: ((event: MessageEvent) => void) | null = null;
  constructor() { TestEventSource.instances.push(this); }
  close() {}
}
vi.stubGlobal("EventSource", TestEventSource);

// ---------------------------------------------------------------
function renderView(props: Partial<Parameters<typeof WorkspaceView>[0]> = {}) {
  const onProjectUpdated = vi.fn(async () => undefined);
  const onGoProjects = vi.fn();
  const onConfigureProviders = vi.fn();
  return render(
    <WorkspaceView
      project={project}
      hasSelectedProvider
      onConfigureProviders={onConfigureProviders}
      onProjectUpdated={onProjectUpdated}
      onGoProjects={onGoProjects}
      {...props}
    />,
  );
}

// ---------------------------------------------------------------
describe("WorkspaceView – page structure", () => {
  it("makes the empty workspace title the page heading", () => {
    renderView({ project: null });
    // With no project this empty state is the whole page, so its title has to
    // be the <h1>; there is nothing else to carry it.
    const heading = screen.getByRole("heading", { level: 1, name: "No project selected" });
    expect(heading).toBeInTheDocument();
    expect(screen.getAllByRole("heading", { level: 1 })).toHaveLength(1);
  });

  it("keeps the project name as the page heading when a project is open", () => {
    renderView();
    const headings = screen.getAllByRole("heading", { level: 1 });
    expect(headings).toHaveLength(1);
    expect(headings[0]).toHaveTextContent(project.name);
  });

  it("names both complementary landmarks", () => {
    renderView();
    const names = [...document.querySelectorAll("aside")].map((aside) => aside.getAttribute("aria-label"));
    expect(names).toEqual(["Source material", "Clip inspector"]);
  });

  it("does not offer the provider callout before /profiles has answered", () => {
    const { rerender } = renderView({ hasSelectedProvider: false, providersLoaded: false });
    expect(screen.queryByText(/Add optional AI providers/i)).not.toBeInTheDocument();
    rerender(<WorkspaceView project={project} hasSelectedProvider={false} providersLoaded onConfigureProviders={vi.fn()} onProjectUpdated={vi.fn(async () => undefined)} onGoProjects={vi.fn()} />);
    expect(screen.getByText(/Add optional AI providers/i)).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------
describe("WorkspaceView – persisted Music audio mode", () => {
  it("distinguishes voice replacement with no replacement song", async () => {
    mockGetJob.mockResolvedValue({ ...freshSmartJob, sourceProfile: "music", musicAudioMode: "replace_music_keep_voice" });
    renderView({ project: { ...project, sourceProfile: "music", musicAudioMode: "replace_music_keep_voice" } });
    expect(await screen.findByText("Keep voice, replace background music · voice only")).toBeInTheDocument();
  });
});

describe("WorkspaceView – stalled smart detection", () => {
  beforeEach(() => {
    vi.spyOn(Date, "now").mockReturnValue(REFERENCE_NOW);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("shows stalled callout for a Smart job with updatedAt > 90s ago", async () => {
    mockGetJob.mockResolvedValue(staleSmartJob);
    renderView();
    expect(await screen.findByText(/Smart processing appears stalled/i)).toBeInTheDocument();
    expect(screen.getByText(/not reported progress for over 90 seconds/i)).toBeInTheDocument();
    // Reassurance text
    expect(screen.getAllByText(/processing will continue in the engine/i).length).toBeGreaterThan(0);
  });

  it("ignores SSE updates for a different job or project", async () => {
    TestEventSource.instances = [];
    mockGetJob.mockResolvedValue(freshSmartJob);
    renderView();
    expect((await screen.findAllByText("Planning with provider")).length).toBeGreaterThan(0);
    const eventSource = TestEventSource.instances.at(-1);
    expect(eventSource).toBeDefined();
    const unrelated = { ...freshSmartJob, id: "other-job", projectId: "other-project", stageLabel: "Wrong job", updatedAt: "2026-08-13T00:01:00Z" };
    await act(async () => {
      eventSource?.onmessage?.({ data: JSON.stringify(unrelated) } as MessageEvent);
    });
    expect(screen.queryByText("Wrong job")).not.toBeInTheDocument();
    expect((await screen.findAllByText("Planning with provider")).length).toBeGreaterThan(0);
  });

  it("does not show stalled callout for a fresh Smart job", async () => {
    mockGetJob.mockResolvedValue(freshSmartJob);
    renderView();
    // stageLabel appears in both the status badge and job strip.
    expect((await screen.findAllByText("Planning with provider")).length).toBeGreaterThan(0);
    expect(screen.queryByText(/Smart processing appears stalled/i)).not.toBeInTheDocument();
  });

  it("does not show stalled callout for a stale Fast job", async () => {
    mockGetJob.mockResolvedValue(staleFastJob);
    renderView();
    expect((await screen.findAllByText("Planning with provider")).length).toBeGreaterThan(0);
    expect(screen.queryByText(/processing appears stalled/i)).not.toBeInTheDocument();
  });

  it("'Switch to fast local' calls the switch-fast control API", async () => {
    mockGetJob.mockResolvedValue(staleSmartJob);
    mockControlJob.mockResolvedValue({ ...staleSmartJob, processingMode: "fast" });
    renderView();
    expect(await screen.findByText(/Smart processing appears stalled/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Switch to fast local/i }));
    await waitFor(() => expect(mockControlJob).toHaveBeenCalledWith(staleSmartJob.id, "switch-fast"));
  });

  it("'Keep waiting' dismisses the callout", async () => {
    mockGetJob.mockResolvedValue(staleSmartJob);
    renderView();
    expect(await screen.findByText(/Smart processing appears stalled/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Keep waiting/i }));
    expect(screen.queryByText(/Smart processing appears stalled/i)).not.toBeInTheDocument();
  });

  it("'Stop & keep outputs' is not shown when no complete clips exist", async () => {
    mockGetJob.mockResolvedValue(staleSmartJob);
    renderView();
    expect(await screen.findByText(/Smart processing appears stalled/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Stop & keep outputs/i })).not.toBeInTheDocument();
  });

  it("'Stop & keep outputs' calls controlJob stop-keep when outputs exist", async () => {
    mockGetJob.mockResolvedValue(staleSmartJobWithOutputs);
    mockControlJob.mockResolvedValue(staleSmartJobWithOutputs);
    renderView();
    expect(await screen.findByText(/Smart processing appears stalled/i)).toBeInTheDocument();
    const stopBtn = screen.getByRole("button", { name: /Stop & keep outputs/i });
    expect(stopBtn).toBeInTheDocument();
    fireEvent.click(stopBtn);
    expect(mockControlJob).toHaveBeenCalledWith("j1", "stop-keep");
  });

  it("offers a retry when a YouTube import is stopped before progress is recorded", async () => {
    const youtubeProject = { ...project, id: "youtube-project", latestJobId: "youtube-job", sourceKind: "youtube" as const };
    // canRetryImport is the engine's own answer (it holds the import url and the
    // job is stopped), which is what the Workspace now renders the control from.
    const stoppedJob = { ...freshSmartJob, id: "youtube-job", projectId: youtubeProject.id, state: "cancelled_kept" as const, stage: "cancelled", stageLabel: "Stopped; completed outputs kept", canRetryImport: true };
    mockGetJob.mockResolvedValue(stoppedJob);
    mockControlJob.mockResolvedValue(stoppedJob);
    renderView({ project: youtubeProject });
    expect((await screen.findAllByRole("button", { name: "Retry import" })).length).toBe(2);
    expect(screen.getByText(/stopped before the download began/i)).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole("button", { name: "Retry import" })[0]);
    expect(mockControlJob).toHaveBeenCalledWith("youtube-job", "retry-import");
  });
});

// ---------------------------------------------------------------
describe("WorkspaceView – timeline removal", () => {
  it("does not render the layered timeline while preserving export selection", async () => {
    mockGetJob.mockResolvedValue(staleSmartJobWithOutputs);
    renderView();
    expect((await screen.findAllByText("Hello world")).length).toBeGreaterThan(0);
    expect(screen.queryByText("Layered timeline")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Include in export")).toBeInTheDocument();
  });
});

describe("WorkspaceView – processing checklist placement", () => {
  it("renders the vertical checklist before the lower workspace from API-provided steps", async () => {
    const withSteps: Job = {
      ...freshSmartJob,
      steps: [
        { id: "s1", label: "Source received", status: "complete", completedAt: "2026-08-13T00:00:00Z" },
        { id: "s2", label: "Video validated", status: "active", startedAt: "2026-08-13T00:00:00Z" },
      ],
    };
    mockGetJob.mockResolvedValue(withSteps);
    renderView();
    // The progress box is a dropdown: closed until "Show steps" is clicked.
    fireEvent.click(await screen.findByRole("button", { name: "Show steps" }));
    expect(await screen.findByRole("list", { name: "Short creation progress" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Short creation progress" })).toBeInTheDocument();
    expect(screen.getByText("Source received")).toBeInTheDocument();
    const checklist = document.querySelector(".checklist-panel")!;
    const lowerWorkspace = document.querySelector("[data-testid=\"lower-workspace\"]")!;
    expect(checklist.compareDocumentPosition(lowerWorkspace) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(checklist.querySelector(".process-checklist")).toBeInTheDocument();
    expect(checklist.querySelector("[aria-current=\"step\"]")).toHaveTextContent("In progress");
  });

  it("renders no checklist when the job has no steps", async () => {
    mockGetJob.mockResolvedValue(freshSmartJob);
    renderView();
    expect(await screen.findAllByText("Planning with provider")).toBeTruthy();
    expect(document.querySelector(".checklist-panel")).toBeNull();
  });

  const runningWithSteps: Job = {
    ...freshSmartJob,
    steps: [
      { id: "s1", label: "Source received", status: "complete", completedAt: "2026-08-13T00:00:00Z" },
      { id: "s2", label: "Video validated", status: "active", startedAt: "2026-08-13T00:00:00Z" },
    ],
  };

  it("puts the progress band inside the progress region, with no standalone band, when steps exist", async () => {
    mockGetJob.mockResolvedValue(runningWithSteps);
    renderView();
    const region = await screen.findByRole("region", { name: "Short creation progress" });
    expect(region.querySelector(".checklist-heading > .job-strip")).toHaveTextContent("Planning with provider");
    expect(document.querySelectorAll(".job-strip")).toHaveLength(1);
    expect(document.querySelector(".workspace-page > .job-strip")).toBeNull();
    expect(region).toHaveTextContent("Step 2 of 2");
    expect(screen.getByRole("button", { name: "Show steps" })).toHaveAttribute("aria-expanded", "false");
  });

  it("keeps the standalone band when the job has no steps", async () => {
    mockGetJob.mockResolvedValue(freshSmartJob);
    renderView();
    await screen.findAllByText("Planning with provider");
    expect(document.querySelector(".workspace-page > .job-strip")).not.toBeNull();
    expect(document.querySelector(".checklist-panel")).toBeNull();
  });

  it("shows no status chip in the header while the band is showing", async () => {
    mockGetJob.mockResolvedValue(runningWithSteps);
    renderView();
    await screen.findByRole("region", { name: "Short creation progress" });
    expect(document.querySelector(".workspace-controls .status")).toBeNull();
  });

  it("shows a status chip in the header once the job is complete, and no band", async () => {
    mockGetJob.mockResolvedValue({ ...runningWithSteps, state: "complete", stage: "done", stageLabel: "1 clip ready", progress: 100, steps: [{ id: "s1", label: "Source received", status: "complete", completedAt: "2026-08-13T00:00:00Z" }] });
    renderView();
    await waitFor(() => expect(document.querySelector(".workspace-controls .status")).toHaveTextContent("1 clip ready"));
    expect(document.querySelector(".job-strip")).toBeNull();
    expect(screen.getByText("1 of 1 complete")).toBeInTheDocument();
  });

  it("treats a partial run as finished: header chip, no band", async () => {
    mockGetJob.mockResolvedValue({ ...runningWithSteps, state: "partial", stage: "done", stageLabel: "1 of 2 clips ready", progress: 100, steps: [{ id: "s1", label: "Source received", status: "complete", completedAt: "2026-08-13T00:00:00Z" }] });
    renderView();
    await waitFor(() => expect(document.querySelector(".workspace-controls .status")).toHaveTextContent("1 of 2 clips ready"));
    expect(document.querySelector(".job-strip")).toBeNull();
  });

  it("opens the failed run's steps without a click", async () => {
    mockGetJob.mockResolvedValue({ ...runningWithSteps, state: "failed", stage: "failed", stageLabel: "Failed", steps: [{ id: "s2", label: "Video validated", status: "failed", detail: "Bad file" }] });
    renderView();
    expect(await screen.findByRole("list", { name: "Short creation progress" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Hide steps" })).toHaveAttribute("aria-expanded", "true");
  });

  it("toggles the header details panel, which holds the Business folder picker", async () => {
    mockListFolders.mockResolvedValue([
      { id: "unsorted", name: "Unsorted", parentId: null, description: "", color: null, archived: false, system: true, createdAt: "2026-01-01", updatedAt: "2026-01-01" },
      { id: "acme", name: "Acme Corp", parentId: null, description: "", color: null, archived: false, system: false, createdAt: "2026-01-01", updatedAt: "2026-01-01" },
    ]);
    mockGetJob.mockResolvedValue(runningWithSteps);
    renderView();
    const toggle = await screen.findByRole("button", { name: /Clip mode · serious/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveAttribute("aria-controls", "workspace-project-details");
    const details = document.getElementById("workspace-project-details")!;
    expect(details).toHaveAttribute("hidden");
    await waitFor(() => expect(details.querySelector("#workspace-business-folder")).not.toBeNull());
    expect(details.querySelector(".workspace-source-meta")).toHaveTextContent("test.mp4");
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(details).not.toHaveAttribute("hidden");
    fireEvent.click(toggle);
    expect(details).toHaveAttribute("hidden");
  });
});

// ---------------------------------------------------------------
describe("WorkspaceView – Media source tab", () => {
  const sourceAsset: LibraryAsset = {
    id: "source-asset", title: "Source footage", description: "", mediaType: "video/mp4", filename: "test.mp4",
    tags: [], triggers: [], aliases: [], negativeTriggers: [], policy: "neutral", protected: true,
    minSpacingSeconds: 0, maxUsesPerProject: 1, activeFrom: null, activeUntil: null,
    licence: "User supplied", attribution: "", contentHash: "source-hash", folderId: "unsorted",
    origin: "project-source", blobId: "source-blob", sourceProjectId: "p1", sourceJobId: "j1", sourceClipId: null,
    durationSeconds: 30, width: 1920, height: 1080, previewUrl: "/source-preview", aspectRatio: "16:9",
    publishedAt: "2026-08-13T00:00:00Z", brands: [], people: [], createdAt: "2026-08-13T00:00:00Z",
  };
  const clipAsset: LibraryAsset = { ...sourceAsset, id: "clip-asset", title: "Generated clip", filename: "cut-01.mp4", origin: "generated-clip", sourceClipId: "c1", previewUrl: "/clip-preview" };
  const unrelatedAsset: LibraryAsset = { ...sourceAsset, id: "other-asset", title: "Other project", sourceProjectId: "other", sourceJobId: "other-job", sourceClipId: "other-clip" };

  beforeEach(() => {
    vi.clearAllMocks();
    mockGetJob.mockResolvedValue(staleSmartJobWithOutputs);
    mockListAssets.mockResolvedValue([]);
  });

  it("provides accessible Transcript and Media tabs without mutating workspace state", async () => {
    renderView();
    const transcriptTab = await screen.findByRole("tab", { name: "Transcript" });
    const mediaTab = screen.getByRole("tab", { name: "Media" });
    expect(screen.getByRole("tablist", { name: "Source material" })).toBeInTheDocument();
    expect(transcriptTab).toHaveAttribute("aria-selected", "true");
    expect(mediaTab).toHaveAttribute("aria-selected", "false");
    expect(mockListAssets).not.toHaveBeenCalled();

    fireEvent.click(mediaTab);
    expect(mediaTab).toHaveAttribute("aria-selected", "true");
    expect(transcriptTab).toHaveAttribute("aria-selected", "false");
    expect(await screen.findByText("No project media yet")).toBeInTheDocument();
    expect(mockListAssets).toHaveBeenCalledWith();
    expect(mockControlJob).not.toHaveBeenCalled();
  });

  it("supports arrow-key tab navigation and caches repeated media visits", async () => {
    renderView();
    const transcriptTab = await screen.findByRole("tab", { name: "Transcript" });
    const mediaTab = screen.getByRole("tab", { name: "Media" });
    fireEvent.keyDown(transcriptTab, { key: "ArrowRight" });
    expect(mediaTab).toHaveFocus();
    expect(mediaTab).toHaveAttribute("aria-selected", "true");
    await screen.findByText("No project media yet");
    fireEvent.click(transcriptTab);
    fireEvent.click(mediaTab);
    expect(mockListAssets).toHaveBeenCalledTimes(1);
  });

  it("shows a loading state while reading project media", async () => {
    let resolveAssets: (assets: LibraryAsset[]) => void = () => undefined;
    mockListAssets.mockImplementation(() => new Promise((resolve) => { resolveAssets = resolve; }));
    renderView();
    fireEvent.click(await screen.findByRole("tab", { name: "Media" }));
    expect(await screen.findByText("Loading project media…")).toBeInTheDocument();
    resolveAssets([]);
    expect(await screen.findByText("No project media yet")).toBeInTheDocument();
  });

  it("shows only assets linked to this project or its clips", async () => {
    mockListAssets.mockResolvedValue([sourceAsset, clipAsset, unrelatedAsset]);
    renderView();
    fireEvent.click(await screen.findByRole("tab", { name: "Media" }));

    expect(await screen.findByText("Source footage")).toBeInTheDocument();
    expect(screen.getByText("Generated clip")).toBeInTheDocument();
    expect(screen.getByText("Generated clip · Clip 1")).toBeInTheDocument();
    expect(screen.queryByText("Other project")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Transcript" }));
    expect(screen.getAllByText("Hello world").length).toBeGreaterThan(0);
    expect(screen.getByText("0:00 / 0:10")).toBeInTheDocument();
  });

  it("renders a retryable media loading error", async () => {
    mockListAssets.mockRejectedValueOnce(new Error("Media service unavailable")).mockResolvedValueOnce([sourceAsset]);
    renderView();
    fireEvent.click(await screen.findByRole("tab", { name: "Media" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Media service unavailable");

    fireEvent.click(screen.getByRole("button", { name: /Retry/i }));
    expect(await screen.findByText("Source footage")).toBeInTheDocument();
    expect(mockListAssets).toHaveBeenCalledTimes(2);
  });
});

describe("WorkspaceView – publication metadata, Details rename, read-only captions", () => {
  const folders: LibraryFolder[] = [
    { id: "acme", name: "Acme Corp", parentId: null, description: "", color: null, archived: false, system: false, createdAt: "2026-01-01", updatedAt: "2026-01-01" },
    { id: "unsorted", name: "Unsorted", parentId: null, description: "", color: null, archived: false, system: true, createdAt: "2026-01-01", updatedAt: "2026-01-01" },
  ];

  const publishedJob: Job = {
    schemaVersion: 1, id: "j1", projectId: "p1", mode: "clip", state: "complete",
    stage: "done", stageLabel: "Complete", progress: 100,
    currentItem: 2, totalItems: 2, style: "serious", processingMode: "fast", hookTextEnabled: true,
    warnings: [], error: null,
    clips: [
      {
        id: "c1", index: 1, state: "complete", start: 0, end: 10, duration: 10,
        openingLine: "Hello world", score: null, selected: true, fallbackUsed: false,
        provenance: [],
        libraryAssetId: "asset-1", title: "Test — Cut 01", width: 1080, height: 1920,
        folderId: "acme", downloadUrl: "/api/v1/media/dl/one.mp4",
      },
      {
        id: "c2", index: 2, state: "complete", start: 0, end: 12, duration: 12,
        openingLine: "Second clip", score: null, selected: true, fallbackUsed: false,
        provenance: [],
        libraryAssetId: null, title: "Test — Cut 02", width: 1080, height: 1920,
        folderId: "acme", downloadUrl: undefined,
      },
    ],
    beats: [], steps: [],
    createdAt: "2026-08-13T00:00:00Z", updatedAt: "2026-08-13T00:00:00Z",
  };

  beforeEach(() => {
    mockListFolders.mockResolvedValue(folders);
    mockGetJob.mockResolvedValue(publishedJob);
  });

  it("shows persisted batch counts and reduction explanation", async () => {
    mockGetJob.mockResolvedValue({ ...publishedJob, batchMode: "high_volume", effectiveTarget: 300,
      capExplanation: "Requested 500 outputs. This source is under 30 minutes, so this batch is limited to 300 outputs.",
      plannedCount: 275, successfulCount: 264, clips: publishedJob.clips });
    renderView({ project: { ...project, batchMode: "high_volume", requestedCount: 500, effectiveTarget: 300 } });
    const summary = await screen.findByRole("region", { name: "High-volume batch counts" });
    expect(summary).toHaveTextContent("500 requested · 300 effective · 275 planned · 264 successful");
    expect(summary).toHaveTextContent("limited to 300 outputs");
  });

  it("does not claim zero planned or successful outputs before the job loads", () => {
    mockGetJob.mockImplementation(() => new Promise(() => {}));
    renderView({ project: { ...project, batchMode: "high_volume", requestedCount: 500, effectiveTarget: 300 } });
    const summary = screen.getByRole("region", { name: "High-volume batch counts" });
    expect(summary).toHaveTextContent("500 requested · 300 effective · loading counts…");
    expect(summary).not.toHaveTextContent("0 planned");
  });

  it("exports all 500 selected completed outputs by their real clip ids", async () => {
    const clips = Array.from({ length: 500 }, (_, index) => ({
      ...publishedJob.clips[0], id: `high-volume-${index + 1}`, index: index + 1,
      title: `Output ${index + 1}`, libraryAssetId: null, downloadUrl: undefined,
    }));
    mockGetJob.mockResolvedValue({ ...publishedJob, batchMode: "high_volume", effectiveTarget: 500,
      plannedCount: 500, successfulCount: 500, clips });
    vi.mocked(createZip).mockResolvedValue({ downloadUrl: "/api/v1/exports/batch.zip", filename: "batch.zip" });
    renderView({ project: { ...project, batchMode: "high_volume", requestedCount: 500, effectiveTarget: 500 } });

    const exportButton = await screen.findByRole("button", { name: /Download ZIP 500/ });
    fireEvent.click(exportButton);
    await waitFor(() => expect(createZip).toHaveBeenCalledWith("j1", clips.map((clip) => clip.id)));
    expect(vi.mocked(createZip).mock.calls[0][1]).toHaveLength(500);
  }, 60_000);

  it("shows Saved to Library only for server-confirmed linked clips", async () => {
    renderView();
    expect(await screen.findByText("Test — Cut 01")).toBeInTheDocument();
    const badges = screen.getAllByText("Saved to Library");
    expect(badges).toHaveLength(1);
    // Badge appears inside the first clip's tile
    expect(badges[0].closest(".clip-tile")?.classList.contains("active")).toBeTruthy();
    // Second clip tile has no badge
    const tiles = document.querySelectorAll(".clip-tile");
    expect(tiles[1].querySelector(".saved-badge")).toBeNull();
  });

  it("shows title, duration, dimensions, and folder on ready cards", async () => {
    renderView();
    expect(await screen.findByText("Test — Cut 01")).toBeInTheDocument();
    expect(screen.getByText("Test — Cut 02")).toBeInTheDocument();
    expect(screen.getByText(/0:10 · 9:16 · 1080 × 1920 px · Acme Corp/)).toBeInTheDocument();
    expect(screen.getByText(/0:12 · 9:16 · 1080 × 1920 px · Acme Corp/)).toBeInTheDocument();
  });

  it("board header includes the saved-to-Library count", async () => {
    renderView();
    expect(await screen.findByText(/2 planned · 2 ready · 1 saved to Library/)).toBeInTheDocument();
  });

  it("Preview button selects the clip in the viewer", async () => {
    renderView();
    expect(await screen.findByText("0:00 / 0:10")).toBeInTheDocument();
    const previewBtns = screen.getAllByRole("button", { name: "Preview" });
    expect(previewBtns).toHaveLength(2);
    fireEvent.click(previewBtns[1]);
    await waitFor(() => expect(screen.getByText("0:00 / 0:12")).toBeInTheDocument());
  });

  it("Download link appears when clip has downloadUrl and is complete", async () => {
    renderView();
    expect(await screen.findByText("Test — Cut 01")).toBeInTheDocument();
    const links = screen.getAllByRole("link", { name: /Download/i });
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute("href", "/api/v1/media/dl/one.mp4");
  });

  it("shows a retryable preview placeholder when the video thumbnail fails to load", async () => {
    renderView();
    expect(await screen.findByText("Test — Cut 01")).toBeInTheDocument();
    await waitFor(() => expect(document.querySelector<HTMLVideoElement>(".clip-thumbnail")).toBeTruthy());
    const video = document.querySelector<HTMLVideoElement>(".clip-thumbnail");
    expect(video?.src).toContain("/api/v1/media/dl/one.mp4");
    fireEvent.error(video!);
    expect(screen.getByRole("button", { name: "Retry preview" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry preview" }));
    expect(document.querySelector(".clip-thumbnail")).toBeTruthy();
  });

  it("shows a finished clip as its still, reading the video only when the still is gone", async () => {
    const job = await mockGetJob("j1");
    mockGetJob.mockResolvedValue({ ...job, clips: [{ ...job.clips[0], thumbnailUrl: "/signed/one.jpg" }, ...job.clips.slice(1)] });
    renderView();
    const still = await screen.findByRole("img", { name: "Still from clip 1" });
    expect(still).toHaveAttribute("src", "/signed/one.jpg");
    const thumb = still.closest(".clip-thumb")!;
    expect(thumb.querySelector("video")).toBeNull();
    fireEvent.error(still);
    expect(thumb.querySelector("video")).toHaveAttribute("src", "/api/v1/media/dl/one.mp4");
  });

  it("moves the clock while a clip plays without redrawing the clip board", async () => {
    const job = await mockGetJob("j1");
    let reads = 0;
    const first = { ...job.clips[0] };
    Object.defineProperty(first, "youtubeDescription", { enumerable: true, get: () => { reads += 1; return "Watched line"; } });
    mockGetJob.mockResolvedValue({ ...job, clips: [first, ...job.clips.slice(1)] });
    renderView();
    const clock = await screen.findByText("0:00 / 0:10");
    const video = await waitFor(() => { const element = document.querySelector<HTMLVideoElement>(".viewer-frame video"); expect(element).toBeTruthy(); return element!; });
    // Settle the loading state first; the first tick is allowed to clear it.
    fireEvent(video, new Event("timeupdate"));
    const before = reads;
    expect(before).toBeGreaterThan(0);
    for (const seconds of [3, 4, 5]) { Object.defineProperty(video, "currentTime", { configurable: true, value: seconds }); fireEvent(video, new Event("timeupdate")); }
    expect(clock).toHaveTextContent("0:05 / 0:10");
    expect(reads).toBe(before);
  });

  it("says what an unfinished clip is doing and where in the recording it starts", async () => {
    const job = await mockGetJob("j1");
    const planned = { ...job.clips[1], state: "queued" as const, start: 655, end: 700, duration: 45, libraryAssetId: null, downloadUrl: undefined, previewUrl: undefined, outputName: null };
    mockGetJob.mockResolvedValue({ ...job, clips: [job.clips[0], planned] });
    renderView();
    const tile = (await screen.findByText("0:45 from 10:55")).closest<HTMLElement>(".clip-tile")!;
    expect(tile.querySelector(".clip-note")).toHaveTextContent("Waiting");
    expect(tile.querySelector("img, video")).toBeNull();
  });

  it("Details panel replaces Inspector, captions are read-only, helper text present", async () => {
    renderView();
    expect(await screen.findByText("Test — Cut 01")).toBeInTheDocument();
    // No "Inspector" heading
    expect(screen.queryByText("Inspector")).not.toBeInTheDocument();
    // "Details" heading exists
    expect(screen.getByText("Details")).toBeInTheDocument();
    // Preview/review helper text
    expect(screen.getByText(/Review and download finished clips here/)).toBeInTheDocument();
    // Read-only caption preset
    fireEvent.click(screen.getByRole("button", { name: /captions/i }));
    expect(screen.getAllByText("Read-only")).toHaveLength(2);
    expect(screen.getByText("Editorial highlight")).toBeInTheDocument();
    expect(screen.getByText("Minimal · High contrast box")).toBeInTheDocument();
    expect(screen.getByText("AI hook text", { selector: "label" })).toBeInTheDocument();
    expect(screen.getByText("Not generated")).toBeInTheDocument();
    // No select inside the inspector content
    const inspectorContent = document.querySelector(".inspector-content");
    expect(inspectorContent?.querySelector("select")).toBeNull();
  });

  it("shows only AI-hook-unavailable warnings when an enabled hook was not generated", async () => {
    mockGetJob.mockResolvedValue({ ...publishedJob, warnings: ["AI hook text unavailable: OpenRouter timed out.", "A separate render warning."] });
    renderView();
    fireEvent.click(screen.getByRole("button", { name: /captions/i }));
    expect(await screen.findByText("Not generated")).toBeInTheDocument();
    expect(screen.getAllByText("AI hook text unavailable: OpenRouter timed out.")).toHaveLength(2);
    const hookSection = screen.getByText("AI hook text", { selector: "label" }).closest(".inspector-section");
    expect(hookSection).toHaveTextContent("AI hook text unavailable: OpenRouter timed out.");
    expect(hookSection).not.toHaveTextContent("A separate render warning.");
  });

  it("hides the hook section when the job did not enable hook text", async () => {
    mockGetJob.mockResolvedValue({ ...publishedJob, hookTextEnabled: false });
    renderView();
    fireEvent.click(screen.getByRole("button", { name: /captions/i }));
    expect(await screen.findByText("Editorial highlight")).toBeInTheDocument();
    expect(screen.queryByText("AI hook text")).not.toBeInTheDocument();
    expect(screen.queryByText("Not generated")).not.toBeInTheDocument();
  });

  it("no timeline as before", async () => {
    renderView();
    expect(await screen.findByText("Test — Cut 01")).toBeInTheDocument();
    expect(screen.queryByText("Layered timeline")).not.toBeInTheDocument();
    // Both ready clips keep their non-destructive include-in-export checkboxes
    expect(screen.getAllByLabelText("Include in export")).toHaveLength(2);
  });
});

describe("WorkspaceView – output aspect ratio presentation", () => {
  const cases = [
    [1080, 1080, "1:1"],
    [1920, 1080, "16:9"],
    [1080, 1920, "9:16"],
    [1080, 1350, "4:5"],
  ] as const;

  beforeEach(() => {
    vi.clearAllMocks();
    mockListFolders.mockResolvedValue([]);
  });

  it.each(cases)("uses %s×%s consistently in the viewer and clip metadata", async (width, height, aspect) => {
    const ratioJob: Job = {
      ...responsiveJob,
      clips: [{ ...responsiveJob.clips[0], width, height }],
    };
    mockGetJob.mockResolvedValue(ratioJob);
    renderView({ project: { ...project, latestJobId: ratioJob.id } });

    expect(await screen.findByText(`Output · ${aspect}`)).toBeInTheDocument();
    const frame = document.querySelector(".viewer-frame");
    expect(frame).toHaveAttribute("data-output-aspect-ratio", aspect);
    const [aspectWidth, aspectHeight] = aspect.split(":");
    expect(frame).toHaveStyle({ aspectRatio: `${aspectWidth} / ${aspectHeight}` });
    expect(screen.getByText(new RegExp(`0:10 · ${aspect} · ${width} × ${height} px`))).toBeInTheDocument();
    expect(screen.queryByText(`Output · ${aspect === "9:16" ? "1:1" : "9:16"}`)).not.toBeInTheDocument();
  });

  it("falls back to the job content format for a legacy clip without output metadata", async () => {
    const legacyJob: Job = { ...responsiveJob, contentFormat: "long", clips: [{ ...responsiveJob.clips[0], width: null, height: null }] };
    mockGetJob.mockResolvedValue(legacyJob);
    renderView({ project: { ...project, latestJobId: legacyJob.id } });

    expect(await screen.findByText("Output · 16:9")).toBeInTheDocument();
    expect(screen.getByText(/0:10 · 16:9 · dimensions unavailable/)).toBeInTheDocument();
  });

  it("shows the engine-offline state instead of waiting forever for the current job", async () => {
    mockGetJob.mockRejectedValue(new Error("engine unavailable"));
    renderView();

    expect(await screen.findByText("Waiting for the local engine — progress is preserved.")).toBeInTheDocument();
    expect(screen.queryByText("Loading…")).not.toBeInTheDocument();
    expect(screen.queryByText("Loading project…")).not.toBeInTheDocument();
  });

  it("gives the viewer the output shape the jobs list already has while the full job loads", () => {
    mockGetJob.mockReturnValue(new Promise(() => undefined));
    renderView({ knownJob: { ...responsiveJob, clips: [{ ...responsiveJob.clips[0], width: 1080, height: 1080 }] } });

    expect(screen.getByText("Loading project…")).toBeInTheDocument();
    expect(screen.getByText("Output · 1:1")).toBeInTheDocument();
  });

  it("shows a failed or running project's status from the jobs list, with its buttons off until the project loads", async () => {
    const failed: Job = { ...responsiveJob, state: "failed", error: "The render stopped.", clips: [{ ...responsiveJob.clips[0], state: "failed" }] };
    let arrive: (job: Job) => void = () => undefined;
    mockGetJob.mockReturnValue(new Promise<Job>((resolve) => { arrive = resolve; }));
    const { unmount } = renderView({ knownJob: failed });
    expect(screen.getByText("Loading project…")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("The render stopped.");
    expect(screen.getByRole("button", { name: "Retry failed work" })).toBeDisabled();
    await act(async () => arrive(failed));
    expect(screen.getByRole("button", { name: "Retry failed work" })).toBeEnabled();
    unmount();

    mockGetJob.mockReturnValue(new Promise(() => undefined));
    renderView({ knownJob: { ...responsiveJob, state: "active", stageLabel: "Rendering", clips: [] } });
    expect(screen.getByRole("button", { name: "Pause" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Stop & keep" })).toBeDisabled();
    expect(document.querySelectorAll(".job-strip")).toHaveLength(1);
    expect(document.querySelector(".processing-state")).toBeInTheDocument();
  });

  it("holds the viewer's place for a finished clip of a running project, and keeps its counts when the engine is away", async () => {
    mockGetJob.mockRejectedValue(new Error("engine unavailable"));
    const score = { hook: 80, coherence: 70, ending: 60, energy: 50, practicalValue: 40, visualPotential: 30, completeness: 90, penalties: 0, llmContribution: null, total: 72, explanation: "A clear opening line." };
    renderView({ knownJob: { ...responsiveJob, state: "active", stageLabel: "Rendering", clips: [{ ...responsiveJob.clips[0], score }] } });
    expect(screen.getByText("A clear opening line.")).toBeInTheDocument();
    expect(screen.getByText("Loading project…")).toBeInTheDocument();
    expect(document.querySelector(".processing-state")).not.toBeInTheDocument();
    expect(await screen.findByText("Waiting for the local engine — progress is preserved.")).toBeInTheDocument();
    expect(screen.getByText("1 planned · 1 ready")).toBeInTheDocument();
    expect(screen.queryByText("Candidates appear here after local transcription and selection.")).not.toBeInTheDocument();
  });

  it("treats a project without a submitted job as loaded", () => {
    renderView({ project: { ...project, latestJobId: null } });

    expect(screen.queryByText("Loading…")).not.toBeInTheDocument();
    expect(screen.queryByText("Loading project…")).not.toBeInTheDocument();
    expect(screen.getByText("Candidates appear here after local transcription and selection.")).toBeInTheDocument();
  });

  it("hides the old project's clip and preview until the new job snapshot arrives", async () => {
    TestEventSource.instances = [];
    let resolveLandscape!: (job: Job) => void;
    mockGetJob
      .mockResolvedValueOnce(responsiveJob)
      .mockImplementationOnce(() => new Promise<Job>((resolve) => { resolveLandscape = resolve; }));

    const { rerender } = renderView();
    expect(await screen.findByText("Output · 9:16")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(document.querySelector(".viewer-stage video")).toBeInTheDocument());
    const oldEvents = TestEventSource.instances.at(-1);

    const landscapeProject: Project = {
      ...project, id: "project-landscape", name: "Landscape project", latestJobId: "landscape-job",
      contentFormat: "long",
    };
    rerender(<WorkspaceView project={landscapeProject} hasSelectedProvider providersLoaded onConfigureProviders={vi.fn()} onProjectUpdated={vi.fn(async () => undefined)} onGoProjects={vi.fn()} />);

    expect(screen.getByRole("heading", { name: "Landscape project" })).toBeInTheDocument();
    expect(screen.queryByText("Test — Cut 01")).not.toBeInTheDocument();
    expect(document.querySelector(".viewer-stage video")).not.toBeInTheDocument();
    expect(screen.getByText("Output · 16:9")).toBeInTheDocument();

    await act(async () => {
      oldEvents?.onmessage?.({ data: JSON.stringify(responsiveJob) } as MessageEvent);
    });
    expect(screen.queryByText("Test — Cut 01")).not.toBeInTheDocument();
    expect(document.querySelector(".viewer-stage video")).not.toBeInTheDocument();

    const landscapeJob: Job = {
      ...responsiveJob, id: "landscape-job", projectId: landscapeProject.id, contentFormat: "long",
      clips: [{ ...responsiveJob.clips[0], id: "landscape-clip", width: 1920, height: 1080, downloadUrl: "/landscape.mp4" }],
    };
    await act(async () => { resolveLandscape(landscapeJob); });
    expect(await screen.findByText(/1920 × 1080 px/)).toBeInTheDocument();
    await waitFor(() => expect(document.querySelector(".viewer-stage video")).toHaveAttribute("src", "/landscape.mp4"));
  });

  it("ignores a late clip-selection response from the previous project", async () => {
    TestEventSource.instances = [];
    let resolveSelection!: (job: Job) => void;
    let resolveLandscape!: (job: Job) => void;
    mockGetJob
      .mockResolvedValueOnce(responsiveJob)
      .mockImplementationOnce(() => new Promise<Job>((resolve) => { resolveLandscape = resolve; }));
    vi.mocked(setClipSelection).mockImplementationOnce(() => new Promise<Job>((resolve) => { resolveSelection = resolve; }));

    const { rerender } = renderView();
    await waitFor(() => expect(document.querySelector('[data-clip-id="c1"]')).toBeInTheDocument());
    fireEvent.click(screen.getByLabelText("Include in export"));
    await waitFor(() => expect(setClipSelection).toHaveBeenCalledWith("j1", []));

    const landscapeProject: Project = {
      ...project, id: "project-landscape", name: "Landscape project", latestJobId: "landscape-job", contentFormat: "long",
    };
    rerender(<WorkspaceView project={landscapeProject} hasSelectedProvider providersLoaded onConfigureProviders={vi.fn()} onProjectUpdated={vi.fn(async () => undefined)} onGoProjects={vi.fn()} />);
    const landscapeJob: Job = {
      ...responsiveJob, id: "landscape-job", projectId: landscapeProject.id, contentFormat: "long",
      clips: [{ ...responsiveJob.clips[0], id: "landscape-clip", width: 1920, height: 1080, downloadUrl: "/landscape.mp4" }],
    };
    await act(async () => { resolveLandscape(landscapeJob); });
    expect(await screen.findByText(/1920 × 1080 px/)).toBeInTheDocument();

    await act(async () => { resolveSelection({ ...responsiveJob, clips: [] }); });
    expect(screen.getByRole("heading", { name: "Landscape project" })).toBeInTheDocument();
    expect(document.querySelector('[data-clip-id="landscape-clip"]')).toBeInTheDocument();
    expect(document.querySelector('[data-clip-id="c1"]')).not.toBeInTheDocument();
    expect(screen.getByText(/1920 × 1080 px/)).toBeInTheDocument();
    expect(document.querySelector(".viewer-frame")).toHaveAttribute("data-output-aspect-ratio", "16:9");
  });
});

describe("WorkspaceView – stable responsive media controls", () => {
  afterEach(() => vi.useRealTimers());

  beforeEach(() => {
    vi.clearAllMocks();
    mockListFolders.mockResolvedValue([]);
    mockGetJob.mockResolvedValue(responsiveJob);
    Object.defineProperty(HTMLMediaElement.prototype, "play", { configurable: true, value: vi.fn().mockResolvedValue(undefined) });
    Object.defineProperty(HTMLMediaElement.prototype, "pause", { configurable: true, value: vi.fn() });
  });

  it("loads the selected output with a visible, responsive main player", async () => {
    renderView();
    const video = await waitFor(() => {
      const element = document.querySelector<HTMLVideoElement>(".viewer-frame video");
      expect(element).toBeTruthy();
      return element;
    });
    expect(video).toHaveAttribute("preload", "auto");
    expect(video).toHaveAttribute("playsinline");
    fireEvent.loadedMetadata(video!);
    expect(screen.queryByText("Loading preview…")).not.toBeInTheDocument();
  });

  it("leaves playback alone when K is pressed in a dialog on top", async () => {
    renderView();
    await waitFor(() => expect(document.querySelector(".viewer-frame video")).toBeTruthy());
    const play = vi.mocked(HTMLMediaElement.prototype.play);
    play.mockClear();
    const dialog = document.createElement("div");
    dialog.setAttribute("aria-modal", "true");
    document.body.append(dialog);
    fireEvent.keyDown(dialog, { key: "k" });
    expect(play).not.toHaveBeenCalled();
    dialog.remove();
    fireEvent.keyDown(document.body, { key: "k" });
    await waitFor(() => expect(play).toHaveBeenCalled());
  });

  it("bounds media-error retries and returns to an actionable Play state", async () => {
    renderView();
    const video = await waitFor(() => {
      const element = document.querySelector<HTMLVideoElement>(".viewer-frame video");
      expect(element).toBeTruthy();
      return element;
    });
    fireEvent.error(video!);
    fireEvent.error(video!);
    expect(await screen.findByRole("alert")).toHaveTextContent("This clip could not be loaded");
    expect(screen.getByRole("button", { name: "Retry preview" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Play" })).toBeInTheDocument();
  });

  it("detects a sustained frozen clock, offers explicit muted recovery, and does not reload the source", async () => {
    renderView();
    const video = await waitFor(() => {
      const element = document.querySelector<HTMLVideoElement>(".viewer-frame video");
      expect(element).toBeTruthy();
      return element!;
    });
    let currentTime = 0;
    Object.defineProperties(video, {
      paused: { configurable: true, get: () => false },
      ended: { configurable: true, get: () => false },
      readyState: { configurable: true, get: () => 4 },
      currentTime: { configurable: true, get: () => currentTime, set: (value: number) => { currentTime = value; } },
      play: { configurable: true, value: vi.fn().mockResolvedValue(undefined) },
      pause: { configurable: true, value: vi.fn() },
      load: { configurable: true, value: vi.fn() },
    });
    vi.useFakeTimers();
    fireEvent.playing(video);
    expect(screen.getByRole("button", { name: "Pause" })).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(2_750); });
    expect(screen.getByRole("alert")).toHaveTextContent("Playback could not start with this browser’s audio output.");
    expect(screen.getByRole("button", { name: "Play" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry playback" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Play muted" })).toBeInTheDocument();
    expect(video.load).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Retry playback" }));
    await act(async () => {});
    expect(video.play).toHaveBeenCalledTimes(1);
    expect(video.load).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(2_750); });
    fireEvent.click(screen.getByRole("button", { name: "Play muted" }));
    await act(async () => {});
    expect(video.muted).toBe(true);
    expect(video.play).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("does not classify advancing playback or transient buffering as stalled", async () => {
    renderView();
    const video = await waitFor(() => {
      const element = document.querySelector<HTMLVideoElement>(".viewer-frame video");
      expect(element).toBeTruthy();
      return element!;
    });
    let currentTime = 0;
    let readyState = 4;
    Object.defineProperties(video, {
      paused: { configurable: true, get: () => false },
      ended: { configurable: true, get: () => false },
      readyState: { configurable: true, get: () => readyState },
      currentTime: { configurable: true, get: () => currentTime },
    });
    vi.useFakeTimers();
    fireEvent.playing(video);
    await act(async () => { currentTime = 0.5; await vi.advanceTimersByTimeAsync(500); currentTime = 1; await vi.advanceTimersByTimeAsync(2_500); });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    readyState = 2;
    await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.pause(video);
    await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("cancels watchdogs after pause, end, source reset, and unmount", async () => {
    const view = renderView();
    const video = await waitFor(() => {
      const element = document.querySelector<HTMLVideoElement>(".viewer-frame video");
      expect(element).toBeTruthy();
      return element!;
    });
    Object.defineProperties(video, {
      paused: { configurable: true, get: () => false },
      ended: { configurable: true, get: () => false },
      readyState: { configurable: true, get: () => 4 },
      currentTime: { configurable: true, get: () => 0 },
    });
    vi.useFakeTimers();
    for (const event of ["pause", "ended", "emptied"]) {
      fireEvent.playing(video);
      fireEvent(video, new Event(event));
      await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    }
    fireEvent.playing(video);
    view.unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
  });

  it("exposes editable metadata, separate copy actions, and generation state in the inspector", async () => {
    const clip = { ...responsiveJob.clips[0], title: "An accurate title", youtubeDescription: "A concise description of the clip's actual subject.", youtubeMetadataRevision: 2, youtubeMetadataStatus: "generated" as const, transcriptExcerpt: "This is the saved transcript content for this completed clip." };
    const job = { ...responsiveJob, clips: [clip] };
    mockGetJob.mockResolvedValue(job);
    mockListAssets.mockResolvedValue([]);
    mockListFolders.mockResolvedValue([]);
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    const updated = { ...job, clips: [{ ...clip, title: "Edited title", youtubeMetadataRevision: 3 }] };
    vi.mocked(updateYoutubeMetadata).mockResolvedValue(updated);
    vi.mocked(generateYoutubeMetadata).mockResolvedValue(job);
    renderView();
    fireEvent.click(await screen.findByRole("button", { name: "YouTube" }));
    expect(await screen.findByLabelText("YouTube title")).toHaveValue("An accurate title");
    expect(screen.getByLabelText("YouTube short description")).toHaveValue("A concise description of the clip's actual subject.");
    expect(screen.getByText(/Suggested metadata generated/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Copy title" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("An accurate title"));
    fireEvent.click(screen.getByRole("button", { name: "Copy description" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("A concise description of the clip's actual subject."));
    fireEvent.change(screen.getByLabelText("YouTube title"), { target: { value: "Edited title" } });
    fireEvent.click(screen.getByRole("button", { name: "Save edits" }));
    await waitFor(() => expect(updateYoutubeMetadata).toHaveBeenCalledWith("j1", clip.id, "Edited title", clip.youtubeDescription, 2));
    expect(screen.getByRole("button", { name: "Regenerate" })).toBeInTheDocument();
  });

  it("preserves a dirty draft across server updates and saves against its original revision", async () => {
    const clip = { ...responsiveJob.clips[0], title: "Saved title", youtubeDescription: "Saved description", youtubeMetadataRevision: 2, transcriptExcerpt: "Saved transcript." };
    const job = { ...responsiveJob, clips: [clip] };
    mockGetJob.mockResolvedValue(job);
    mockListAssets.mockResolvedValue([]);
    mockListFolders.mockResolvedValue([]);
    vi.mocked(setClipSelection).mockResolvedValue({ ...job, clips: [{ ...clip, selected: false, title: "Remote title", youtubeMetadataRevision: 3 }] });
    vi.mocked(updateYoutubeMetadata).mockResolvedValue(job);
    renderView();
    fireEvent.click(await screen.findByRole("button", { name: "YouTube" }));
    fireEvent.change(await screen.findByLabelText("YouTube title"), { target: { value: "My unsaved draft" } });
    fireEvent.click(screen.getByLabelText("Include in export"));
    await waitFor(() => expect(screen.getByLabelText("YouTube title")).toHaveValue("My unsaved draft"));
    fireEvent.click(screen.getByRole("button", { name: "Save edits" }));
    await waitFor(() => expect(updateYoutubeMetadata).toHaveBeenCalledWith("j1", clip.id, "My unsaved draft", "Saved description", 2));
  });

  it("refreshes a clean metadata draft when publication fills its title at the same revision", async () => {
    const clip = { ...responsiveJob.clips[0], title: null, youtubeMetadataRevision: 0 };
    const job = { ...responsiveJob, clips: [clip] };
    const published = { ...job, clips: [{ ...clip, title: "Published fallback title", libraryAssetId: "asset-1" }] };
    mockGetJob.mockResolvedValue(job);
    mockListAssets.mockResolvedValue([]);
    mockListFolders.mockResolvedValue([]);
    vi.mocked(setClipSelection).mockResolvedValue(published);
    renderView();
    fireEvent.click(await screen.findByRole("button", { name: "YouTube" }));
    expect(await screen.findByLabelText("YouTube title")).toHaveValue("");
    fireEvent.click(screen.getByLabelText("Include in export"));
    await waitFor(() => expect(screen.getByLabelText("YouTube title")).toHaveValue("Published fallback title"));
  });

  it("does not put a generated result into the editor after the user selects another clip", async () => {
    const first = { ...responsiveJob.clips[0], id: "clip-a", index: 1, title: null, transcriptExcerpt: "Transcript for the first completed clip." };
    const second = { ...responsiveJob.clips[0], id: "clip-b", index: 2, title: "Clip B title", transcriptExcerpt: "Transcript for the second completed clip." };
    const job = { ...responsiveJob, processingMode: "smart" as const, contentFormat: "short" as const, clips: [first, second] };
    let resolveGeneration!: (value: Job) => void;
    vi.mocked(generateYoutubeMetadata).mockReturnValue(new Promise((resolve) => { resolveGeneration = resolve; }));
    mockGetJob.mockResolvedValue(job);
    mockListAssets.mockResolvedValue([]);
    mockListFolders.mockResolvedValue([]);
    renderView();
    fireEvent.click(await screen.findByRole("button", { name: "YouTube" }));
    fireEvent.click(await screen.findByRole("button", { name: "Generate metadata" }));
    await waitFor(() => expect(generateYoutubeMetadata).toHaveBeenCalledWith("j1", first.id, false));
    const tiles = document.querySelectorAll(".clip-tile");
    fireEvent.click(tiles[1]);
    await waitFor(() => expect(screen.getByLabelText("YouTube title")).toHaveValue("Clip B title"));
    await act(async () => resolveGeneration({ ...job, clips: [{ ...first, title: "Generated A title", youtubeDescription: "Generated A description", youtubeMetadataRevision: 1 }, second] }));
    expect(screen.getByLabelText("YouTube title")).toHaveValue("Clip B title");
  });

  it("uses the main player's play, pause, and mute controls", async () => {
    renderView();
    const video = await waitFor(() => {
      const element = document.querySelector<HTMLVideoElement>(".viewer-frame video");
      expect(element).toBeTruthy();
      return element;
    });
    const playMethod = vi.fn().mockResolvedValue(undefined);
    const pauseMethod = vi.fn();
    Object.defineProperty(video!, "paused", { configurable: true, value: true });
    Object.defineProperty(video!, "play", { configurable: true, value: playMethod });
    Object.defineProperty(video!, "pause", { configurable: true, value: pauseMethod });
    const viewer = video!.closest(".viewer-panel")!;
    expect(viewer.querySelector<HTMLButtonElement>(".play-button")).toHaveAttribute("aria-label", "Play");
    fireEvent.click(viewer.querySelector<HTMLButtonElement>(".play-button")!);
    await waitFor(() => expect(playMethod).toHaveBeenCalled());
    Object.defineProperty(video!, "paused", { configurable: true, value: false });
    fireEvent(video!, new Event("playing"));
    await waitFor(() => expect(viewer.querySelector<HTMLButtonElement>(".play-button")).toHaveAttribute("aria-label", "Pause"));
    fireEvent.click(viewer.querySelector<HTMLButtonElement>("[aria-label='Mute preview']")!);
    expect(video?.muted).toBe(true);
    fireEvent.click(viewer.querySelector<HTMLButtonElement>(".play-button")!);
    expect(pauseMethod).toHaveBeenCalled();
  });
});
describe("WorkspaceView – Music presentation details", () => {
  const musicJob: Job = {
    ...responsiveJob, sourceProfile: "music",
    musicPresentation: { version: 1, subtitleTheme: "handwritten_stack", lyricAnimation: "word_build", hookTextFormat: "white_banner" },
    musicTopText: "Exact hook line",
  };

  it("shows the saved typography, motion and hook format read-only", async () => {
    mockGetJob.mockResolvedValue(musicJob);
    renderView({ project: { ...project, sourceProfile: "music" } });
    fireEvent.click(await screen.findByRole("button", { name: "Captions" }));
    const summary = screen.getByLabelText("Music presentation");
    expect(summary).toHaveTextContent("Handwritten stack");
    expect(summary).toHaveTextContent("Word build");
    expect(summary).toHaveTextContent("Exact hook line");
    expect(summary).toHaveTextContent("White banner");
    expect(summary).toHaveTextContent("Read-only");
    expect(summary.querySelector("input, select, button")).toBeNull();
  });

  it("resolves omitted options to Original and Plain, and hides the format when there is no hook", async () => {
    mockGetJob.mockResolvedValue({ ...musicJob, musicPresentation: { version: 1, subtitleTheme: "warm" }, musicTopText: null });
    renderView({ project: { ...project, sourceProfile: "music" } });
    fireEvent.click(await screen.findByRole("button", { name: "Captions" }));
    const summary = screen.getByLabelText("Music presentation");
    expect(summary).toHaveTextContent("Warm highlight");
    expect(summary).toHaveTextContent("Original");
    expect(summary).toHaveTextContent("Off");
    expect(summary).not.toHaveTextContent("Hook format");
  });

  it("is not shown for Speech jobs", async () => {
    mockGetJob.mockResolvedValue(responsiveJob);
    renderView();
    fireEvent.click(await screen.findByRole("button", { name: "Captions" }));
    expect(screen.queryByLabelText("Music presentation")).not.toBeInTheDocument();
  });
});
