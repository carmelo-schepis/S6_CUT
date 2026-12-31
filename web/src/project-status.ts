import type { Job, Project } from "./types";

/** Job states that mean work is still in flight. */
const liveJobStates = new Set(["queued", "active", "paused", "recovered", "stalled"]);
const processingJobStates = new Set(["queued", "active", "recovered"]);

export type WorkspaceActivity = {
  liveJobCount: number;
  remainingClips: number;
  activeJobCount: number;
  isProcessing: boolean;
} | null;

const preClipStages = new Set([
  "queued", "queue", "source", "download", "downloading", "probe", "validation",
  "validating", "validate", "audio", "transcribe", "transcription", "openrouter", "local_planning", "select",
  "boundaries", "plan", "planning",
]);

function nonNegativeInteger(value: number | null | undefined) {
  return typeof value === "number" && Number.isFinite(value) && Number.isInteger(value) && value >= 0 ? value : null;
}

function clampCount(value: number | null | undefined) {
  return typeof value === "number" && Number.isFinite(value) ? Math.max(0, Math.floor(value)) : 0;
}

function remainingForJob(job: Job, project: Project | undefined) {
  const render = job.steps.find((step) => step.id === "render");
  const currentItem = nonNegativeInteger(render?.currentItem);
  const totalItems = nonNegativeInteger(render?.totalItems);
  if (currentItem !== null && totalItems !== null) return Math.max(0, totalItems - currentItem);
  if (job.clips.length > 0) return job.clips.filter((clip) => clip.state !== "complete").length;
  if (project && preClipStages.has(job.stage)) return clampCount(project.requestedCount);
  return 0;
}

/**
 * Summarise live clip production for the shell navigation. This deliberately
 * uses only the server's project and job records, so it remains correct when
 * the workspace view is unmounted.
 */
export function workspaceActivity(projects: Project[], jobs: Job[]): WorkspaceActivity {
  const projectById = new Map(projects.map((project) => [project.id, project]));
  const liveClipJobs = jobs.filter((job) => job.mode === "clip" && liveJobStates.has(job.state));
  if (liveClipJobs.length === 0) return null;
  const activeJobCount = liveClipJobs.filter((job) => processingJobStates.has(job.state)).length;
  return {
    liveJobCount: liveClipJobs.length,
    remainingClips: liveClipJobs.reduce((total, job) => total + remainingForJob(job, projectById.get(job.projectId)), 0),
    activeJobCount,
    isProcessing: activeJobCount > 0,
  };
}

export function hasLiveWork(jobs: Job[]): boolean {
  return jobs.some((job) => liveJobStates.has(job.state));
}

/**
 * The job list carries every clip of every job, so it is a large response.
 * Poll it quickly only while something is actually running; an idle queue does
 * not need a fresh copy every few seconds.
 */
export function jobPollInterval(jobs: Job[]): number {
  return hasLiveWork(jobs) ? 4_000 : 20_000;
}

const retryableFailedJobStates = new Set(["partial", "failed"]);

/** True when the engine accepts bulk `retry-failed` for a clip job (excluding import-only retries). */
export function canRetryFailedOutputs(job: Job | null | undefined): boolean {
  if (!job || job.mode !== "clip" || !retryableFailedJobStates.has(job.state)) return false;
  if (job.state === "failed") {
    if (job.clips.some((clip) => clip.state === "failed")) return true;
    return !job.canRetryImport && !job.downloadProgress;
  }
  return job.clips.some((clip) => clip.state !== "complete")
    || job.stage === "failed"
    || job.steps.some((step) => step.status === "failed");
}

/** True when the engine accepts single-clip retry for a clip on this job. */
export function canRetryClip(job: Job | null | undefined, clip: { state: string }): boolean {
  return Boolean(job && job.mode === "clip" && retryableFailedJobStates.has(job.state) && clip.state === "failed");
}
