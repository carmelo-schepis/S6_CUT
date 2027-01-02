import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Download, Film, Link2 } from "lucide-react";
import { createVideoOnlyDownload, getVideoOnlyDownload, listVideoOnlyDownloads, readableError } from "../api";
import { usePoll } from "../use-poll";
import type { VideoDownloadTask } from "../types";
import { Button, EmptyState, Message, PageHeader, StatusBadge, formatAge, formatBytes } from "./common";
import { barFill } from "./lazy-video-thumbnail";
import { DownloadProgressBar, youtubeId } from "./video-only-download";

const LIVE_POLL_MS = 1_200;
const IDLE_POLL_MS = 15_000;
const stripQuery = (url: string) => url.split("?")[0];
const firstLine = (value: string) => value.split(/[\r\n]/, 1)[0].trim().slice(0, 120);
export const isLive = (task: VideoDownloadTask) => task.state === "queued" || task.state === "active";

/** Keeps the first signed link that loaded; a re-signed link only replaces it if the first one fails. */
export function Thumb({ src, glow = false, className = "downloader-thumb", pictureRatio }: { src?: string | null; glow?: boolean; className?: string; pictureRatio?: number | null }) {
  const [shown, setShown] = useState<string | null>(src ?? null);
  const [failed, setFailed] = useState(false);
  const latest = useRef<string | null>(src ?? null);
  useEffect(() => { latest.current = src ?? null; }, [src]);
  if (src && (!shown || stripQuery(src) !== stripQuery(shown))) {
    setShown(src);
    setFailed(false);
  }
  const ok = Boolean(shown && !failed);
  const fill = ok ? barFill(shown!, pictureRatio) : undefined;
  return <span className={fill ? `${className} still-filled` : className} style={fill}>
    {ok
      ? <img src={shown!} alt="" loading="lazy" decoding="async" draggable={false} onError={() => {
        const next = latest.current;
        if (next && next !== shown) setShown(next);
        else setFailed(true);
      }} />
      : <Film size={22} aria-hidden="true" />}
    {/* Same URL as the thumbnail, so the browser reuses the image it already has. */}
    {glow && ok && <img className="downloader-glow" src={shown!} alt="" aria-hidden="true" draggable={false} />}
  </span>;
}

function saveFile(url: string, filename?: string | null) {
  const link = document.createElement("a");
  link.href = url;
  link.download = filename || "youtube-video.mp4";
  link.hidden = true;
  document.body.appendChild(link);
  link.click();
  link.remove();
}

const time = (task: VideoDownloadTask) => Date.parse(task.updatedAt) || 0;

export function DownloaderView() {
  const [tasks, setTasks] = useState<VideoDownloadTask[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [listError, setListError] = useState<string | null>(null);
  const [url, setUrl] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const [savingIds, setSavingIds] = useState<ReadonlySet<string>>(new Set());
  const mounted = useRef(false);
  const submitInFlight = useRef(false);
  /** Task ids created on this visit that still owe the browser one automatic save. */
  const submitted = useRef(new Set<string>());
  const saving = useRef(new Set<string>());
  /** POST results, so a list read that started before a POST cannot drop or roll back its task. */
  const postSeq = useRef(0);
  const posted = useRef<{ seq: number; task: VideoDownloadTask }[]>([]);
  /** Ids present on the first successful read; rows added later slide in. */
  const initialIdsRef = useRef<Set<string> | null>(null);
  const [initialIds, setInitialIds] = useState<ReadonlySet<string> | null>(null);
  /** Ids seen queued or active, so the switch to complete can be marked once. */
  const seenLive = useRef(new Set<string>());
  const [finished, setFinished] = useState<ReadonlySet<string>>(new Set());

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const load = useCallback(async () => {
    const startedAt = postSeq.current;
    try {
      const list = await listVideoOnlyDownloads();
      if (!mounted.current) return;
      if (!initialIdsRef.current) {
        initialIdsRef.current = new Set(list.map((task) => task.id));
        setInitialIds(initialIdsRef.current);
      }
      const merged = new Map(list.map((task) => [task.id, task]));
      for (const entry of posted.current) {
        if (entry.seq <= startedAt) continue;
        const current = merged.get(entry.task.id);
        if (!current || time(current) < time(entry.task)) merged.set(entry.task.id, entry.task);
      }
      const next = [...merged.values()];
      const done: string[] = [];
      for (const task of next) {
        if (isLive(task)) seenLive.current.add(task.id);
        else if (seenLive.current.delete(task.id) && task.state === "complete") done.push(task.id);
      }
      if (done.length) {
        setFinished((current) => new Set([...current, ...done]));
        window.setTimeout(() => {
          if (mounted.current) setFinished((current) => new Set([...current].filter((id) => !done.includes(id))));
        }, 1_600);
      }
      setTasks(next);
      setListError(null);
    } catch (cause) {
      if (mounted.current) setListError(readableError(cause));
    } finally {
      if (mounted.current) setLoaded(true);
    }
  }, []);

  const visible = useMemo(() => {
    const newest = new Map<string, VideoDownloadTask>();
    for (const task of [...tasks].sort((a, b) => (Date.parse(b.createdAt) || 0) - (Date.parse(a.createdAt) || 0))) {
      if (!newest.has(task.url)) newest.set(task.url, task);
    }
    return [...newest.values()];
  }, [tasks]);

  const runNow = usePoll(load, tasks.some(isLive) ? LIVE_POLL_MS : IDLE_POLL_MS);

  const setRowError = (id: string, message: string | null) => setRowErrors((current) => {
    if (message === null) {
      if (!(id in current)) return current;
      const rest = { ...current };
      delete rest[id];
      return rest;
    }
    return { ...current, [id]: firstLine(message) || "Something went wrong." };
  });

  const save = useCallback(async (id: string) => {
    if (saving.current.has(id)) return;
    saving.current.add(id);
    setSavingIds(new Set(saving.current));
    try {
      const fresh = await getVideoOnlyDownload(id);
      if (!mounted.current) return;
      if (!fresh.downloadUrl) {
        setRowError(id, firstLine(fresh.error || "") || "This file is no longer available. Download it again.");
        void runNow();
        return;
      }
      setRowError(id, null);
      saveFile(fresh.downloadUrl, fresh.filename);
    } catch (cause) {
      if (mounted.current) setRowError(id, readableError(cause));
    } finally {
      saving.current.delete(id);
      if (mounted.current) setSavingIds(new Set(saving.current));
    }
  }, [runNow]);

  // A task made on this visit saves itself once when it completes. The id leaves
  // the set before the save starts, so re-renders and overlapping polls cannot repeat it.
  useEffect(() => {
    for (const task of tasks) {
      if (task.state === "complete" && submitted.current.delete(task.id)) void save(task.id);
    }
  }, [tasks, save]);


  const start = async (value: string, retryId?: string) => {
    if (submitInFlight.current) return;
    if (!youtubeId(value)) {
      setFormError("Enter a valid HTTPS YouTube URL.");
      return;
    }
    submitInFlight.current = true;
    setSubmitting(true);
    setFormError(null);
    if (retryId) setRowError(retryId, null);
    try {
      const task = await createVideoOnlyDownload(value.trim());
      if (!mounted.current) return;
      posted.current = [...posted.current.slice(-19), { seq: ++postSeq.current, task }];
      submitted.current.add(task.id);
      setTasks((current) => [task, ...current.filter((item) => item.id !== task.id)]);
      if (!retryId) setUrl("");
    } catch (cause) {
      if (mounted.current) {
        if (retryId) setRowError(retryId, readableError(cause));
        else setFormError(readableError(cause));
      }
    } finally {
      submitInFlight.current = false;
      if (mounted.current) setSubmitting(false);
    }
  };

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    void start(url);
  };

  return <div className="page downloader-page">
    <PageHeader title="Downloader" />
    <form className="downloader-form" onSubmit={onSubmit} noValidate>
      <div className="downloader-bar" data-invalid={formError ? true : undefined}>
        <Link2 className="downloader-bar-icon" size={18} aria-hidden="true" />
        <label className="sr-only" htmlFor="downloader-url">YouTube URL</label>
        <input id="downloader-url" type="text" inputMode="url" autoComplete="off" spellCheck={false} placeholder="Paste a YouTube link" value={url}
          aria-invalid={formError ? true : undefined} aria-describedby={formError ? "downloader-url-error" : undefined} onChange={(event) => { setUrl(event.target.value); if (formError) setFormError(null); }} />
        <Button type="submit" variant="primary" disabled={submitting}><Download size={15} /> Download video</Button>
      </div>
      <p className="form-hint">Public YouTube links only. DRM and access controls are never bypassed.</p>
      {formError && <p id="downloader-url-error" className="form-error" role="alert">{formError}</p>}
    </form>
    {listError && <Message>{listError}</Message>}
    {!loaded ? <p className="muted downloader-loading" role="status">Loading downloads…</p>
      : visible.length ? <ul className="downloader-list" aria-label="Recent downloads">
        {visible.map((task) => {
          const title = task.title || task.url;
          const size = task.totalBytes || task.downloadedBytes;
          const rowError = rowErrors[task.id];
          const live = isLive(task);
          const classes = ["downloader-row", live ? "is-live" : "",
            initialIds && !initialIds.has(task.id) ? "is-new" : "", finished.has(task.id) ? "is-finished" : ""].filter(Boolean).join(" ");
          return <li className={classes} key={task.id} data-task-id={task.id} data-state={task.state}>
            <Thumb src={task.thumbnailUrl} glow={live} />
            <div className="downloader-body">
              <strong className="downloader-title" title={title}>{title}</strong>
              {!live && <div className="downloader-meta">
                {task.state === "complete" && <><span className="downloader-format">MP4</span>{size > 0 && <span>{formatBytes(size)}</span>}</>}
                {task.state === "failed" && <StatusBadge state="failed" />}
                <span className="downloader-age">{formatAge(task.updatedAt)}</span>
              </div>}
              {live && <DownloadProgressBar task={task} ariaLabel={`Download progress: ${title}`} />}
              {task.state === "failed" && <p className="downloader-error">{firstLine(task.error || "") || "Download failed."}</p>}
              {rowError && <p className="form-error downloader-error" role="alert">{rowError}</p>}
            </div>
            <div className="downloader-actions">
              {task.state === "complete" && <Button variant="secondary" aria-label={`Save MP4: ${title}`} disabled={savingIds.has(task.id)} onClick={() => void save(task.id)}><Download size={15} /> Save MP4</Button>}
              {task.state === "failed" && <Button aria-label={`Retry download: ${title}`} disabled={submitting} onClick={() => void start(task.url, task.id)}>Retry</Button>}
            </div>
          </li>;
        })}
      </ul>
        : !listError && <EmptyState icon={<Download size={30} />} title="No downloads yet" />}
  </div>;
}
