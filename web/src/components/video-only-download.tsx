import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Download } from "lucide-react";
import { createVideoOnlyDownload, getVideoOnlyDownload, readableError } from "../api";
import type { VideoDownloadTask } from "../types";
import { Button, formatBytes } from "./common";

const STORAGE_KEY = "s6-cut.video-download-only-task";

// Mirrors YOUTUBE_HOSTS in engine/security.py. Match hosts exactly: stripping
// "www." would let through hosts such as www.music.youtube.com that the engine refuses.
const YOUTUBE_HOSTS = ["youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com"];

export function isYouTubeUrl(value: string) {
  try {
    const parsed = new URL(value.trim());
    return parsed.protocol === "https:" && YOUTUBE_HOSTS.includes(parsed.hostname) && !parsed.username && !parsed.password && !parsed.port;
  } catch {
    return false;
  }
}

/** The one video a link names, by the rules of validate_youtube_url in engine/security.py. */
export function youtubeId(value: string) {
  if (!isYouTubeUrl(value)) return null;
  const parsed = new URL(value.trim());
  const path = parsed.pathname.split("/").filter(Boolean);
  const ids = parsed.hostname === "youtu.be" ? path
    : path.length === 1 && path[0] === "watch" ? parsed.searchParams.getAll("v")
      : path.length === 2 && ["shorts", "embed", "live"].includes(path[0]) ? path.slice(1) : [];
  const id = ids.length === 1 ? ids[0] : null;
  return id && /^[A-Za-z0-9_-]{11}$/.test(id) ? id : null;
}

/** Bytes only move while downloading; every other live phase has no honest percentage. */
export function DownloadProgressBar({ task, ariaLabel = "YouTube download progress" }: { task: VideoDownloadTask | null; ariaLabel?: string }) {
  const downloading = task?.phase === "downloading";
  const percent = downloading && task.percent != null ? Math.floor(task.percent) : null;
  const label = downloading ? "Downloading" : task?.message || "Starting download";
  const received = downloading && task.downloadedBytes > 0
    ? `${formatBytes(task.downloadedBytes)}${task.totalBytes ? ` of ${formatBytes(task.totalBytes)}` : ""}` : null;
  return <div className="video-only-progress">
    <div className="video-only-progress-facts">
      <span role="status">{label}</span>
      {received && <small>{received}</small>}
      {percent != null && <b>{percent}%</b>}
    </div>
    <div className={`video-only-progress-track${percent == null ? " indeterminate" : ""}`} role="progressbar" aria-label={ariaLabel} aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent ?? undefined} aria-valuetext={percent == null ? label : undefined}>
      <span style={percent == null ? undefined : { width: `${percent}%` }} />
    </div>
  </div>;
}

export function VideoOnlyDownload({ url }: { url: string }) {
  const [task, setTask] = useState<VideoDownloadTask | null>(null);
  const [taskForVideo, setTaskForVideo] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [errorForVideo, setErrorForVideo] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [restoringTask, setRestoringTask] = useState(() => {
    try { return typeof window !== "undefined" && Boolean(window.localStorage.getItem(STORAGE_KEY)); }
    catch { return false; }
  });
  const requestInFlight = useRef(false);
  const isMounted = useRef(false);
  const automaticDownloadId = useRef<string | null>(null);
  const autoDownloadPending = useRef<string | null>(null);
  const downloadLink = useRef<HTMLAnchorElement>(null);
  const currentVideoId = youtubeId(url);
  const latestVideoId = useRef(currentVideoId);
  useLayoutEffect(() => {
    latestVideoId.current = currentVideoId;
    isMounted.current = true;
    return () => { isMounted.current = false; };
  }, [currentVideoId]);
  const currentTask = useMemo(() => task && currentVideoId && taskForVideo === currentVideoId ? task : null, [task, taskForVideo, currentVideoId]);

  useEffect(() => {
    let alive = true;
    let id: string | null;
    try { id = window.localStorage.getItem(STORAGE_KEY); }
    catch { return; }
    if (!id) return;
    void getVideoOnlyDownload(id).then((saved) => {
      if (!alive) return;
      const videoId = youtubeId(saved.url);
      setTask(saved);
      setTaskForVideo(videoId);
      if (saved.state === "queued" || saved.state === "active") autoDownloadPending.current = saved.id;
    }).catch(() => {
      if (alive) {
        try { window.localStorage.removeItem(STORAGE_KEY); } catch { /* Ignore unavailable browser storage. */ }
      }
    }).finally(() => {
      if (alive) setRestoringTask(false);
    });
    return () => { alive = false; };
  }, []);

  useEffect(() => {
    if (!currentTask || currentTask.state === "complete" || currentTask.state === "failed") return;
    let alive = true;
    const poll = window.setInterval(() => {
      void getVideoOnlyDownload(currentTask.id).then((fresh) => {
        if (!alive || latestVideoId.current !== currentVideoId || youtubeId(fresh.url) !== currentVideoId) return;
        setTask(fresh);
        setError(null);
        setErrorForVideo(null);
      }).catch((cause: unknown) => {
        if (alive && latestVideoId.current === currentVideoId) {
          setError(readableError(cause));
          setErrorForVideo(currentVideoId);
        }
      });
    }, 1200);
    return () => { alive = false; window.clearInterval(poll); };
  }, [currentTask, currentVideoId]);

  useEffect(() => {
    if (!currentTask || currentTask.state !== "complete" || !currentTask.downloadUrl
      || autoDownloadPending.current !== currentTask.id || automaticDownloadId.current === currentTask.id) return;
    if (latestVideoId.current !== currentVideoId) return;
    automaticDownloadId.current = currentTask.id;
    autoDownloadPending.current = null;
    downloadLink.current?.click();
  }, [currentTask, currentVideoId]);

  const start = async () => {
    const videoId = youtubeId(url);
    if (requestInFlight.current) return;
    if (!videoId) {
      setError("Enter a valid HTTPS YouTube URL.");
      setErrorForVideo(url);
      return;
    }
    requestInFlight.current = true;
    setSubmitting(true);
    setError(null);
    setErrorForVideo(null);
    try {
      let next: VideoDownloadTask;
      if (currentTask?.state === "complete") {
        next = await getVideoOnlyDownload(currentTask.id);
      } else {
        if (currentTask && (currentTask.state === "queued" || currentTask.state === "active")) return;
        next = await createVideoOnlyDownload(url.trim());
      }
      if (!isMounted.current || latestVideoId.current !== videoId || youtubeId(next.url) !== videoId) return;
      setTask(next);
      setTaskForVideo(videoId);
      try { window.localStorage.setItem(STORAGE_KEY, next.id); } catch { /* Keep the current interaction working without browser storage. */ }
      if (next.state === "complete" && next.downloadUrl) {
        autoDownloadPending.current = null;
        automaticDownloadId.current = next.id;
        if (downloadLink.current) {
          downloadLink.current.href = next.downloadUrl;
          downloadLink.current.download = next.filename || "";
          downloadLink.current.click();
        }
      } else if (next.state === "queued" || next.state === "active") {
        autoDownloadPending.current = next.id;
      }
    } catch (cause) {
      if (isMounted.current && latestVideoId.current === videoId) {
        setError(readableError(cause));
        setErrorForVideo(videoId);
      }
    } finally {
      requestInFlight.current = false;
      if (isMounted.current) setSubmitting(false);
    }
  };

  const pending = restoringTask || submitting || currentTask?.state === "queued" || currentTask?.state === "active";
  const requestError = error && (errorForVideo === currentVideoId || errorForVideo === url) ? error : null;
  const taskError = currentTask?.state === "failed" ? currentTask.error : null;
  const visibleError = requestError || taskError;
  const shortError = visibleError ? visibleError.split(/[\r\n]/, 1)[0].trim().slice(0, 120) : null;
  return <div className="video-only-download">
    <Button type="button" variant="secondary" disabled={!url.trim() || Boolean(pending)} onClick={() => void start()}>
      <Download size={15} /> {pending ? "Downloading…" : "Download video"}
    </Button>
    {pending && !restoringTask && <DownloadProgressBar task={currentTask} />}
    {shortError && <p className="form-error" role="alert">{shortError}</p>}
    <a ref={downloadLink} href={currentTask?.downloadUrl || undefined} download={currentTask?.filename || undefined} hidden aria-hidden="true" tabIndex={-1} />
  </div>;
}
