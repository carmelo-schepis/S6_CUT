import { useCallback, useState } from "react";
import { editorialStyleLabel } from "../editorial-styles";
import { BriefcaseBusiness, ExternalLink, Pause, Play, RefreshCw } from "lucide-react";
import { controlJob, listVideoOnlyDownloads, readableError } from "../api";
import type { Job, Project, VideoDownloadTask } from "../types";
import { usePoll } from "../use-poll";
import { Thumb, isLive } from "./downloader-view";
import { DownloadProgressBar } from "./video-only-download";
import { Button, EmptyState, Message, PageHeader, Progress, StatusBadge, formatAge } from "./common";
import { canRetryFailedOutputs } from "../project-status";
import { placeCuts, stripSeconds } from "../source-strip";
import { activeDownload, downloadFacts, formatSeconds, groupWarnings, isRoutineNote, jobFacts } from "../status-format";

// The queue keeps every job forever; rendering all of them produced a
// ~15,000px page that took seconds to settle. Show the recent window by default.
const JOB_LIMIT = 20;

// Jobs read as days rather than one even run of rows: the day heading and the
// space around it do the separating that per-row hairlines used to.
export function dayLabel(iso: string, now = new Date()): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "Earlier";
  const start = (value: Date) => new Date(value.getFullYear(), value.getMonth(), value.getDate()).getTime();
  const days = Math.round((start(now) - start(date)) / 86_400_000);
  if (days <= 0) return "Today";
  if (days === 1) return "Yesterday";
  return date.toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric" });
}

export function groupByDay(jobs: Job[], now = new Date()): [string, Job[]][] {
  const groups = new Map<string, Job[]>();
  for (const job of jobs) {
    const label = dayLabel(job.updatedAt, now);
    groups.set(label, [...(groups.get(label) || []), job]);
  }
  return [...groups];
}

const DOWNLOAD_LIMIT = 5;

/** Video downloads run in their own engine queue, so they are read here and shown above project jobs. */
function recentDownloads(list: VideoDownloadTask[], now: number) {
  const seen = new Set<string>();
  return list.filter((task) => {
    if (seen.has(task.url)) return false;
    seen.add(task.url);
    return isLive(task) || now - (Date.parse(task.updatedAt) || 0) < 86_400_000;
  }).slice(0, DOWNLOAD_LIMIT);
}

/** Video downloads run in their own engine queue, so they are read here and shown above project jobs. */
function useRecentDownloads() {
  const [tasks, setTasks] = useState<VideoDownloadTask[]>([]);
  const load = useCallback(async () => {
    try { setTasks(recentDownloads(await listVideoOnlyDownloads(), Date.now())); } catch { /* The Downloader page reports list errors; Jobs keeps the last rows. */ }
  }, []);
  usePoll(load, tasks.some(isLive) ? 1_200 : 15_000);
  return tasks;
}

function DownloadJobs({ tasks, onOpen }: { tasks: VideoDownloadTask[]; onOpen: () => void }) {
  return <section className="jobs-day jobs-downloads" aria-label="Downloads"><h2 className="jobs-day-heading">Downloads</h2><div className="jobs-list">
    {tasks.map((task) => {
      const title = task.title || task.url;
      return <article className="job-card download-job" key={task.id} data-download-id={task.id}>
        <Thumb src={task.thumbnailUrl} className="job-thumb" />
        <div className="job-main">
          <div><strong title={title}>{title}</strong>{!isLive(task) && <StatusBadge state={task.state} />}</div>
          {isLive(task)
            ? <DownloadProgressBar task={task} ariaLabel={`Download progress: ${title}`} />
            : <p>Video download · {formatAge(task.updatedAt)}</p>}
        </div>
        <div className="job-actions"><Button aria-label={`Open in Downloader: ${title}`} onClick={onOpen}><ExternalLink size={14} /> Open</Button></div>
      </article>;
    })}
  </div></section>;
}

// Drawn in this order, so in a crowded strip a failed cut still shows.
const cutStates = ["queued", "complete", "rendering", "failed"] as const;

/** The Workspace's source strip, laid flat: which parts of the recording became clips. One path per state, so 500 cuts cost what five do. */
function JobCuts({ job }: { job: Job }) {
  const seconds = stripSeconds(job);
  const cuts = placeCuts(job.clips, seconds);
  if (!cuts.length) return null;
  return <div className="job-cuts">
    <svg viewBox="0 0 100 1" preserveAspectRatio="none" role="img" aria-label={`${cuts.length} cut${cuts.length === 1 ? "" : "s"} from ${formatSeconds(seconds)} of recording`}>
      {cutStates.map((state) => <path key={state} className={state} d={cuts.filter((cut) => cut.clip.state === state).map((cut) => `M${cut.at.toFixed(2)} 0h${Math.max(.6, cut.size).toFixed(2)}v1h-${Math.max(.6, cut.size).toFixed(2)}z`).join("")} />)}
    </svg>
    <span aria-hidden="true">{formatSeconds(seconds)}</span>
  </div>;
}

export function JobsView({ onOpenProject, onOpenDownloader, jobs, projects = [], onRefresh }: { onOpenProject: (id: string, jobId: string) => void; onOpenDownloader?: () => void; jobs: Job[]; projects?: Pick<Project, "id" | "name">[]; onRefresh: () => Promise<void> }) {
  const names = new Map(projects.map((project) => [project.id, project.name]));
  const downloads = useRecentDownloads();
  const [error, setError] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false);
  // Jobs are shell state. Keeping the refresh here would create a second
  // independent /jobs poll and could race the activity indicator's source.
  const load = () => { void onRefresh().then(() => setError(null)); };
  const action = async (job: Job, next: "pause" | "resume" | "retry-failed" | "retry-import") => { try { await controlJob(job.id, next); load(); } catch (cause) { setError(readableError(cause)); } };
  return <div className="page jobs-page"><PageHeader title="Jobs & recovery" actions={<><span className="section-count">{jobs.length} total</span><Button onClick={load}><RefreshCw size={14} /> Refresh</Button></>} />
    {error && <Message>{error}</Message>}
    {downloads.length > 0 && <DownloadJobs tasks={downloads} onOpen={() => onOpenDownloader?.()} />}
    {jobs.length ? <>{groupByDay(showAll ? jobs : jobs.slice(0, JOB_LIMIT)).map(([day, dayJobs]) => <section className="jobs-day" key={day} aria-label={day}><h2 className="jobs-day-heading">{day}</h2><div className="jobs-list">{dayJobs.map((job) => <article className="job-card" key={job.id} data-job-id={job.id} data-project-id={job.projectId}>{job.mode !== "clip" && <div className="job-mode">Legacy</div>}{(() => { const still = job.clips.find((clip) => clip.thumbnailUrl); return <Thumb key={still?.blobId ?? "none"} src={still?.thumbnailUrl} className="job-thumb" pictureRatio={still?.width && still.height ? still.width / still.height : null} />; })()}<div className="job-main">{(() => {
        const name = names.get(job.projectId);
        const ready = job.clips.filter((clip) => clip.state === "complete").length;
        const finished = job.state === "complete";
        // A finished run's label is usually its count in other words ("1 fast cut ready"), so the row says it once.
        const stage = finished && /^\d+ .*ready$/.test(job.stageLabel) ? "" : job.stageLabel;
        const live = activeDownload(job);
        const download = live ? downloadFacts(live) : null;
        const facts = jobFacts(job);
        // How a run went belongs to its Workspace; a row here only says what needs a look, why it stopped first.
        const stopped = ["failed", "stalled"].includes(job.state) && job.error;
        const notes = groupWarnings([...(stopped ? [stopped] : []), ...job.warnings.filter((warning) => !isRoutineNote(warning) && warning !== stopped)]);
        const settled = ["complete", "failed", "cancelled_kept"].includes(job.state);
        return <>
          <div><strong title={name}>{name || job.stageLabel}</strong><StatusBadge state={job.state} /></div>
          <p>{name && stage && `${stage} · `}<span className="job-style">{editorialStyleLabel(job.style, job.sourceProfile)}</span> · {formatAge(job.updatedAt)}{finished ? ` · ${ready} output${ready === 1 ? "" : "s"} ready` : ready > 0 && ` · ${ready} of ${job.clips.length} clips ready`}</p>
          <JobCuts job={job} />
          {download && <dl className="job-download" aria-label="Download">
            <div><dt>{download.phase}</dt><dd>{download.transferred}</dd></div>
            {download.speed && <div><dt>Speed</dt><dd>{download.speed}</dd></div>}
          </dl>}
          {!settled && <Progress value={facts.percent} indeterminate={facts.indeterminate} label={facts.stage} />}
          {notes.length > 0 && <small className="job-note">{notes[0].scope ? `${notes[0].scope}: ` : ""}{notes[0].message}{notes.length > 1 ? ` (+${notes.length - 1} more)` : ""}</small>}
        </>;
      })()}</div><div className="job-actions"><Button onClick={() => onOpenProject(job.projectId, job.id)}><ExternalLink size={14} /> Open</Button>{job.mode === "clip" && ["active", "queued", "recovered"].includes(job.state) && <Button aria-label={`Pause job: ${names.get(job.projectId) || job.stageLabel}`} title="Pause job" onClick={() => action(job, "pause")}><Pause size={14} /></Button>}{job.mode === "clip" && job.state === "paused" && <Button aria-label={`Resume job: ${names.get(job.projectId) || job.stageLabel}`} title="Resume job" onClick={() => action(job, "resume")}><Play size={14} /></Button>}{canRetryFailedOutputs(job) && (() => { const label = job.clips.some((clip) => clip.state === "failed") ? "Retry failed clips" : "Retry failed work"; return <Button aria-label={`${label}: ${names.get(job.projectId) || job.stageLabel}`} title={label} onClick={() => action(job, "retry-failed")}><RefreshCw size={14} /></Button>; })()}{job.mode === "clip" && (job.canRetryImport ?? Boolean(job.downloadProgress)) && ["failed", "stalled", "cancelled_kept"].includes(job.state) && <Button onClick={() => action(job, "retry-import")}><RefreshCw size={14} /> Retry import</Button>}</div></article>)}</div></section>)}
      {jobs.length > JOB_LIMIT && <button className="show-all-projects" onClick={() => setShowAll(!showAll)} aria-expanded={showAll}>{showAll ? `Show recent ${JOB_LIMIT}` : `Show all ${jobs.length} jobs`}</button>}</>
      : <EmptyState icon={<BriefcaseBusiness size={30} />} title="No jobs yet">Create a Clip project. Live stages, partial results, recovery, and scoped retry will appear here.</EmptyState>}
  </div>;
}
