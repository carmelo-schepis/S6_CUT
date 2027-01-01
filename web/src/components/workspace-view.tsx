import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent } from "react";
import { AlertTriangle, Captions, Check, ChevronDown, Clock, Copy, Download, Eye, FileText, Film, Pause, Play, RefreshCw, RotateCcw, RotateCw, SlidersHorizontal, Sparkles, Square, Volume2, Zap } from "lucide-react";
import { changeProjectFolder, controlJob, createZip, generateYoutubeMetadata, getJob, jobEventsUrl, listAssets, listFolders, readableError, regenerateSourceOnly, retryClip, setClipSelection, updateYoutubeMetadata } from "../api";
import { emitLibraryChanged } from "../library-sync";
import { jobSchema, type Clip, type Job, type LibraryAsset, type LibraryFolder, type Project } from "../types";
import { Button, EmptyState, Field, IconButton, Message, Progress, Skeleton, StatusBadge, WarningList, formatBytes, formatDimensions, formatDuration, resolveOutputAspectRatio, useSingleFlight } from "./common";
import { formatSeconds, jobFacts } from "../status-format";
import { clipStateWords, openingWords } from "../source-strip";
import { createPlayhead, usePlayhead, type Playhead } from "../playhead";
import { editorialStyleLabel } from "../editorial-styles";
import { canRetryClip, canRetryFailedOutputs } from "../project-status";
import { shortcutBlocked } from "../shortcuts";
import { isTerminalJob, ProcessingState } from "./processing-state";
import { LazyVideoThumbnail, StillOrVideo } from "./lazy-video-thumbnail";
import { ProcessChecklist } from "./process-checklist";
import { SourceStrip } from "./source-strip";
import { PenaltyDetails } from "./penalty-details";
import { MusicPresentationSummary } from "./music-typography-controls";
import { EditingPresentationSummary } from "./speech-style-controls";

// J and L shuttle the preview by a readable step rather than a single frame;
// the frame buttons cover frame-accurate movement.
const TRANSPORT_NUDGE_SECONDS = 1;

const outputAspectDimensions = {
  "9:16": [9, 16],
  "16:9": [16, 9],
  "1:1": [1, 1],
  "4:5": [4, 5],
} as const;

type ViewerFrameStyle = CSSProperties & {
  "--viewer-aspect-width": number;
  "--viewer-aspect-height": number;
};

const detailsTabLabels = { score: "Score", captions: "Captions", asset: "Asset", metadata: "YouTube", info: "Info" } as const;

/** Moves the playhead within the clip and reports where it landed. */
function seekBy(player: HTMLVideoElement | null, seconds: number): number | null {
  if (!player) return null;
  const limit = Number.isFinite(player.duration) ? player.duration : Number.MAX_SAFE_INTEGER;
  player.currentTime = Math.min(Math.max(0, player.currentTime + seconds), limit);
  return player.currentTime;
}

function folderName(folderId: string | null | undefined, folders: LibraryFolder[], project: Project | null): string {
  if (!folderId) {
    // Fall back to project-level folder selection
    const pf = project?.libraryFolderId;
    if (pf) {
      const match = folders.find((f) => f.id === pf);
      if (match) return match.name;
    }
    return "Unsorted";
  }
  const match = folders.find((f) => f.id === folderId);
  return match?.name || "Unsorted";
}

function TransportTime({ playhead, clip }: { playhead: Playhead; clip: Clip | null | undefined }) {
  const seconds = usePlayhead(playhead);
  return <span className="transport-time">{clip ? `${formatDuration(seconds)} / ${formatDuration(clip.duration)}` : "0:00 / 0:00"}</span>;
}

function ClipThumb({ clip }: { clip: Clip }) {
  const [failed, setFailed] = useState(false);
  // Try previewUrl first, then downloadUrl as fallback
  const src = clip.previewUrl || clip.downloadUrl;
  if (src && !failed) {
    return <StillOrVideo key={clip.id} src={src} thumbnailSrc={clip.thumbnailUrl} label={`Still from clip ${clip.index}`} videoClassName="clip-thumbnail" onError={() => setFailed(true)} />;
  }
  return (
    <>
      <Film size={24} />
      {failed && (
        <button
          className="clip-thumb-retry"
          aria-label="Retry preview"
          onClick={(e) => { e.stopPropagation(); setFailed(false); }}
        >
          <RefreshCw size={12} />
        </button>
      )}
    </>
  );
}

export function WorkspaceView({ project, knownJob, providersLoaded = true, hasSelectedProvider = true, onConfigureProviders = () => undefined, onProjectUpdated, onGoProjects }: { project: Project | null; knownJob?: Job; providersLoaded?: boolean; hasSelectedProvider?: boolean; onConfigureProviders?: () => void; onProjectUpdated: () => Promise<void>; onGoProjects: () => void }) {
  const [loadedJob, setLoadedJob] = useState<Job | null>(null);
  // Project navigation can render before this component's next job request
  // resolves. Never expose a prior project's clips or preview in that gap.
  const job = loadedJob?.id === project?.latestJobId && loadedJob?.projectId === project?.id ? loadedJob : null;
  // What the page is laid out from: the jobs list already holds the status,
  // notes and steps, so nothing moves when the project itself arrives.
  const shownJob = job ?? knownJob ?? null;
  // Until the first job response lands the view must not claim "0 clips" or
  // "Preparing project" — the job may already be rendering.
  const [jobFetched, setJobFetched] = useState(false);
  const [engineUnavailableFor, setEngineUnavailableFor] = useState<string | null>(null);
  const [selectedClipId, setSelectedClipId] = useState<string | null>(null);
  // The cut someone chose by hand stays chosen while the job runs, finished or not.
  const chosenClipId = useRef<string | null>(null);
  const chooseClip = (id: string) => { chosenClipId.current = id; setSelectedClipId(id); };
  const [sourceTab, setSourceTab] = useState<"transcript" | "media">("transcript");
  const [detailsOpen, setDetailsOpen] = useState(false);
  const detailsToggleRef = useRef<HTMLButtonElement>(null);
  const [mediaAssets, setMediaAssets] = useState<LibraryAsset[]>([]);
  const [mediaLoading, setMediaLoading] = useState(false);
  const [mediaError, setMediaError] = useState<string | null>(null);
  const [detailsTab, setDetailsTab] = useState<"score" | "captions" | "asset" | "metadata" | "info">("score");
  const [metadataTitle, setMetadataTitle] = useState("");
  const [metadataDescription, setMetadataDescription] = useState("");
  const metadataDraftRef = useRef({ clipId: null as string | null, revision: 0, title: "", description: "", dirty: false });
  const selectedClipIdRef = useRef(selectedClipId);
  useEffect(() => { selectedClipIdRef.current = selectedClipId; }, [selectedClipId]);
  const [metadataBusy, setMetadataBusy] = useState(false);
  const [metadataStatus, setMetadataStatus] = useState<string | null>(null);
  const [regeneratingSourceOnly, setRegeneratingSourceOnly] = useState(false);
  const [boardFilter, setBoardFilter] = useState<"all" | "selected" | "failed">("all");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [subscriptionNonce, setSubscriptionNonce] = useState(0);
  const [providerCalloutDismissed, setProviderCalloutDismissed] = useState(false);
  const [stalledCalloutDismissed, setStalledCalloutDismissed] = useState(false);
  const [folders, setFolders] = useState<LibraryFolder[]>([]);
  const [now, setNow] = useState(() => Date.now());
  const [previewSource, setPreviewSource] = useState<{ identity: string; url: string } | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState(false);
  const [previewStall, setPreviewStall] = useState(false);
  const [previewRetryCount, setPreviewRetryCount] = useState(0);
  const [previewPlaying, setPreviewPlaying] = useState(false);
  const [previewMuted, setPreviewMuted] = useState(false);
  const [safeAreasVisible, setSafeAreasVisible] = useState(false);
  const [playhead] = useState(createPlayhead);
  const playerRef = useRef<HTMLVideoElement | null>(null);
  const previewStallRef = useRef(false);
  const playbackWatchdogRef = useRef<number | null>(null);
  const clearPlaybackWatchdog = useCallback(() => {
    if (playbackWatchdogRef.current !== null) {
      window.clearInterval(playbackWatchdogRef.current);
      playbackWatchdogRef.current = null;
    }
  }, []);
  const startPlaybackWatchdog = useCallback(() => {
    clearPlaybackWatchdog();
    const player = playerRef.current;
    if (!player) return;
    let lastTime = player.currentTime;
    let lastProgressAt = Date.now();
    playbackWatchdogRef.current = window.setInterval(() => {
      const current = playerRef.current;
      if (current !== player || player.paused || player.ended || player.readyState < 3) {
        clearPlaybackWatchdog();
        return;
      }
      const now = Date.now();
      if (player.currentTime - lastTime >= 0.05) {
        lastTime = player.currentTime;
        lastProgressAt = now;
      } else if (now - lastProgressAt >= 2500) {
        clearPlaybackWatchdog();
        previewStallRef.current = true;
        player.pause();
        setPreviewLoading(false);
        setPreviewPlaying(false);
        setPreviewStall(true);
      }
    }, 250);
  }, [clearPlaybackWatchdog]);
  const pollingRef = useRef<number | null>(null);
  const mediaLoadedKey = useRef<string | null>(null);
  // Track the previous clip states so we can detect new publications
  // and emit a library-changed signal for cross-view revalidation.
  // DO-NOT-CHANGE: this publication detection emits library-changed when a clip completes;
  // the Library screen depends on it for cross-view consistency
  const prevClipStates = useRef<Map<string, Clip["state"]>>(new Map());
  const jobRef = useRef<Job | null>(null);
  const trackedJobId = useRef<string | null>(null);
  const currentProjectRef = useRef(project);
  useLayoutEffect(() => { currentProjectRef.current = project; }, [project]);
  const storeJobIfCurrent = useCallback((next: Job): boolean => {
    const currentProject = currentProjectRef.current;
    if (currentProject?.id !== next.projectId || currentProject.latestJobId !== next.id) return false;
    jobRef.current = next;
    setLoadedJob(next);
    return true;
  }, []);
  const notifiedTerminal = useRef<string | null>(null);
  const singleFlight = useSingleFlight();
  const onProjectUpdatedRef = useRef(onProjectUpdated);

  useEffect(() => { onProjectUpdatedRef.current = onProjectUpdated; }, [onProjectUpdated]);

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 5000);
    void listFolders().then(setFolders).catch(() => undefined);
    return () => clearInterval(timer);
  }, []);

  const isStalledSmart = Boolean(
    job &&
    job.processingMode === "smart" &&
    job.state === "active" &&
    !stalledCalloutDismissed &&
    now - new Date(job.updatedAt).getTime() > 90_000,
  );

  useEffect(() => {
    const projectId = project?.id;
    const jobId = project?.latestJobId;
    if (!projectId || !jobId) return;
    const currentJobId = jobId;
    let disposed = false;
    let terminal = false;
    let polling = false;
    let backoff = 1000;
    // Timestamps are only comparable within one job. The previous project's
    // timestamp must not cause the new job's first snapshot to be discarded.
    let lastUpdatedAt = jobRef.current?.id === currentJobId ? jobRef.current.updatedAt : "";
    const update = (next: Job) => {
      if (disposed || currentProjectRef.current?.id !== projectId || currentProjectRef.current.latestJobId !== currentJobId || next.id !== currentJobId || next.projectId !== projectId || (lastUpdatedAt && next.updatedAt < lastUpdatedAt)) return;
      lastUpdatedAt = next.updatedAt;
      const wasTerminal = terminal;
      terminal = isTerminalJob(next);
      if (terminal && !wasTerminal && notifiedTerminal.current !== next.id) {
        notifiedTerminal.current = next.id;
        void onProjectUpdatedRef.current();
      }
      setEngineUnavailableFor(null);
      setJobFetched(true);
      // Detect newly completed clips and emit library-changed signal
      if (trackedJobId.current !== currentJobId) {
        prevClipStates.current.clear();
        trackedJobId.current = currentJobId;
      }
      const prev = jobRef.current?.id === currentJobId ? jobRef.current : null;
      if (prev) {
        for (const clip of next.clips) {
          const prevState = prevClipStates.current.get(clip.id);
          if (prevState !== "complete" && clip.state === "complete") {
            // A clip just became complete — library data may have changed
            emitLibraryChanged();
            break;
          }
        }
      }
      // Update stored clip states
      for (const clip of next.clips) {
        prevClipStates.current.set(clip.id, clip.state);
      }
      storeJobIfCurrent(next);
      setSelectedClipId((current) => {
        const currentClip = next.clips.find((clip) => clip.id === current);
        if (currentClip && (currentClip.state === "complete" || currentClip.id === chosenClipId.current)) return current;
        return next.clips.find((clip) => clip.state === "complete")?.id || currentClip?.id || next.clips[0]?.id || null;
      });
    };
    function schedulePoll(delay: number) {
      if (disposed || currentProjectRef.current?.id !== projectId || currentProjectRef.current?.latestJobId !== currentJobId || terminal || pollingRef.current) return;
      pollingRef.current = window.setTimeout(() => { pollingRef.current = null; void fetchJob(); }, delay);
    }
    async function fetchJob() {
      try {
        update(await getJob(currentJobId));
        backoff = 1000;
        if (polling && !terminal) schedulePoll(2500);
      } catch {
        if (disposed || currentProjectRef.current?.id !== projectId || currentProjectRef.current?.latestJobId !== currentJobId) return;
        polling = true;
        setJobFetched(true);
        setEngineUnavailableFor(`${projectId}:${currentJobId}`);
        schedulePoll(backoff);
        backoff = Math.min(backoff * 2, 15_000);
      }
    }
    void fetchJob();
    const events = new EventSource(jobEventsUrl(currentJobId));
    events.onmessage = (event) => {
      try { update(jobSchema.parse(JSON.parse(event.data))); } catch { void fetchJob(); }
    };
    events.onerror = () => {
      // Keep EventSource open so the browser can perform its native reconnect.
      // Polling remains an immediate durable-state fallback.
      if (!terminal) {
        if (currentProjectRef.current?.id !== projectId || currentProjectRef.current.latestJobId !== currentJobId) return;
        polling = true;
        setEngineUnavailableFor(`${projectId}:${currentJobId}`);
        schedulePoll(backoff);
      }
    };
    return () => {
      disposed = true;
      events.close();
      if (pollingRef.current) window.clearTimeout(pollingRef.current);
      pollingRef.current = null;
    };
  }, [project?.id, project?.latestJobId, subscriptionNonce, storeJobIfCurrent]);

  const currentJobIdentity = project?.latestJobId ? `${project.id}:${project.latestJobId}` : null;
  const waitingForEngine = currentJobIdentity !== null && engineUnavailableFor === currentJobIdentity;
  const jobLoaded = !project?.latestJobId
    || (jobFetched && job?.id === project.latestJobId)
    || waitingForEngine;

  const selectedClip = useMemo(() => job?.clips.find((clip) => clip.id === selectedClipId) || null, [job, selectedClipId]);
  useEffect(() => {
    const current = metadataDraftRef.current;
    const revision = selectedClip?.youtubeMetadataRevision ?? 0;
    const title = selectedClip?.title || "";
    const description = selectedClip?.youtubeDescription || "";
    if (current.clipId !== (selectedClip?.id ?? null) || (!current.dirty && (current.revision !== revision || current.title !== title || current.description !== description))) {
      metadataDraftRef.current = { clipId: selectedClip?.id ?? null, revision, title, description, dirty: false };
      queueMicrotask(() => { setMetadataTitle(title); setMetadataDescription(description); setMetadataStatus(null); });
    } else if (current.dirty && current.revision !== revision) {
      setMetadataStatus("Saved metadata changed elsewhere. Your draft is preserved; saving it will detect the revision conflict.");
    }
  }, [selectedClip?.id, selectedClip?.title, selectedClip?.youtubeDescription, selectedClip?.youtubeMetadataRevision]);
  // "Selected" means the export selection the Include-in-export checkbox drives,
  // so the filter reads the same flag the ZIP builder does.
  const boardClips = useMemo(() => (job?.clips || []).filter((clip) => (
    boardFilter === "all" ? true : boardFilter === "failed" ? clip.state === "failed" : clip.selected
  )), [boardFilter, job]);
  // Read the publication snapshot, not merely source kind: this prevents old
  // uncredited clips from being presented as if their bytes carried credit.
  // Until the project is here the toolbar and the viewer are laid out for the
  // cut it will open on, so they keep their size before and after.
  const shownClip = selectedClip ?? (job ? null : knownJob?.clips.find((clip) => clip.id === selectedClipId)
    ?? knownJob?.clips.find((clip) => clip.state === "complete") ?? knownJob?.clips[0]);
  const creatorCredit = shownClip?.creatorCredit || null;
  const selectedPreviewUrl = selectedClip?.previewUrl || selectedClip?.downloadUrl;
  const selectedMediaIdentity = selectedClip?.state === "complete" && selectedPreviewUrl
    ? `${selectedClip.id}:${selectedClip.blobId || selectedClip.outputName || selectedPreviewUrl.split("?")[0]}`
    : null;
  const activePreviewSource = previewSource?.identity === selectedMediaIdentity ? previewSource : null;

  useEffect(() => {
    if (!selectedClip || selectedClip.state !== "complete" || !selectedPreviewUrl || !selectedMediaIdentity) {
      queueMicrotask(() => {
        setPreviewSource(null);
        setPreviewLoading(false);
        setPreviewError(false);
        previewStallRef.current = false;
        setPreviewStall(false);
        setPreviewRetryCount(0);
        clearPlaybackWatchdog();
      });
      return;
    }
    if (previewSource?.identity === selectedMediaIdentity) return;
    clearPlaybackWatchdog();
    queueMicrotask(() => {
      setPreviewSource({ identity: selectedMediaIdentity, url: selectedPreviewUrl });
      setPreviewLoading(true);
      setPreviewError(false);
      previewStallRef.current = false;
      setPreviewStall(false);
      setPreviewRetryCount(0);
      setPreviewPlaying(false);
      playhead.move(0);
    });
  }, [clearPlaybackWatchdog, playhead, previewSource, selectedClip, selectedMediaIdentity, selectedPreviewUrl]);

  useEffect(() => clearPlaybackWatchdog, [clearPlaybackWatchdog]);

  const refreshPreviewSource = () => {
    if (!selectedPreviewUrl || !selectedMediaIdentity) return;
    setPreviewRetryCount(0);
    clearPlaybackWatchdog();
    setPreviewError(false);
    previewStallRef.current = false;
    setPreviewStall(false);
    setPreviewSource({ identity: selectedMediaIdentity, url: selectedPreviewUrl });
    setPreviewLoading(true);
  };
  const retryPlayback = async () => {
    const player = playerRef.current;
    if (!player) return;
    clearPlaybackWatchdog();
    previewStallRef.current = false;
    setPreviewStall(false);
    setPreviewError(false);
    try {
      await player.play();
      setPreviewPlaying(true);
      startPlaybackWatchdog();
    } catch {
      setPreviewPlaying(false);
    }
  };
  const playMuted = async () => {
    const player = playerRef.current;
    if (!player) return;
    clearPlaybackWatchdog();
    player.muted = true;
    setPreviewMuted(true);
    previewStallRef.current = false;
    setPreviewStall(false);
    setPreviewError(false);
    try {
      await player.play();
      setPreviewPlaying(true);
      startPlaybackWatchdog();
    } catch {
      setPreviewPlaying(false);
    }
  };
  const mediaRecovered = () => {
    setPreviewLoading(false);
    previewStallRef.current = false;
    setPreviewStall(false);
    setPreviewError(false);
  };
  const handlePreviewError = () => {
    clearPlaybackWatchdog();
    setPreviewPlaying(false);
    if (previewRetryCount === 0) {
      setPreviewRetryCount(1);
      setPreviewSource({ identity: selectedMediaIdentity!, url: selectedPreviewUrl! });
      playerRef.current?.load();
      setPreviewLoading(true);
    } else {
      setPreviewLoading(false);
      setPreviewError(true);
    }
  };
  const nudgePreview = (seconds: number) => {
    const landed = seekBy(playerRef.current || document.querySelector<HTMLVideoElement>(".viewer-frame video"), seconds);
    if (landed !== null) playhead.move(landed);
  };

  const togglePreviewPlayback = async () => {
    const player = playerRef.current || document.querySelector<HTMLVideoElement>(".viewer-frame video");
    if (!player) return;
    if (player.paused) {
      try {
        await player.play();
        setPreviewPlaying(true);
        startPlaybackWatchdog();
      } catch { setPreviewPlaying(false); }
    } else {
      player.pause();
      clearPlaybackWatchdog();
      setPreviewPlaying(false);
    }
  };

  // The transport bar advertises J K L, so the shortcuts are bound for real at
  // document level. Typing into a field must never scrub the preview, and the
  // modifier check keeps browser and OS shortcuts intact.
  const transportRef = useRef({ toggle: togglePreviewPlayback, nudge: nudgePreview });
  useEffect(() => { transportRef.current = { toggle: togglePreviewPlayback, nudge: nudgePreview }; });
  useEffect(() => {
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.metaKey || event.ctrlKey || event.altKey || shortcutBlocked(event)) return;
      const target = event.target as HTMLElement | null;
      if (target?.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target?.tagName || "")) return;
      const key = event.key.toLowerCase();
      if (key !== "j" && key !== "k" && key !== "l") return;
      event.preventDefault();
      if (key === "k") void transportRef.current.toggle();
      else transportRef.current.nudge(key === "l" ? TRANSPORT_NUDGE_SECONDS : -TRANSPORT_NUDGE_SECONDS);
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, []);

  const relevantMediaAssets = useMemo(() => {
    const clipIds = new Set(job?.clips.map((clip) => clip.id));
    return mediaAssets.filter((asset) => asset.sourceProjectId === project?.id || asset.sourceJobId === job?.id || (asset.sourceClipId != null && clipIds.has(asset.sourceClipId)));
  }, [job, mediaAssets, project?.id]);
  const selectedOutputAsset = relevantMediaAssets.find((asset) => asset.sourceClipId === selectedClip?.id);
  // Both the viewer and clip board must use this same resolved value. Clip
  // dimensions are persisted only after validated publication, while the
  // linked asset aspectRatio covers older records whose Clip lacks dimensions.
  const outputAspectRatio = resolveOutputAspectRatio(
    selectedOutputAsset?.aspectRatio,
    shownClip?.width ?? selectedOutputAsset?.width,
    shownClip?.height ?? selectedOutputAsset?.height,
    shownJob?.contentFormat ?? project?.contentFormat,
  );
  const [viewerAspectWidth, viewerAspectHeight] = outputAspectDimensions[outputAspectRatio];
  const outputRatio = viewerAspectWidth / viewerAspectHeight;
  const viewerFrameStyle: ViewerFrameStyle = {
    aspectRatio: `${viewerAspectWidth} / ${viewerAspectHeight}`,
    "--viewer-aspect-width": viewerAspectWidth,
    "--viewer-aspect-height": viewerAspectHeight,
  };
  const selectedIds = shownJob?.clips.filter((clip) => clip.selected && clip.state === "complete").map((clip) => clip.id) || [];
  const savedCount = job?.clips.filter((clip) => clip.state === "complete" && clip.libraryAssetId).length || 0;
  const batchEffective = shownJob?.effectiveTarget ?? project?.effectiveTarget;
  const batchPlanned = shownJob?.plannedCount ?? shownJob?.clips.length ?? 0;
  const batchSuccessful = shownJob?.successfulCount ?? shownJob?.clips.filter((clip) => clip.state === "complete").length ?? 0;
  const providerRelatedFailure = Boolean(shownJob?.error && /openrouter|provider|credential|api key|model|voice/i.test(shownJob.error));
  const providerCouldHelp = project?.mode === "clip" && providerRelatedFailure;
  const canContinueLocally = project?.mode === "clip" && providerRelatedFailure;

  const act = (action: "pause" | "resume" | "stop-keep" | "retry-failed" | "retry-import" | "switch-fast") => singleFlight(async () => {
    if (!job) return;
    setBusy(true);
    try {
      const next = await controlJob(job.id, action);
      if (!storeJobIfCurrent(next)) return;
      if (!isTerminalJob(next)) setSubscriptionNonce((value) => value + 1);
      await onProjectUpdated();
    } catch (cause) { setError(readableError(cause)); } finally { setBusy(false); }
  });

  const toggleClip = async (clip: Clip) => {
    if (!job) return;
    const next = job.clips.filter((item) => item.state === "complete" && (item.id === clip.id ? !item.selected : item.selected)).map((item) => item.id);
    try { storeJobIfCurrent(await setClipSelection(job.id, next)); } catch (cause) { setError(readableError(cause)); }
  };

  const createSourceOnlyVersion = async () => {
    if (!job || !selectedClip || selectedClip.state !== "complete" || regeneratingSourceOnly) return;
    setRegeneratingSourceOnly(true);
    setError(null);
    try {
      await regenerateSourceOnly(job.id, [selectedClip.id]);
      await onProjectUpdated();
    } catch (cause) { setError(readableError(cause)); }
    finally { setRegeneratingSourceOnly(false); }
  };

  const runMetadata = async (regenerate: boolean) => {
    if (!job || !selectedClip || selectedClip.state !== "complete" || metadataBusy) return;
    const requestedClipId = selectedClip.id;
    setMetadataBusy(true); setMetadataStatus(null);
    try {
      const next = await generateYoutubeMetadata(job.id, requestedClipId, regenerate);
      if (!storeJobIfCurrent(next)) return;
      if (selectedClipIdRef.current === requestedClipId) {
        const generatedClip = next.clips.find((clip) => clip.id === requestedClipId);
        const title = generatedClip?.title || "";
        const description = generatedClip?.youtubeDescription || "";
        metadataDraftRef.current = { clipId: requestedClipId, revision: generatedClip?.youtubeMetadataRevision ?? 0, title, description, dirty: false };
        setMetadataTitle(title);
        setMetadataDescription(description);
        setMetadataStatus("Metadata generated. Review and save any edits.");
      }
    } catch (cause) {
      if (selectedClipIdRef.current === requestedClipId) setMetadataStatus(readableError(cause));
    } finally { setMetadataBusy(false); }
  };
  const saveMetadata = async () => {
    if (!job || !selectedClip || metadataBusy) return;
    const requestedClipId = selectedClip.id;
    const draft = metadataDraftRef.current;
    setMetadataBusy(true); setMetadataStatus(null);
    try {
      const next = await updateYoutubeMetadata(job.id, requestedClipId, metadataTitle, metadataDescription, draft.clipId === requestedClipId ? draft.revision : selectedClip.youtubeMetadataRevision ?? 0);
      if (!storeJobIfCurrent(next)) return;
      if (selectedClipIdRef.current === requestedClipId) {
        const savedClip = next.clips.find((clip) => clip.id === requestedClipId);
        metadataDraftRef.current = { clipId: requestedClipId, revision: savedClip?.youtubeMetadataRevision ?? draft.revision, title: metadataTitle, description: metadataDescription, dirty: false };
        setMetadataStatus("Metadata saved.");
      }
    } catch (cause) {
      if (selectedClipIdRef.current === requestedClipId) setMetadataStatus(readableError(cause));
    } finally { setMetadataBusy(false); }
  };
  const changeMetadataDraft = (field: "title" | "description", value: string) => {
    if (!selectedClip) return;
    const current = metadataDraftRef.current;
    const next = { ...current, clipId: selectedClip.id, [field]: value };
    next.dirty = next.title !== (selectedClip.title || "") || next.description !== (selectedClip.youtubeDescription || "");
    metadataDraftRef.current = next;
    if (field === "title") setMetadataTitle(value);
    else setMetadataDescription(value);
  };
  const retryOneClip = (clip: Clip) => singleFlight(async () => {
    if (!job || !canRetryClip(job, clip)) return;
    setBusy(true);
    try {
      const next = await retryClip(job.id, clip.id);
      if (!storeJobIfCurrent(next)) return;
      if (!isTerminalJob(next)) setSubscriptionNonce((value) => value + 1);
      await onProjectUpdated();
    } catch (cause) { setError(readableError(cause)); } finally { setBusy(false); }
  });

  const changeFolder = async (folderId: string) => {
    if (!project || folderId === project.libraryFolderId) return;
    const moveExistingAssets = window.confirm("Move this project's existing automatically created Library assets to the new folder? Choose Cancel to change only future outputs.");
    setBusy(true);
    try { await changeProjectFolder(project.id, folderId, moveExistingAssets); await onProjectUpdated(); } catch (cause) { setError(readableError(cause)); } finally { setBusy(false); }
  };

  const exportSelected = () => singleFlight(async () => {
    if (!job || !selectedIds.length) return;
    setBusy(true);
    try {
      const result = await createZip(job.id, selectedIds);
      window.location.assign(result.downloadUrl);
    } catch (cause) { setError(readableError(cause)); } finally { setBusy(false); }
  });

  const mediaKey = project ? `${project.id}:${project.latestJobId || "none"}` : "";
  const loadMedia = useCallback(async (force = false) => {
    if (!project || (!force && mediaLoadedKey.current === mediaKey)) return;
    setMediaLoading(true);
    setMediaError(null);
    try { setMediaAssets(await listAssets()); mediaLoadedKey.current = mediaKey; } catch (cause) { setMediaError(readableError(cause)); } finally { setMediaLoading(false); }
  }, [mediaKey, project]);

  useEffect(() => {
    if (sourceTab !== "media") return;
    const timer = window.setTimeout(() => void loadMedia(), 0);
    return () => window.clearTimeout(timer);
  }, [loadMedia, sourceTab]);

  const moveSourceTab = (next: "transcript" | "media") => setSourceTab(next);
  const handleSourceTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const next = sourceTab === "transcript" ? "media" : "transcript";
    moveSourceTab(next);
    document.getElementById(`workspace-${next}-tab`)?.focus();
  };

  const selectClipForPreview = (clip: Clip) => {
    chooseClip(clip.id);
    // Scroll the viewer into view on compact screens
    document.querySelector(".viewer-panel")?.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
  };

  // The empty Workspace renders nothing else, so this heading is the page's
  // <h1>; with a project loaded the project name carries that role below.
  if (!project) return <div className="page"><EmptyState headingLevel={1} icon={<SlidersHorizontal size={30} />} title="No project selected" action={<Button variant="primary" onClick={onGoProjects}>Choose a project</Button>}>Open a project to review its clips, score decisions, storyboard, and export state.</EmptyState></div>;
  const sourceLabel = project.sourceTitle || project.sourceName;
  const musicTrack = job?.musicTrack || project.musicTrack;
  const musicAudioMode = job?.musicAudioMode || project.musicAudioMode;
  const musicSongGain = job?.musicSongGain ?? project.musicSongGain ?? 0.25;
  const musicAudioSummary = musicAudioMode === "replace_music_keep_voice"
    ? musicTrack ? "Keep voice, replace background music · song at " + Math.round(musicSongGain * 100) + "%" : "Keep voice, replace background music · voice only"
    : musicTrack ? musicAudioMode === "mix_original" ? "Original audio + song · song at " + Math.round(musicSongGain * 100) + "%" : "Song only" : "";
  // The one-line progress band shows until the job reaches a terminal state; in
  // those states the header carries the status chip instead. Exactly one of the
  // two renders.
  const showBand = !!shownJob && !isTerminalJob(shownJob);
  const band = shownJob && showBand ? (() => { const facts = jobFacts(shownJob); return <div className="job-strip"><div className="job-strip-text"><strong>{facts.stage}</strong>{facts.detail && <span>{facts.detail}</span>}</div><Progress value={facts.percent} indeterminate={facts.indeterminate} label={facts.stage} /></div>; })() : null;

  return <div className="workspace-page">
    <div className="workspace-commandbar">
      <div className="workspace-project-context"><div className="workspace-project-meta"><h1 className="workspace-project-name" title={project.name}>{project.name}</h1><button type="button" ref={detailsToggleRef} className="workspace-meta-toggle" aria-expanded={detailsOpen} aria-controls="workspace-project-details" onClick={() => setDetailsOpen((open) => !open)}><span className="workspace-secondary-meta">{project.mode === "clip" ? "Clip mode" : "Legacy video"} · {editorialStyleLabel(project.style, project.sourceProfile)}{project.sourceProfile === "music" ? " · Music / sung vocals" : ""}{project.mode === "clip" && project.contentFormat === "long" ? " · 16:9 landscape" : ""}{shownJob ? ` · ${shownJob.processingMode} processing` : ""} · {folderName(project.libraryFolderId, folders, project)}{musicAudioSummary ? " · " + musicAudioSummary : ""}</span><ChevronDown size={14} aria-hidden="true" className="workspace-meta-chevron" /></button></div></div>
      <div className="workspace-controls">
        {shownJob && !showBand && <StatusBadge state={shownJob.state} label={shownJob.stageLabel} />}
        {project.mode === "clip" && shownJob && ["active", "queued", "recovered"].includes(shownJob.state) && <Button disabled={busy || !job} onClick={() => act("pause")}><Pause size={15} /> Pause</Button>}
        {project.mode === "clip" && shownJob && ["active", "queued", "recovered", "paused"].includes(shownJob.state) && <Button disabled={busy || !job} onClick={() => act("stop-keep")}><Square size={14} /> Stop & keep</Button>}
        {project.mode === "clip" && shownJob?.state === "paused" && <Button disabled={busy || !job} onClick={() => act("resume")}><Play size={15} /> Resume</Button>}
        {project.mode === "clip" && canRetryFailedOutputs(shownJob) && (shownJob?.state === "partial" || shownJob?.clips.some((clip) => clip.state === "failed")) && <Button disabled={busy || !job} onClick={() => act("retry-failed")}><RefreshCw size={15} /> Retry failed</Button>}
        {project.mode === "clip" && shownJob?.canRetryImport && <Button disabled={busy || !job} onClick={() => act("retry-import")}><RefreshCw size={15} /> Retry import</Button>}
        <Button variant="primary" disabled={!job || !selectedIds.length || busy} onClick={exportSelected}><Download size={15} /> Download ZIP <span className="button-count">{selectedIds.length}</span></Button>
      </div>
    </div>
    <div id="workspace-project-details" className="workspace-project-details" hidden={!detailsOpen} onKeyDown={(event) => { if (event.key === "Escape") { setDetailsOpen(false); detailsToggleRef.current?.focus(); } }}>
      <div className="workspace-detail-row"><span className="workspace-detail-label">Source</span><span className="workspace-source-meta" title={sourceLabel}>{sourceLabel}</span></div>
      {musicTrack && <div className="workspace-detail-row"><span className="workspace-detail-label">Song</span><span className="workspace-detail-value">{musicTrack.title} · {musicTrack.speed === 1 ? "standard speed" : `${musicTrack.speed}× speed`}</span></div>}
      {musicAudioSummary && <div className="workspace-detail-row"><span className="workspace-detail-label">Audio</span><span className="workspace-detail-value">{musicAudioSummary}</span></div>}
      {folders.length > 0 && <div className="workspace-folder-field"><label htmlFor="workspace-business-folder">Business folder</label><select id="workspace-business-folder" value={project.libraryFolderId || folders.find((folder) => folder.system)?.id || ""} disabled={busy} onChange={(event) => void changeFolder(event.target.value)}>{folders.map((folder) => <option key={folder.id} value={folder.id}>{folder.name}</option>)}</select></div>}
    </div>
    {project.batchMode === "high_volume" && <section className="batch-summary" aria-label="High-volume batch counts">
      <p>{project.requestedCount} requested · {batchEffective === null || batchEffective === undefined ? "effective target pending FFprobe" : `${batchEffective} effective`} · {jobLoaded || shownJob ? `${batchPlanned} planned · ${batchSuccessful} successful` : "loading counts…"}</p>
      {(shownJob?.capExplanation || project.capExplanation) && <p>{shownJob?.capExplanation || project.capExplanation}</p>}
    </section>}

    {waitingForEngine && <Message tone="warning" className="workspace-offline" icon={<i className="message-pulse" aria-hidden="true" />}>Waiting for the local engine — progress is preserved.</Message>}
    {error && !waitingForEngine && <Message className="workspace-alert">{error} <button onClick={() => setError(null)}>Dismiss</button></Message>}
    {isStalledSmart && <Message tone="warning" className="stalled-callout" icon={<Clock aria-hidden="true" />} title="Smart processing appears stalled" actions={<><Button disabled={busy} onClick={() => act("switch-fast")}><Zap size={14} /> Switch to fast local</Button><Button onClick={() => setStalledCalloutDismissed(true)}>Keep waiting</Button>{job && job.clips.some((clip) => clip.state === "complete") && <Button disabled={busy} onClick={() => act("stop-keep")}><Square size={14} /> Stop & keep outputs</Button>}</>}>This Smart job has not reported progress for over 90 seconds. Processing will continue in the engine if you leave this screen, or you can switch to a Fast local cut.</Message>}
    {project.mode === "clip" && shownJob?.state === "failed" && <Message className="failure-strip" title="Project failed" actions={<><Button disabled={busy || !job} onClick={() => act(shownJob.canRetryImport ? "retry-import" : "retry-failed")}><RefreshCw size={14} /> {shownJob.canRetryImport ? "Retry import" : "Retry failed work"}</Button>{providerCouldHelp && <Button onClick={onConfigureProviders}>Configure providers</Button>}{canContinueLocally && <Button disabled={busy || !job} onClick={() => act("retry-failed")}>Continue with local fallback</Button>}</>}>{shownJob.error || "The engine could not finish this project. Completed outputs, if any, are still preserved."}</Message>}
    {project.mode === "clip" && shownJob?.state === "stalled" && <Message className="failure-strip" title={shownJob.stage === "music_track" ? "Background song download stalled" : "YouTube download stalled"} actions={shownJob.canRetryImport && <Button disabled={busy || !job} onClick={() => act("retry-import")}><RefreshCw size={14} /> Retry import</Button>}>{shownJob.downloadProgress?.message || "No bytes arrived during the configured inactivity window. The retained partial download is safe to retry."}</Message>}
    {project.mode === "clip" && shownJob?.canRetryImport && shownJob.state === "cancelled_kept" && <Message tone="warning" className="warning-strip" actions={<Button disabled={busy || !job} onClick={() => act("retry-import")}><RefreshCw size={14} /> Retry import</Button>}>{shownJob.downloadProgress ? `Stopped with partial YouTube download retained (${formatBytes(shownJob.downloadProgress.downloadedBytes)}). Retry import to resume it.` : "YouTube import stopped before the download began. Retry import to start it."}</Message>}
    {!shownJob?.steps.length && band}
    <WarningList warnings={shownJob?.warnings ?? []} />

    {/* A long-form project renders a landscape video, not a short, so the
        panel names the work it is actually reporting on. */}
    {/* The progress line keeps its place while the project loads, so nothing below it moves. */}
    {!shownJob && !jobLoaded && <section className="checklist-panel is-collapsible" aria-busy="true"><div className="checklist-heading"><h2>{project.contentFormat === "long" ? "Long-form creation progress" : "Short creation progress"}</h2><span className="checklist-count">Loading the steps</span><span className="checklist-toggle-chevron" /></div></section>}
    {shownJob && shownJob.steps.length > 0 && <ProcessChecklist steps={shownJob.steps} jobState={shownJob.state} label={(shownJob.contentFormat ?? project.contentFormat) === "long" ? "Long-form creation progress" : undefined} collapsible quiet summary={band ?? undefined} />}

    <div className="workspace-grid" data-testid="lower-workspace" aria-busy={!jobLoaded || undefined}>
      <aside className="source-panel panel" aria-label="Source material">
        <div className="panel-tabs" role="tablist" aria-label="Source material">
          <button type="button" role="tab" id="workspace-transcript-tab" aria-controls="workspace-transcript-panel" aria-selected={sourceTab === "transcript"} tabIndex={sourceTab === "transcript" ? 0 : -1} className={sourceTab === "transcript" ? "active" : ""} onClick={() => moveSourceTab("transcript")} onKeyDown={handleSourceTabKeyDown}>{project.mode === "clip" ? "Transcript" : "Legacy source"}</button>
          <button type="button" role="tab" id="workspace-media-tab" aria-controls="workspace-media-panel" aria-selected={sourceTab === "media"} tabIndex={sourceTab === "media" ? 0 : -1} className={sourceTab === "media" ? "active" : ""} onClick={() => moveSourceTab("media")} onKeyDown={handleSourceTabKeyDown}>Media</button>
        </div>
        <div className="source-content">
          {sourceTab === "transcript" ? <div id="workspace-transcript-panel" role="tabpanel" aria-labelledby="workspace-transcript-tab" tabIndex={0}>
            {project.mode === "clip" ? <>
              <div className="source-heading"><strong>{sourceLabel}</strong><span>{project.sourceKind === "youtube" ? "YouTube video" : "Uploaded file"}{project.sourceCreator ? ` by ${project.sourceCreator}` : ""}</span></div>
              {shownJob ? <SourceStrip job={shownJob} outputRatio={outputRatio} selectedClipId={selectedClipId} playhead={activePreviewSource ? playhead : null} onSelect={(clip) => chooseClip(clip.id)} /> : <p className="source-state">{jobLoaded ? "Waiting for the local engine." : "Loading the recording…"}</p>}
            </> : <>
              <div className="source-card"><div className="source-icon"><FileText /></div><div><strong title={sourceLabel}>{sourceLabel}</strong><span>legacy source · preserved</span></div></div>
              <ol className="beat-source-list">{job?.beats.map((beat) => <li key={beat.id}><span>{formatDuration(beat.start)}</span><p>{beat.text}</p></li>)}</ol>
            </>}
          </div> : <div id="workspace-media-panel" role="tabpanel" aria-labelledby="workspace-media-tab" tabIndex={0}>
            {mediaLoading && <p className="source-state" role="status">Loading project media…</p>}
            {mediaError && <Message className="source-error" actions={<Button onClick={() => void loadMedia(true)}><RefreshCw size={14} /> Retry</Button>}>{mediaError}</Message>}
            {!mediaLoading && !mediaError && !relevantMediaAssets.length && <EmptyState icon={<Film size={24} />} title="No project media yet">Linked source and generated clip assets will appear here without changing the project or Library.</EmptyState>}
            {!mediaLoading && !mediaError && relevantMediaAssets.length > 0 && <div className="workspace-media-list">{relevantMediaAssets.map((asset) => <WorkspaceMediaAsset key={asset.id} asset={asset} clip={job?.clips.find((item) => item.id === asset.sourceClipId)} />)}</div>}
          </div>}
        </div>
      </aside>

      <section className="viewer-panel panel" aria-label="Output viewer">
        <div className="viewer-toolbar"><span>Output · {outputAspectRatio}</span>{creatorCredit && <span className="viewer-credit" role="note">{creatorCredit}</span>}{shownClip?.state === "complete" && <Button className={job ? undefined : "viewer-action-pending"} disabled={!job || regeneratingSourceOnly || !["complete", "partial", "failed", "cancelled_kept"].includes(job.state)} onClick={() => void createSourceOnlyVersion()}>{regeneratingSourceOnly ? "Creating…" : "Create source-only version"}</Button>}<div><IconButton label="Toggle safe areas" aria-pressed={safeAreasVisible} onClick={() => setSafeAreasVisible((value) => !value)}><Eye size={15} /></IconButton><IconButton label={previewMuted ? "Unmute preview" : "Mute preview"} aria-pressed={previewMuted} onClick={() => { const player = playerRef.current; if (player) player.muted = !player.muted; setPreviewMuted((value) => !value); }}><Volume2 size={15} /></IconButton></div></div>
        <div className="viewer-stage">
          <div className={`viewer-frame ${project.mode} ${safeAreasVisible ? "show-safe-areas" : ""}`} style={viewerFrameStyle} data-output-aspect-ratio={outputAspectRatio}>
            {activePreviewSource ? <><video
              key={activePreviewSource.identity}
              ref={playerRef}
              src={activePreviewSource.url}
              data-clip-id={selectedClip?.id}
              controls
              preload="auto"
              playsInline
              muted={previewMuted}
              onLoadedMetadata={() => mediaRecovered()}
              onCanPlay={() => mediaRecovered()}
              onPlay={() => { if (!previewStallRef.current) setPreviewPlaying(true); }}
              onPlaying={() => { if (!previewStallRef.current) { setPreviewPlaying(true); startPlaybackWatchdog(); } }}
              onPause={() => { clearPlaybackWatchdog(); setPreviewPlaying(false); }}
              onEnded={() => { clearPlaybackWatchdog(); setPreviewPlaying(false); }}
              onAbort={() => { clearPlaybackWatchdog(); setPreviewPlaying(false); }}
              onEmptied={() => { clearPlaybackWatchdog(); setPreviewPlaying(false); }}
              onWaiting={() => setPreviewLoading(true)}
              onStalled={() => setPreviewLoading(true)}
              onTimeUpdate={(event) => { playhead.move(event.currentTarget.currentTime); if (previewLoading) setPreviewLoading(false); }}
              onError={handlePreviewError}
            />{previewStall ? <div className="viewer-error" role="alert">Playback could not start with this browser’s audio output.<div className="viewer-error-actions"><button type="button" onClick={() => void retryPlayback()}>Retry playback</button><button type="button" onClick={() => void playMuted()}>Play muted</button></div></div> : previewError ? <div className="viewer-error" role="alert">This clip could not be loaded. Its render may be missing from disk.<div className="viewer-error-actions"><button type="button" onClick={refreshPreviewSource}>Retry preview</button></div></div> : previewLoading && <div className="viewer-loading" role="status">Loading preview…</div>}</> : shownJob && (job || shownClip?.state !== "complete") && (["active", "queued", "paused", "stalled", "recovered"].includes(shownJob.state) || waitingForEngine) ? <ProcessingState job={shownJob} waitingForEngine={waitingForEngine} /> : <div className="viewer-placeholder">
              <img src="/icons/icon-192.png" alt="" />
              <span>{!jobLoaded ? "Loading project…" : shownJob?.state === "failed" ? "Render unavailable" : shownJob?.stageLabel || "Preparing project"}</span>
              {selectedClip?.visualLabel && <div className="visual-card"><Sparkles size={14} />{selectedClip.visualLabel}</div>}
              {selectedClip?.openingLine && <div className="caption-preview">{selectedClip.openingLine.split(" ").slice(0, 7).map((word, index) => <span className={index === 2 ? "active" : ""} key={`${word}-${index}`}>{word} </span>)}</div>}
            </div>}
          </div>
        </div>
        <div className="transport"><IconButton label="Previous frame" onClick={() => nudgePreview(-1 / 30)}><RotateCcw size={15} /></IconButton><button className="play-button" aria-label={previewPlaying ? "Pause" : "Play"} aria-pressed={previewPlaying} onClick={() => void togglePreviewPlayback()}>{previewPlaying ? <Pause size={17} fill="currentColor" /> : <Play size={17} fill="currentColor" />}</button><IconButton label="Next frame" onClick={() => nudgePreview(1 / 30)}><RotateCw size={15} /></IconButton><TransportTime playhead={playhead} clip={selectedClip} /><div className="transport-spacer" /><span title={`J back ${TRANSPORT_NUDGE_SECONDS}s · K play/pause · L forward ${TRANSPORT_NUDGE_SECONDS}s`}>J&nbsp; K&nbsp; L</span></div>
      </section>

      <aside className="inspector-panel panel" aria-label="Clip inspector">
        <div className="panel-title"><strong>Details</strong>{shownClip && <span>Clip {shownClip.index}</span>}</div>
        <div className="inspector-tabs">
          {(["score", "captions", "asset", ...(shownJob?.mode === "clip" ? ["metadata"] as const : []), "info"] as const).map((tab) => <button key={tab} type="button" aria-pressed={detailsTab === tab} className={detailsTab === tab ? "active" : ""} onClick={() => setDetailsTab(tab)}>{detailsTabLabels[tab]}</button>)}
        </div>
        <div className="inspector-content">
          <p className="review-hint" role="note">{project.mode === "clip" ? "Review and download finished clips here. To change a cut, adjust the project settings and generate a new version." : "This is a historical output. Existing media remains available to preview, download, and export."}</p>
          {project.mode === "clip" && providersLoaded && !hasSelectedProvider && !providerCalloutDismissed && <div className="provider-callout compact"><Sparkles size={15} /><div><strong>Add optional AI providers</strong><span>Connect OpenRouter for optional Smart planning. Local modes remain available.</span></div><div className="provider-callout-actions"><Button onClick={onConfigureProviders}>Configure providers</Button><Button variant="ghost" onClick={() => setProviderCalloutDismissed(true)}>Continue locally</Button></div></div>}
          {detailsTab === "score" && (shownClip ? <ScoreInspector clip={shownClip} /> : <p className="muted">Select a clip to inspect its auditable score.</p>)}
          {detailsTab === "captions" && <><div className="inspector-section"><label>Preset</label><span className="readonly-preset">Editorial highlight<span className="readonly-tag">Read-only</span></span><span className="preset-options">Minimal · High contrast box</span></div>{job?.hookTextEnabled && <div className="inspector-section"><label>AI hook text <span className="readonly-tag">Read-only</span></label>{selectedClip?.hookText ? <span>{selectedClip.hookText}</span> : <><span className="form-hint" role="note">Not generated</span>{job.warnings.filter((warning) => warning.startsWith("AI hook text unavailable:")).map((warning) => <span className="form-hint" role="note" key={warning}>{warning}</span>)}</>}</div>}{job?.sourceProfile === "music" && <MusicPresentationSummary theme={job.musicPresentation?.subtitleTheme ?? "clean"} lyricAnimation={job.musicPresentation?.lyricAnimation} hookTextFormat={job.musicPresentation?.hookTextFormat} topText={selectedClip?.musicTopText ?? job.musicTopText} />}{job?.editingPresentation && <EditingPresentationSummary presentation={job.editingPresentation} music={job.sourceProfile === "music"} />}<div className="inspector-note"><Captions size={15} /><span>Caption style and timing are fixed when the job is created and burned in from local word timestamps.</span></div></>}
          {detailsTab === "asset" && <><div className="inspector-section"><label>{project.mode === "clip" ? "Visual intention" : "Historical visual"}</label><strong>{selectedClip?.visualLabel || job?.beats[0]?.concept || (project.mode === "clip" ? "No visual beat selected" : "No visual metadata")}</strong></div><div className="inspector-section"><label>Source</label><span>{selectedClip?.provenance[0]?.provider || job?.beats[0]?.source || (project.mode === "clip" ? "No source recorded" : "Legacy source")}</span></div>{project.mode === "clip" && <div className="inspector-note"><Sparkles size={15} /><span>{selectedClip?.provenance[0]?.matchReason || job?.beats[0]?.matchReason || "No additional visual metadata."}</span></div>}</>}
          {detailsTab === "metadata" && <section className="youtube-metadata-editor" aria-label="YouTube metadata editor">{!selectedClip ? <p className="muted">Select a clip to edit its YouTube metadata.</p> : <><Field label="YouTube title"><input aria-label="YouTube title" maxLength={100} value={metadataTitle} onChange={(event) => changeMetadataDraft("title", event.target.value)} placeholder={selectedClip.openingLine || `Cut ${selectedClip.index}`} /></Field><Field label="Short description"><textarea aria-label="YouTube short description" rows={4} maxLength={500} value={metadataDescription} onChange={(event) => changeMetadataDraft("description", event.target.value)} placeholder={selectedClip.openingLine || "Add a concise clip description"} /></Field><div className="metadata-actions"><Button disabled={metadataBusy || selectedClip.state !== "complete" || job?.processingMode === "fast" || job?.contentFormat !== "short" || !selectedClip.transcriptExcerpt?.trim()} onClick={() => void runMetadata(Boolean(selectedClip.youtubeMetadataStatus === "generated" || metadataTitle || metadataDescription))}><Sparkles size={14} />{metadataBusy ? "Generating…" : selectedClip.youtubeMetadataStatus === "generated" || metadataTitle || metadataDescription ? "Regenerate" : "Generate metadata"}</Button><Button disabled={metadataBusy || selectedClip.state !== "complete"} onClick={() => void saveMetadata()}>Save edits</Button><Button disabled={!metadataTitle} onClick={() => void navigator.clipboard?.writeText(metadataTitle).then(() => setMetadataStatus("Title copied."))}><Copy size={14} /> Copy title</Button><Button disabled={!metadataDescription} onClick={() => void navigator.clipboard?.writeText(metadataDescription).then(() => setMetadataStatus("Description copied."))}><Copy size={14} /> Copy description</Button></div>{selectedClip.youtubeMetadataStatus === "pending" && <p className="form-hint" role="status">Metadata generation is pending.</p>}{selectedClip.youtubeMetadataStatus === "generated" && <p className="form-hint" role="status">Suggested metadata generated{selectedClip.youtubeMetadataModel ? ` with ${selectedClip.youtubeMetadataModel}` : ""}.</p>}{typeof selectedClip.youtubeMetadataCostUsd === "number" && <p className="form-hint">Provider cost {selectedClip.youtubeMetadataCostKind || "estimated"}: ${selectedClip.youtubeMetadataCostUsd.toFixed(6)}{selectedClip.youtubeMetadataInputTokens || selectedClip.youtubeMetadataOutputTokens ? ` · ${selectedClip.youtubeMetadataInputTokens || 0} in / ${selectedClip.youtubeMetadataOutputTokens || 0} out tokens` : ""}</p>}{selectedClip.youtubeMetadataStatus === "fallback" && <p className="form-hint" role="status">Transcript-based fallback description; provider metadata was unavailable. {selectedClip.youtubeMetadataReason || ""}</p>}{selectedClip.youtubeMetadataStatus === "unavailable" && <p className="form-hint" role="status">Metadata unavailable. {selectedClip.youtubeMetadataReason || ""}</p>}{job?.processingMode === "fast" && <p className="form-hint" role="note">Fast mode does not transcribe or call providers. Metadata generation is disabled.</p>}{!selectedClip.transcriptExcerpt?.trim() && selectedClip.state === "complete" && <p className="form-hint" role="note">Insufficient saved transcript context to generate metadata.</p>}{metadataStatus && <p role="status" className="form-hint">{metadataStatus}</p>}<p className="inspector-note"><Sparkles size={15} /><span>Optional suggested YouTube metadata. It is separate from burned-in hook text and Music Top text, and never changes rendered video.</span></p></>}</section>}
          {detailsTab === "info" && <dl className="info-list"><dt>Project</dt><dd>{project.id.slice(0, 8)}</dd><dt>Job</dt><dd>{job?.id.slice(0, 8) || "—"}</dd><dt>Mode</dt><dd>{project.mode === "clip" ? "Clip" : "Legacy video"}</dd><dt>Style</dt><dd>{editorialStyleLabel(project.style, project.sourceProfile)}</dd><dt>Source</dt><dd>{project.mode === "clip" ? project.sourceKind : "Legacy source"}</dd><dt>Storage</dt><dd>Mounted local data</dd></dl>}
        </div>
      </aside>
    </div>

    <section className="board-panel panel">
      <div className="board-header"><div><strong>{project.mode === "clip" ? "Clip board" : "Legacy visual timeline"}</strong><span>{!jobLoaded ? "Loading…" : project.mode === "clip" ? `${shownJob?.clips.length || 0} planned · ${shownJob?.clips.filter((clip) => clip.state === "complete").length || 0} ready${savedCount ? ` · ${savedCount} saved to Library` : ""}` : `${job?.beats.length || 0} visual beats`}</span></div>{project.mode === "clip" && <div className="board-filters" role="group" aria-label="Filter clips">{([["all", "All", "All clips"], ["selected", "Selected", "Selected clips"], ["failed", "Failed", "Failed clips"]] as const).map(([filter, label, accessibleLabel]) => <button key={filter} type="button" className={boardFilter === filter ? "active" : ""} aria-label={accessibleLabel} aria-pressed={boardFilter === filter} onClick={() => setBoardFilter(filter)}>{label}</button>)}</div>}</div>
      {project.mode === "clip" ? <div className={`clip-board ${outputRatio > 1 ? "landscape" : ""}`} style={{ "--output-ratio": outputRatio } as CSSProperties}>{boardClips.map((clip) => {
        const title = clip.title || `Cut ${String(clip.index).padStart(2, "0")}`;
        const line = clip.youtubeDescription || openingWords(clip);
        const note = clipStateWords[clip.state] || (clip.score && `Score ${Math.round(clip.score.total)}`);
        return <article key={clip.id} data-clip-id={clip.id} className={`clip-tile ${selectedClipId === clip.id ? "active" : ""} ${clip.state}`} onClick={() => chooseClip(clip.id)}>
          <div className="clip-thumb"><span className="clip-number">{clip.index}</span>{clip.state === "complete" ? <ClipThumb clip={clip} /> : clip.state === "failed" && <AlertTriangle size={24} />}{note && <span className="clip-note">{note}</span>}</div>
          <div className="clip-tile-body">
            <strong className="clip-title" title={title}>{title}</strong>
            {line && <span className="clip-line" title={line}>{line}</span>}
            <span className="clip-meta">{clip.state === "complete" ? `${formatDuration(clip.duration)} · ${formatDimensions(outputAspectRatio, clip.width, clip.height)} · ${folderName(clip.folderId, folders, project)}` : `${formatDuration(clip.duration)} from ${formatSeconds(clip.start)}`}</span>
            {clip.state === "complete" && clip.libraryAssetId && <span className="saved-badge"><Check size={11} /> Saved to Library</span>}
            {canRetryClip(job, clip) ? <Button disabled={busy} onClick={(event) => { event.stopPropagation(); void retryOneClip(clip); }}><RefreshCw size={12} /> Retry clip</Button> : <div className="clip-actions">
              <Button className="clip-action" disabled={clip.state !== "complete"} onClick={(event) => { event.stopPropagation(); selectClipForPreview(clip); }}><Eye size={12} /> Preview</Button>
              {clip.state === "complete" && clip.downloadUrl && <a className="button button-secondary clip-action" href={clip.downloadUrl} download onClick={(event) => event.stopPropagation()}><Download size={12} /> Download</a>}
              <label onClick={(event) => event.stopPropagation()}><input type="checkbox" checked={clip.selected} disabled={clip.state !== "complete"} onChange={() => toggleClip(clip)} /> Include in export</label>
            </div>}
          </div>
        </article>;
      })}{!boardClips.length && (job || (jobLoaded && !shownJob) ? <div className="board-placeholder" role="status">{job?.clips.length ? boardFilter === "failed" ? "No failed clips." : boardFilter === "selected" ? "No selected clips." : "No clips match this filter." : "Candidates appear here after local transcription and selection."}</div> : <><Skeleton rows={3} className="skeleton-tile" /><Skeleton rows={3} className="skeleton-tile" /><Skeleton rows={3} className="skeleton-tile" /></>)}</div>
        : <div className="beat-board">{job?.beats.map((beat, index) => <article key={beat.id} className="beat-tile"><div className="beat-visual"><span>{String(index + 1).padStart(2, "0")}</span><Sparkles size={22} /></div><div><strong>{beat.concept}</strong><p>{beat.text}</p><span>{formatDuration(beat.start)}–{formatDuration(beat.end)} · {beat.source} · {Math.round(beat.confidence * 100)}%</span></div><StatusBadge state={beat.source === "library" ? "ready" : "fallback"} label={beat.ruleState || beat.source} /></article>)}</div>}
    </section>

  </div>;
}

const mediaOriginLabels: Record<LibraryAsset["origin"], string> = {
  "project-source": "Project source",
  "generated-clip": "Generated clip",
  "script-output": "Legacy output",
  "manual-import": "Manual import",
};

function WorkspaceMediaAsset({ asset, clip }: { asset: LibraryAsset; clip?: Clip }) {
  const mediaType = asset.mediaType.toLowerCase();
  const preview = mediaType.startsWith("video/") && asset.previewUrl ? <LazyVideoThumbnail key={asset.blobId} src={asset.previewUrl} label={`${asset.title} preview`} />
    : mediaType.startsWith("image/") && asset.previewUrl ? <img src={asset.previewUrl} alt={`${asset.title} preview`} />
      : mediaType.startsWith("audio/") && asset.previewUrl ? <audio src={asset.previewUrl} controls aria-label={`${asset.title} preview`} />
        : <FileText size={24} aria-hidden="true" />;
  return <article className="workspace-media-card">
    <div className="workspace-media-preview">{preview}</div>
    <div className="workspace-media-card-body"><strong>{asset.title}</strong><span>{mediaOriginLabels[asset.origin]}{clip ? ` · Clip ${clip.index}` : ""}</span><span className="muted">{asset.filename} · {formatDimensions(asset.aspectRatio, asset.width, asset.height)}</span></div>
  </article>;
}

function ScoreInspector({ clip }: { clip: Clip }) {
  if (!clip.score) return <p className="muted">No score recorded for this clip yet.</p>;
  const factors = [
    ["Hook", clip.score.hook], ["Coherence", clip.score.coherence], ["Ending", clip.score.ending],
    ["Energy", clip.score.energy], ["Practical value", clip.score.practicalValue], ["Visual potential", clip.score.visualPotential], ["Completeness", clip.score.completeness],
  ] as const;
  return <><div className="score-total"><span>{Math.round(clip.score.total)}</span><div><strong>Selection score</strong><small>Deterministic local model</small></div></div><p className="score-explanation">{clip.score.explanation}</p><div className="factor-list">{factors.map(([label, value]) => <div key={label}><span>{label}</span><div><i style={{ width: `${value}%` }} /></div><strong>{Math.round(value)}</strong></div>)}</div><PenaltyDetails score={clip.score} /></>;
}
