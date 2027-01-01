import { Suspense, lazy, useCallback, useEffect, useRef, useState, type PointerEvent } from "react";
import { ChevronsLeft, ChevronsRight, CircleHelp, BriefcaseBusiness, Download, Film, FolderKanban, Library, LoaderCircle, Scissors, Settings, SlidersHorizontal } from "lucide-react";
import { getHealth, listJobs, listProfiles, listProjects, readableError } from "./api";
import { DownloaderView } from "./components/downloader-view";
import { JobsView } from "./components/jobs-view";
import { LibraryView } from "./components/library-view";
import { ProjectsView } from "./components/projects-view";
import { SettingsView } from "./components/settings-view";
import { Message, StatusBadge } from "./components/common";
import { WorkspaceView } from "./components/workspace-view";
import { WorkspaceProgressIndicator } from "./components/workspace-progress-indicator";
import { ShortsEditorView } from "./components/shorts-editor-view";
import { HelpDialog } from "./components/help-dialog";
import { PwaStatus } from "./components/pwa-status";
import { hasLiveWork, jobPollInterval, workspaceActivity } from "./project-status";
import { selectWorkspaceJob, type WorkspaceJobSelection } from "./workspace-job-selector";
import { onLibraryChanged } from "./library-sync";
import { usePoll } from "./use-poll";
import { revealApp, revealWhenReady } from "./startup";
import type { Health, Job, Project, ProviderProfile } from "./types";
import { isOllamaOn, isOpenRouterOn } from "./types";

type Page = "projects" | "library" | "workspace" | "shorts-editor" | "downloader" | "jobs" | "settings";

/**
 * Liveness cadence. The poll is self-scheduling, so this is the gap *after* a
 * read settles: a slow engine stretches the cadence instead of stacking reads.
 */
const HEALTH_POLL_MS = 5_000;

/** Per-browser convenience: whether the desktop sidebar is collapsed to icons.
 *  Collapsed by default; only an explicit "0" (pinned open via the toggle) expands it. */
const RAIL_COLLAPSED_KEY = "s6.rail.collapsed";
/** Hover intent: crossing the rail on the way somewhere else does not open it. */
export const RAIL_PEEK_DELAY_MS = 150;

// `label` is the rail caption and must fit the rail without truncating;
// `name` is the full accessible/breadcrumb name.
const nav: { id: Page; label: string; name: string; icon: typeof Film }[] = [
  { id: "projects", label: "Projects", name: "Projects", icon: FolderKanban },
  { id: "library", label: "Library", name: "Library", icon: Library },
  { id: "workspace", label: "Workspace", name: "Workspace", icon: SlidersHorizontal },
  { id: "shorts-editor", label: "Editor", name: "Shorts Editor", icon: Scissors },
  { id: "downloader", label: "Downloader", name: "Downloader", icon: Download },
  { id: "jobs", label: "Jobs", name: "Jobs", icon: BriefcaseBusiness },
  { id: "settings", label: "Settings", name: "Settings", icon: Settings },
];

/**
 * The iPhone/iPad status view is its own chunk: desktop browsers never download
 * its code or styles. If the chunk cannot load (offline, or a deploy replaced
 * it) the customer gets a way out instead of an empty screen.
 */
function MobileLoadFailed() {
  useEffect(() => { revealApp(); }, []);
  return <main className="m-load-failed" role="alert" style={{ display: "grid", gap: 12, justifyItems: "start", padding: 24 }}><p>The status view could not be loaded.</p><button type="button" onClick={() => window.location.reload()}>Reload</button></main>;
}
const MobileApp = lazy(() => import("./components/mobile/mobile-app").catch(() => ({ default: MobileLoadFailed })));

function isIOSDevice(): boolean {
  if (typeof navigator === "undefined") return false;
  const ua = navigator.userAgent;
  return /iPhone|iPad|iPod/i.test(ua) || (/Macintosh/i.test(ua) && navigator.maxTouchPoints > 1);
}

export function App() {
  const iosViewer = isIOSDevice();
  const [initialDataLoaded, setInitialDataLoaded] = useState(false);
  const [projectsReady, setProjectsReady] = useState(false);
  const onProjectsReady = useCallback(() => setProjectsReady(true), []);
  useEffect(() => {
    // The status view reveals itself once its chunk has loaded.
    if (iosViewer) return;
    if (initialDataLoaded && projectsReady) return revealWhenReady();
  }, [iosViewer, initialDataLoaded, projectsReady]);

  const [page, setPage] = useState<Page>("projects");
  const [projects, setProjects] = useState<Project[]>([]);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);
  const [workspaceSelection, setWorkspaceSelection] = useState<WorkspaceJobSelection>(null);
  const workspaceSelectionRef = useRef(workspaceSelection);
  const [followWorkspace, setFollowWorkspace] = useState(true);
  const followWorkspaceRef = useRef(followWorkspace);
  const projectsRef = useRef(projects);
  const [selectedLibraryAssetId, setSelectedLibraryAssetId] = useState<string | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [healthChecked, setHealthChecked] = useState(false);
  const [profiles, setProfiles] = useState<ProviderProfile[]>([]);
  const [profilesLoaded, setProfilesLoaded] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [helpOpen, setHelpOpen] = useState(false);
  const [railCollapsed, setRailCollapsed] = useState(() => {
    try { return localStorage.getItem(RAIL_COLLAPSED_KEY) !== "0"; } catch { return true; }
  });
  const toggleRail = () => setRailCollapsed((collapsed) => {
    try { localStorage.setItem(RAIL_COLLAPSED_KEY, collapsed ? "0" : "1"); } catch { /* Storage can be unavailable in hardened browsers. */ }
    return !collapsed;
  });
  // A folded rail peeks open over the page only once the pointer has rested on
  // it, and folds again the moment the pointer leaves or a destination is
  // chosen. A plain :hover peek stayed open after a click while the pointer sat
  // where the wide rail now covered the page, hiding the controls underneath.
  const [railPeek, setRailPeek] = useState(false);
  const railPeekTimer = useRef<number | undefined>(undefined);
  const cancelRailPeek = () => { window.clearTimeout(railPeekTimer.current); railPeekTimer.current = undefined; };
  const startRailPeek = () => { cancelRailPeek(); railPeekTimer.current = window.setTimeout(() => setRailPeek(true), RAIL_PEEK_DELAY_MS); };
  const endRailPeek = () => { cancelRailPeek(); setRailPeek(false); };
  // Keyboard focus also holds the folded rail open, and pressing the mouse drops
  // that focus. Peek for the press, or the rail folds between press and release
  // and the click misses the destination under the pointer.
  const holdRailForPress = (event: PointerEvent<HTMLElement>) => { if (event.currentTarget.querySelector(":focus-visible")) { cancelRailPeek(); setRailPeek(true); } };
  useEffect(() => cancelRailPeek, []);
  const refreshRevision = useRef(0);

  // `getHealth` aborts itself after HEALTH_TIMEOUT_MS, so a wedged engine
  // rejects here instead of leaving the promise pending forever — which used to
  // strand the shell on "Connecting to local engine…" with no way back.
  // `healthChecked` flips on settle either way, so the alert and its Retry
  // always appear.
  const pollHealth = useCallback(() => getHealth()
    .then((value) => { setHealth(value); setError(null); }, (cause) => { setHealth(null); setError(readableError(cause)); })
    .finally(() => setHealthChecked(true)), []);
  // Owns the first health read as well: routing every read through one poll is
  // what keeps a slow engine from accumulating parallel /health requests.
  const runHealth = usePoll(pollHealth, HEALTH_POLL_MS, !iosViewer, true);

  const jobsPollMs = jobPollInterval(jobs);
  const latestJobsSnapshot = useRef<Job[]>([]);

  // Runs immediately on entering Projects: waiting a full interval let a
  // finished project keep showing its creation-time badge while its progress
  // bar already read 100%.
  const pollJobs = useCallback(() => listJobs()
    .then((value) => {
      latestJobsSnapshot.current = value;
      setJobs(value);
      if (!followWorkspaceRef.current) return;
      const availableJobs = value.filter((job) => projectsRef.current.some((project) => project.id === job.projectId));
      const current = workspaceSelectionRef.current;
      const previous = current && projectsRef.current.some((project) => project.id === current.projectId) ? current : null;
      const next = selectWorkspaceJob(availableJobs, previous);
      workspaceSelectionRef.current = next;
      setWorkspaceSelection(next);
      if (next) setSelectedProjectId(next.projectId);
    })
    .catch((cause) => setError(readableError(cause))), []);
  const jobsPollingEnabled = !iosViewer && (page === "projects" || page === "workspace" || hasLiveWork(jobs));
  const runJobs = usePoll(pollJobs, jobsPollMs, jobsPollingEnabled);

  // Each read applies its own slice the moment it settles. Gating all four on a
  // single `allSettled` meant the engine badge kept saying "Connecting…" until
  // the heavy project and job reads returned — so a healthy engine still looked
  // unreachable for as long as the slowest list took.
  const refresh = useCallback(async () => {
    const revision = ++refreshRevision.current;
    const projectsDone = listProjects().then(
      (value) => {
        if (revision !== refreshRevision.current) return;
        projectsRef.current = value;
        setProjects(value);
        // Only *choose* a project when nothing is selected yet. A project can
        // legitimately leave this list while the customer is working in it —
        // its last Library asset was deleted, a folder move, an import stopped
        // before publishing output — and re-pointing the selection at the
        // newest project put a different project's live job behind the
        // Workspace controls, so a "Stop & keep" aimed at this import could
        // stop an unrelated one. Keep the selection instead: the Workspace
        // shows its own "No project selected" state, and the choice re-resolves
        // by itself if the project comes back (Retry import makes it live again).
        setSelectedProjectId((current) => current || value[0]?.id || null);
        const current = workspaceSelectionRef.current;
        const previous = current && value.some((project) => project.id === current.projectId) ? current : null;
        const next = followWorkspaceRef.current
          ? selectWorkspaceJob(latestJobsSnapshot.current.filter((job) => value.some((project) => project.id === job.projectId)), previous)
          : previous;
        workspaceSelectionRef.current = next;
        setWorkspaceSelection(next);
        if (next) setSelectedProjectId(next.projectId);
      },
      () => undefined,
    );

    // Health and jobs go through their polls so a manual Retry can never start
    // a second read alongside the one already in flight.
    const healthDone = runHealth();

    // Only a successful read tells us whether a provider is connected; a failed
    // one leaves provider availability genuinely unknown (see ProjectsView).
    const profilesDone = listProfiles().then((value) => { setProfiles(value); setProfilesLoaded(true); }, () => undefined);
    const jobsDone = runJobs();

    await Promise.allSettled([projectsDone, healthDone, profilesDone, jobsDone]);
    setInitialDataLoaded(true);
  }, [runHealth, runJobs]);

  useEffect(() => {
    if (iosViewer) return;
    void Promise.resolve().then(refresh).catch((cause) => setError(readableError(cause)));
  }, [iosViewer, refresh]);

  useEffect(() => {
    if (iosViewer) return;
    return onLibraryChanged(() => { void refresh(); });
  }, [iosViewer, refresh]);

  useEffect(() => {
    window.scrollTo({ top: 0, behavior: "auto" });
  }, [page]);

  useEffect(() => {
    if (page !== "projects") return;
    const main = document.querySelector<HTMLElement>(".app-main");
    if (!main) return;
    const reducedMotion = typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const sync = () => {
      const scrollY = reducedMotion ? 0 : window.scrollY;
      main.style.setProperty("--projects-scroll", `${scrollY * 0.7}px`);
      main.style.setProperty("--projects-scroll-y", `${scrollY}px`);
      main.style.setProperty("--projects-height", `${main.offsetHeight}px`);
    };
    sync();
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(sync) : null;
    observer?.observe(main);
    window.addEventListener("scroll", sync, { passive: true });
    // Retain the last Projects geometry while its wallpaper fades behind the
    // destination. Resizing it to that page would make the image jump first.
    return () => { window.removeEventListener("scroll", sync); observer?.disconnect(); };
  }, [page]);

  const openProject = (id: string, jobId?: string) => {
    followWorkspaceRef.current = false;
    setFollowWorkspace(false);
    setSelectedProjectId(id);
    const job = jobs.filter((item) => item.projectId === id && item.mode === "clip").sort((left, right) => Date.parse(right.createdAt) - Date.parse(left.createdAt) || right.id.localeCompare(left.id))[0];
    const selection = jobId ? { projectId: id, jobId } : job ? { projectId: id, jobId: job.id } : null;
    workspaceSelectionRef.current = selection;
    setWorkspaceSelection(selection);
    setPage("workspace");
  };
  const resumeWorkspaceFollowing = () => {
    followWorkspaceRef.current = true;
    setFollowWorkspace(true);
    const current = workspaceSelectionRef.current;
    const previous = current && projectsRef.current.some((project) => project.id === current.projectId) ? current : null;
    const selection = selectWorkspaceJob(latestJobsSnapshot.current.filter((job) => projectsRef.current.some((project) => project.id === job.projectId)), previous);
    workspaceSelectionRef.current = selection;
    setWorkspaceSelection(selection);
    if (selection) setSelectedProjectId(selection.projectId);
    void runJobs();
    setPage("workspace");
  };
  const openLibraryAsset = (id: string) => {
    setSelectedLibraryAssetId(id);
    setPage("library");
  };

  const onCreated = (project: Project) => {
    // A refresh that started before creation can omit this project. Invalidate
    // it before merging the authoritative create response.
    refreshRevision.current += 1;
    const nextProjects = [project, ...projectsRef.current.filter((item) => item.id !== project.id)];
    projectsRef.current = nextProjects;
    setProjects(nextProjects);
    // Preserve the current run synchronously before navigating. The newly
    // created project may still be queued, while a /jobs poll already in flight
    // still describes the clip the user should keep seeing.
    const current = workspaceSelectionRef.current;
    const previous = current && nextProjects.some((item) => item.id === current.projectId) ? current : null;
    const selection = selectWorkspaceJob(
      latestJobsSnapshot.current.filter((job) => nextProjects.some((item) => item.id === job.projectId)),
      previous,
    );
    workspaceSelectionRef.current = selection;
    setWorkspaceSelection(selection);
    setSelectedProjectId(selection?.projectId ?? project.id);
    followWorkspaceRef.current = true;
    setFollowWorkspace(true);
    setPage("workspace");

    // The guarded poll picks up the new job without racing the shell's existing
    // /jobs request. If that request began before creation, one guarded follow-up
    // closes the gap without ever putting two /jobs requests on the wire together.
    void runJobs().then(() => {
      const createdJobIsLive = project.mode === "clip" && latestJobsSnapshot.current.some((job) => job.projectId === project.id && job.mode === "clip" && hasLiveWork([job]));
      if (!createdJobIsLive) void runJobs();
    });
  };
  const workspaceProjectId = followWorkspace && workspaceSelection ? workspaceSelection.projectId : selectedProjectId;
  const selected = projects.find((project) => project.id === workspaceProjectId) || null;
  const workspaceProject = selected && workspaceSelection?.projectId === selected.id
    ? { ...selected, latestJobId: workspaceSelection.jobId }
    : selected;
  const activity = workspaceActivity(projects, jobs);
  const activityDescription = activity
    ? `${activity.remainingClips} clip${activity.remainingClips === 1 ? "" : "s"} remaining across ${activity.liveJobCount} active job${activity.liveJobCount === 1 ? "" : "s"}`
    : "";
  const hasSelectedProvider = profiles.some((profile) => profile.selected && profile.openrouterConfigured && profile.textStatus === "connected" && isOpenRouterOn(profile));
  const openProviders = () => setPage("settings");

  if (iosViewer) return <Suspense fallback={null}><MobileApp /></Suspense>;

  return <div className="app-shell" data-rail={railCollapsed ? "collapsed" : "expanded"}>
    {/* First tab stop: lets keyboard users bypass the eight rail destinations
        that otherwise precede page content on every screen. */}
    <a
      className="skip-link"
      href="#main-content"
      onClick={(event) => {
        // The rail is not a router, so the default hash jump would only change
        // the URL; move focus to the heading region explicitly instead.
        event.preventDefault();
        document.getElementById("main-content")?.focus();
      }}
    >Skip to main content</a>
    <aside className="app-rail" aria-label="Primary navigation" data-peek={railPeek ? "open" : undefined} onPointerEnter={(event) => { if (event.pointerType === "mouse") startRailPeek(); }} onPointerLeave={endRailPeek} onPointerDownCapture={holdRailForPress} onClickCapture={endRailPeek}>
      <button className="brand-button" onClick={() => setPage("projects")} aria-label="S6_cut Projects">
        <img src="/icons/icon-192.png" alt="" /><span><span className="brand-accent">S6</span>_cut</span>
      </button>
      <nav>
        {nav.map((item) => {
          const Icon = item.icon;
          const workspace = item.id === "workspace";
          return <button key={item.id} className={page === item.id ? "nav-item active" : "nav-item"} onClick={() => { if (workspace) resumeWorkspaceFollowing(); else setPage(item.id); }} aria-label={item.name} title={item.name} aria-current={page === item.id ? "page" : undefined} aria-describedby={workspace && activity ? "workspace-work-description" : undefined}>
            <span className="nav-icon-wrap">
              <Icon className={workspace ? "nav-main-icon" : undefined} data-testid={workspace ? "workspace-nav-icon" : undefined} size={20} aria-hidden="true" />
              {workspace && activity ? <WorkspaceProgressIndicator
                value={activity.remainingClips}
                isProcessing={activity.isProcessing}
                label={`Loading progress: ${activityDescription}`}
              /> : null}
            </span>
            <span className="nav-label">{item.label}</span>
          </button>;
        })}
      </nav>
      {activity && <span id="workspace-work-description" className="sr-only">Loading progress: {activityDescription}</span>}
      {/* Help sits at the foot of the rail, below the destinations. The engine
          reading is not here: startup is announced once by the engine-startup
          row, and the steady-state status lives in the topbar badge. */}
      <button className="help-launcher" onClick={() => setHelpOpen(true)} aria-label="Open S6 Cut Help">
        <CircleHelp size={18} aria-hidden="true" /><span>Help</span>
      </button>
      {/* The tab on the sidebar's edge pins it open or folds it to icons; while
          folded, hovering the icons peeks the full sidebar over the page. */}
      <button type="button" className="rail-toggle" onClick={toggleRail} aria-label={railCollapsed ? "Expand sidebar" : "Collapse sidebar"} aria-expanded={!railCollapsed} title={railCollapsed ? "Expand sidebar" : "Collapse sidebar"}>
        {railCollapsed ? <ChevronsRight size={14} aria-hidden="true" /> : <ChevronsLeft size={14} aria-hidden="true" />}
      </button>
    </aside>

    <div className="app-main">
      <div className="app-wallpaper" aria-hidden="true" />
      <header className="topbar">
        <div className="topbar-context">
          <span className="mobile-brand"><img src="/icons/icon-192.png" alt="" /> <span><span className="brand-accent">S6</span>_cut</span></span>
          {selected && page === "workspace" ? <><span className="muted">Workspace</span><span className="crumb">/</span><strong>{selected.name}</strong></> : page !== "shorts-editor" && <strong>{nav.find((item) => item.id === page)?.name}</strong>}
        </div>
        <div className="topbar-state">
          {/* Steady-state reading only. Startup is announced once, by the
              engine-startup row below, which stays visible at every width —
              this badge is hidden under 540px. */}
          {health ? <StatusBadge state={health.status === "ready" ? "local" : "fallback"} label={health.status === "ready" ? "Local engine" : "Fallbacks active"} /> : healthChecked ? <StatusBadge state="offline" label="Engine offline" /> : null}
        </div>
      </header>
      <PwaStatus />

      {/* One startup indicator for the whole shell, in the same slot the failure
          alert uses — so "connecting" either resolves or turns into an error
          the customer can act on, in one place, at every viewport. */}
      {!healthChecked && <Message tone="info" className="message-page engine-startup" icon={<LoaderCircle className="spin" aria-hidden="true" />}>Connecting to the local engine…</Message>}
      {error && <Message className="message-page global-alert">Engine unavailable. {error} <button onClick={() => refresh()}>Retry</button></Message>}

      <main id="main-content" tabIndex={-1}>
        {page === "projects" && <ProjectsView onReady={onProjectsReady} health={health} healthChecked={healthChecked} providersLoaded={profilesLoaded} hasSelectedProvider={hasSelectedProvider} selectedProfile={profiles.find((profile) => profile.selected) || null} onConfigureProviders={openProviders} onCreated={onCreated} onSelectLibraryAsset={openLibraryAsset} />}
        {page === "library" && <LibraryView selectedAssetId={selectedLibraryAssetId} />}
        {page === "workspace" && <WorkspaceView key={`${workspaceProject?.id || "none"}:${workspaceProject?.latestJobId || "none"}`} project={workspaceProject} knownJob={jobs.find((job) => job.id === workspaceProject?.latestJobId)} providersLoaded={profilesLoaded} hasSelectedProvider={hasSelectedProvider || Boolean(profiles.find((profile) => profile.selected && isOllamaOn(profile))?.ollamaUrl)} onConfigureProviders={openProviders} onProjectUpdated={refresh} onGoProjects={() => setPage("projects")} />}
        {page === "shorts-editor" && <ShortsEditorView onJobCreated={refresh} />}
        {page === "downloader" && <DownloaderView />}
        {page === "jobs" && <JobsView jobs={jobs} projects={projects} onRefresh={runJobs} onOpenProject={openProject} onOpenDownloader={() => setPage("downloader")} />}
        {page === "settings" && <SettingsView health={health} onHealthRefresh={refresh} onProfilesChanged={setProfiles} onSkipSetup={() => setPage("projects")} />}
      </main>
    </div>
    <HelpDialog open={helpOpen} onClose={() => setHelpOpen(false)} />
  </div>;
}
