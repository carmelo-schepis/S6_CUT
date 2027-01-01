# S6_cut

<p align="center">
  <a href="https://www.cs4.dev/s6_cut"><img src="docs/images/readme-hero.webp" alt="S6_cut, the open-source video studio" width="100%"></a>
</p>

S6_cut is a free, open-source, local-first video studio. Drop a long video or paste an authorised YouTube URL, choose Funny, Serious, Educational, or Hype, and receive independent vertical shorts with local word-timed captions.

There is no S6_cut account, credit system, watermark, artificial usage limit, or mandatory hosted application backend. The web gateway and private media engine run on hardware you control.

<p align="center">
  <img src="docs/images/readme-library.webp" alt="The S6_cut Library on an iPad and an iPhone, showing a grid of finished clips" width="100%">
</p>

<sub>Demo clips were trimmed and reframed from <a href="https://studio.blender.org/projects/spring/pages/about/">Spring</a> (© Blender Foundation | cloud.blender.org/spring, <a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a>) and <a href="https://commons.wikimedia.org/wiki/File:Caminandes_3_-_Llamigos_-_Blender_Animated_Short.webm">Caminandes 3: Llamigos</a> (© Blender Foundation, <a href="https://creativecommons.org/licenses/by/3.0/">CC BY 3.0</a>).</sub>

## Local-only access on Linux

Fresh desktop installs publish the web gateway and the engine debug port on `127.0.0.1`. Use Docker Engine **28.0.0 or newer** to rely on that bind address for local-only access. Check the Docker server version with `docker version --format '{{.Server.Version}}'`. On older releases, other devices on the same local network segment can reach loopback-published ports. Anyone who can reach either port can use the unauthenticated API to access projects and Library media. See [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/).

The Linux desktop installer checks the Docker server version before installing or updating S6_cut. It requires a verifiable stable release of Docker Engine 28.0.0 or newer.

If you must run an older release, use Docker Compose to [install manually](#manual-installation-docker-compose) or [update an existing installation](#update-an-existing-installation). Before starting S6_cut, configure a host firewall to block off-host access to both Docker-published TCP ports. The defaults are `8080` for the web gateway and `8001` for the engine. Match the firewall rules to the ports configured by `S6_PORT` and `S6_ENGINE_PORT`. Docker-published traffic can bypass ordinary UFW rules. See [Docker firewall guidance](https://docs.docker.com/engine/network/packet-filtering-firewalls/#docker-and-ufw).

## One-paste install

With Docker running, paste the command for your OS. Linux and macOS require Compose v2.3 or newer; Windows requires Compose 2.26 or newer because Compose v2.25 has a `config --format json` regression.

### Linux / macOS

```bash
curl -fsSL https://raw.githubusercontent.com/carmelo-schepis/S6_CUT/main/install.sh | bash
```

### Windows (PowerShell)

```powershell
irm https://raw.githubusercontent.com/carmelo-schepis/S6_CUT/main/Install-S6_CUT.ps1 | iex
```

Open the **Frontend** URL printed when the installer finishes (normally <http://127.0.0.1:8080>). On Linux and macOS, if the frontend uses its default binding and that binding is occupied, the installer can select and print a free loopback port. This requires `S6_PORT` to be unset in the process environment. The installer downloads, builds, and starts the complete app. The first build can take several minutes.

**To update, paste the same command again.** Your settings and media are preserved.

### TrueNAS SCALE

In **System → Shell** (TrueNAS SCALE 24.10 or newer; 25.04+ recommended):

```bash
curl -fsSL https://raw.githubusercontent.com/carmelo-schepis/S6_CUT/main/install-truenas.sh | sudo bash
```

S6_cut installs as a normal app under **Apps → Installed**, with its source and data on datasets in your Apps pool, and the installer prints its LAN URL (port 30180 by default). To update, run the same command again. If you'd rather not use the shell, paste [`truenas/s6-cut.yaml`](truenas/s6-cut.yaml) into **Apps → Discover Apps → ⋮ → Install via YAML**. It runs prebuilt images. See [TrueNAS SCALE and Portainer deployment](docs/TRUENAS_PORTAINER.md) for settings, the uninstaller, and manual steps.

<details>
<summary>Installation details, requirements, network access, and uninstall</summary>

The installer downloads S6_cut into `~/s6_cut`, creates `.env` on first run, builds the containers, and waits for the app to become ready. Existing installations are updated in place, and your configuration and data are preserved. No GitHub account or API key is required.

On Linux/macOS, if the default engine port `8001` or frontend port `8080` is occupied, the installer retries using a free loopback port and saves it in `.env`. Open the Frontend URL printed when installation finishes; it includes any newly assigned web port. Explicitly exported ports and custom `.env` ports are respected; resolve conflicts for those by changing `S6_ENGINE_PORT` or `S6_PORT` yourself.

The installer stops without changing anything if another folder's S6_cut already uses the same Docker project name (`s6-cut`), and prints the command to update that copy instead. To run a second copy on one machine, give it its own name and folder:

```bash
curl -fsSL https://raw.githubusercontent.com/carmelo-schepis/S6_CUT/main/install.sh | COMPOSE_PROJECT_NAME=s6-cut-2 S6_INSTALL_DIR=~/s6_cut_2 bash
```

The name is saved in that copy's `.env`. On Windows, set `$env:COMPOSE_PROJECT_NAME`, and choose free ports for the second copy with `S6_PORT` and `S6_ENGINE_PORT` in its `.env`.

Git is optional: the installer uses your existing Git installation when available, or runs Git inside Docker automatically. Node.js, Python, FFmpeg, and the other application dependencies are installed inside the application containers.

Requirements: a running Docker Engine or Docker Desktop with Compose v2.3 or newer on Linux/macOS or Compose 2.26 or newer on Windows, curl for the Linux/macOS download command, and enough storage for the application images, source media, models, and renders. 8 GB RAM is recommended. The installer does not install Docker.

The default URLs are:

```text
Frontend: http://127.0.0.1:8080
Backend:  http://localhost:8001
```

Existing `.env` files are preserved. A saved numeric binding such as `S6_PORT=8080` publishes on all host interfaces. If that port is occupied, choose another binding in `.env` before retrying. To bind to loopback, use `S6_PORT=127.0.0.1:8080` with the port number you want and run `docker compose up -d` in the install directory. An exported `S6_PORT` takes precedence over the file.

For intentional remote access, set `S6_PORT=<host-address>:8080` to publish on a specific address. The gateway forwards `/api/`, including the API docs, and S6_cut has no built-in authentication. Anyone who can reach the gateway can access your projects and Library, including deletion. Restrict remote access to trusted users with a VPN access policy or an authenticated HTTPS reverse proxy.

To uninstall while keeping your data:

**Linux / macOS:**

```bash
bash ~/s6_cut/uninstall.sh
```

**Windows:**

```powershell
& $HOME\s6_cut\uninstall.ps1
```

</details>

## Local processing

Auto uses the local Smart pipeline for transcription and captions, whether or not a provider is connected. The first caption-enabled job downloads the configured Faster-Whisper model into the mounted data path. Choose Fast to skip transcription and captions. Engine only keeps all AI text features local even when an API profile is connected.

### High-volume batches

Clip projects default to **Standard** (up to 30 outputs, using the existing planners). **High-volume** is an explicit Speech-mode option for 1–500 requested outputs and supports both vertical Shorts and landscape sources with Fast, Auto, or Smart processing. Its deterministic planners can overlap cuts but use distinct starts, real source/transcript timing, and duration-valid windows. AI hook text is optional and off by default. In Projects step 3, tick **Hook text** to add transcript-grounded text at the top of each eligible Short; it works whether or not subtitles are burned. The choice is not persisted and starts unchecked every time Projects is mounted. Auto uses OpenRouter when available and falls back to local transcript text; Engine only never calls the API. Hook text appears read-only in the Workspace and is unavailable in Fast, Long form, High-volume, and Music jobs (Music keeps its manual Top text). Smart high-volume planning stays local rather than sending large candidate sets to a provider. Music retains its existing non-overlapping planner and Standard limit.

The requested count is preserved. The effective target is confirmed against FFprobe and, for Smart, the available timed transcript. Under 30 minutes the engine attempts the full request; if valid windows are short, the effective target falls back to at most 300 and never exceeds the number of valid windows. At or above 30 minutes it supports up to 500 where valid. The Workspace shows requested, effective, planned, and successful counts plus the reason for any reduction; YouTube sources show that FFprobe confirmation is pending until download completes. Export selection supports up to 500 clips and manifests/credits describe only files actually included in the archive.

## Manual installation (Docker Compose)

Before starting S6_cut on Linux, check the [requirements for local-only access](#local-only-access-on-linux).

```bash
git clone https://github.com/carmelo-schepis/S6_CUT.git
cd S6_CUT
cp .env.example .env
docker compose up -d --build
docker compose ps
```

Open <http://localhost:8080>. To stop without deleting state:

```bash
docker compose down
```

The web gateway uses the address set by `S6_PORT`. The FastAPI engine uses the Compose network and publishes a debug port at <http://localhost:8001> with API docs at `/api/docs`. Keep the debug port restricted to the host. For remote access, put the web gateway behind an authenticated HTTPS reverse proxy or VPN. The gateway ignores client addresses reported by a proxy, so everyone behind the same proxy shares the limit of 10 project creations per minute.

### Update an existing installation

On Linux with an older Docker Engine, put the [host firewall rules](#local-only-access-on-linux) in place before rebuilding. With Git installed on the host, run this from your existing checkout. Replace `~/s6_cut` if you installed in a different directory.

```bash
cd ~/s6_cut && git pull --ff-only && docker compose up -d --build
```

Compose reuses the checkout's `.env` and data directory. If you set ports or the data path through exported variables, use the same values for the update.

## Local development

Requirements: Node.js 24+, Python 3.12, and FFmpeg/FFprobe. Install the exact dependencies, then start the Vite UI and FastAPI engine together.

**Linux / macOS:**

```bash
npm ci
python3.12 -m venv .venv
.venv/bin/python -m pip install -r engine/requirements-dev.txt
npm run dev
```

**Windows (PowerShell):**

```powershell
npm ci
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r engine\requirements-dev.txt
$env:S6_PYTHON = ".venv\Scripts\python.exe"
npm run dev
```

Open <http://127.0.0.1:5173>. Vite proxies same-origin `/api` requests to port 8001. On Windows, `START_S6_CUT.cmd` builds and starts the production Compose application.

### Installable PWA behavior

The production web UI is an installable Progressive Web App. When served through the same-origin gateway, the browser can install it as **S6_cut** using the browser's install control. Installation and service-worker caching require a secure context: HTTPS is required for network hostnames, while `localhost` and `127.0.0.1` are permitted loopback exceptions. The default `http://localhost:8080` setup therefore supports PWA behavior locally; a LAN hostname or IP needs an HTTPS reverse proxy or VPN deployment. The app shell is precached by `/sw.js`, and an already loaded shell can open cached routes while the browser is offline. Offline mode does not make the local engine or media operations available: `/api/` requests, uploads, downloads, exports, and video files are deliberately not cached, so reconnect to the local engine before creating or processing projects.

When a new application bundle is available, S6_cut shows **A new S6_cut version is ready**. Choose **Update app** to activate it; updates do not interrupt an active render automatically.

### Caption styles

<p align="center">
  <img src="docs/images/readme-caption-styles.webp" alt="The four caption styles side by side: Funny, Serious, Educational, and Hype" width="100%">
</p>

Clip captions use the selected Funny, Serious, Educational, or Hype style. The engine renders these presets with the bundled Anton, Archivo Black, and Barlow display faces inside the engine image; it does not depend on a host machine having those fonts installed. Funny uses Archivo Black, Serious and Educational use Barlow, and Hype uses Anton. If a bundled face cannot be resolved at engine startup, the engine logs the requested and substituted font family instead of silently treating the fallback as the selected style. The font files and their SIL Open Font License notices are listed in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) and `third_party_provenance.json`.

Newly created Speech short-form jobs resolved to Smart use the reference-style Montserrat ExtraBold Italic captions and may add sparse Microsoft Fluent Emoji 3D artwork from the bundled, pinned library. This is Microsoft Fluent’s colorful, shaded 3D artwork (not Apple artwork). The library is a curated subset, not complete Unicode coverage; supported complete emoji sequences resolve offline, while unsupported sequences remain Unicode text. Fast, Music, Long form, and historical jobs retain their prior presentations. For YouTube sources, the resolved video title and channel are kept with project attribution; eligible Shorts show a source credit. Downloaded ASS/SRT/VTT remain text-based and preserve the original Unicode. They do not embed emoji artwork; how emoji look in standalone caption files depends on the player. The exported MP4 and application preview use the same rendered captions, bundled emoji artwork, and eligible YouTube creator credit.

**Music lyric typography and motion.** Music mode offers nine lyric styles: the six existing styles plus *Condensed black*, *Condensed white* (Oswald Regular, a deterministic static instance of the Google Fonts variable face) and *Handwritten stack* (Gaegu Bold, a bounded vertical stack). They are visual-fit candidates for the supplied references, not recovered fonts. **Lyric animation** is independent of the style: *Original* keeps today's per-word swap (the default; its renders are unchanged), *Slow fade* fades each lyric block in (450 ms) and out (650 ms), *Line crossfade* overlaps the outgoing and incoming block for up to 600 ms starting at the incoming block's first word, and *Word build* reveals each word at its sung onset (about 180 ms ramp) in a fixed position, then fades the finished block (about 500 ms). These are proposed defaults, tuned against decoded frames. Lyrics are grouped once into stable blocks (punctuation, pauses, measured width and height, bounded duration); text is never shown before its first word and an instrumental gap over 1.2 s is left empty. Only display opacity changes: transcript times, SRT/VTT sidecars, audio, and clip planning are untouched, and SRT/VTT cannot express the fonts or animation. Under **Hook text**, *Hook text format* chooses *Plain* (default) or a *White banner*: a full-width white strip with black, centred, measured-wrap text (up to three lines, shrinking to a readable minimum, never truncated) placed immediately above the fitted footage. If the Subscribe animation would cover it and there is no room to sit below the animation, the banner yields when the animation starts, as the Speech hook does. A blank or unchecked hook draws neither text nor a strip, and when the footage fills the whole frame (for example a landscape canvas) there is no black headroom, so the hook falls back to the plain text. The choices are saved with the job, reused when captions are edited, shown read-only in Workspace, and added to export metadata (`music_presentation`, `music_top_text`). Existing clips are not re-rendered. The web theme cards and animation sample are CSS previews of the setting; the saved clip is always a real FFmpeg render. `scripts/build-music-fonts.py` rebuilds the pinned fonts.

### Stopped YouTube imports

**Stop & keep** preserves a YouTube import as a recoverable Workspace even when it stops during download before producing a Library asset. The project remains visible in the Projects list and the Workspace offers **Retry import**. If a selected project temporarily leaves the recent Projects listing—for example, after its last Library asset is removed—the UI does not silently switch the Workspace to another project; it shows its own empty state and can resolve the project again when it returns.

## Configuration

Copy `.env.example` to `.env`. Important values:

| Variable | Default | Purpose |
| --- | --- | --- |
| `S6_PORT` | `127.0.0.1:8080` | Published web address and port. A numeric override publishes on all host interfaces. |
| `S6_ENGINE_PORT` | `8001` | Engine API port for debugging. Publishes to `127.0.0.1`. See [local-only access on Linux](#local-only-access-on-linux). |
| `COMPOSE_PROJECT_NAME` | `s6-cut` | Docker project name. A second copy on the same machine needs its own. |
| `S6_DATA_PATH` | `./data` | Persistent database, jobs, uploads, Library, cache, models, exports, and instance secrets |
| `S6_WHISPER_MODEL` | `base` | CPU-friendly local Faster-Whisper model used for speech transcription and captions in Auto and Smart clips |
| `S6_WHISPER_DEVICE` | `cpu` | Whisper device: `cpu`, `auto`, or `cuda` |
| `S6_WHISPER_COMPUTE_TYPE` | `int8` | Whisper compute type: `int8`, `int8_float16`, `float16`, `float32`, or `auto` |
| `S6_WHISPER_BEAM_SIZE` | `1` | Whisper beam size (1–8); lower beams decode faster on CPU |
| `S6_WHISPER_WORD_TIMESTAMPS` | `true` | Enable word-level timestamps required for caption rendering |
| `S6_MUSIC_WHISPER_BEAM_SIZE` | `5` | Music transcription beam size (1–8); larger beams can improve decoding at higher CPU cost |
| `S6_JOB_WORKERS` | `1` | CPU/RAM-heavy concurrent jobs; start with one |
| `S6_MAX_QUEUED_JOBS` | `4` | Bounded pending queue |
| `S6_MAX_UPLOAD_BYTES` | `20000000000` | Streamed source-size ceiling |
| `S6_MAX_SOURCE_SECONDS` | `14400` | Four-hour duration ceiling |
| `S6_MAX_LONG_SOURCE_SECONDS` | `28800` | Eight-hour duration ceiling for long-form sources |
| `S6_JOB_RETENTION_DAYS` | `30` | Operator retention target |
| `S6_MAX_RETAINED_JOBS` | `100` | Maximum number of retained jobs (minimum 5) |
| `S6_MEDIA_URL_TTL_SECONDS` | `900` | Signed media/download-link lifetime |
| `S6_YTDLP_CONNECT_TIMEOUT` | `45` | yt-dlp per-socket connection/read timeout in seconds |
| `S6_YTDLP_SETUP_TIMEOUT` | `300` | YouTube extractor setup timeout in seconds |
| `S6_YTDLP_INACTIVITY_TIMEOUT` | `300` | No-byte inactivity period before a download fails; actively progressing large files are not cut off |

The OpenRouter profile can be configured in Settings. Persistent secrets are encrypted with a locally generated instance key and are never returned by read APIs. Headless deployments may set `OPENROUTER_API_KEY` in `.env` or Docker secrets orchestration. Protect `.env` like any other credential file.

An Ollama server can be used instead of OpenRouter for a single project. Add its endpoint and model in the same Settings profile. Projects then shows an **Ollama** execution choice; OpenRouter is not called for those jobs. From Docker, use `http://host.docker.internal:11434`. On Linux, start Ollama with `OLLAMA_HOST=0.0.0.0` so the container can reach it.

### Whisper performance tuning

Smart-mode transcription runs locally with Faster-Whisper. The CPU-friendly defaults (`cpu` + `int8` + beam 1) keep memory low and decode fast; raise the model size or beam only when you need more accuracy and have CPU/RAM headroom:

- `S6_WHISPER_MODEL=base` or `small` is the sweet spot on 8 GB hosts; `medium`/`large-v3` need noticeably more RAM and time.
- Speech audio over 20 minutes is transcribed in 15-minute overlapping windows so memory stays flat on long videos; music is always one pass.
- On an NVIDIA GPU, set `S6_WHISPER_DEVICE=cuda` with `S6_WHISPER_COMPUTE_TYPE=float16` for the fastest decode.
- `S6_WHISPER_WORD_TIMESTAMPS=false` skips per-word alignment (faster) but disables word-timed captions; keep it `true` for captioned clips.

New content and clips default to **English** transcription in Speech and Music,
including short-form, long-form, and high-volume jobs. Generated captions, hooks,
and metadata use that transcript. This does not translate or dub source audio.
Music mode uses a separate local model (`S6_MUSIC_WHISPER_MODEL=small`, beam 5).
**Lyrics language** starts on **English**; choose another language or explicitly
select **Detect automatically** for other songs. API clients can send
`music_lyrics_language=auto` to request automatic detection. Automatic
detection considers up to three initial audio windows instead of relying only
on the intro. New Music transcripts use a separate cache identity for these
settings. Existing completed videos need a new job or reviewed caption rerender
to change their lyrics. Recognition can still make word/timing mistakes; see the
[slow-song diagnosis and local-first accuracy plan](docs/reviews/slow-song-lyric-accuracy.md)
for the verified Cigarettes After Sex reproduction and proposed local reference
lyrics/alignment workflow.

Whisper job stages report real, incrementally observed progress: each fraction is derived from an actual decoded segment boundary (`segment.end / duration`), never simulated, and stage labels show the text of the segment just decoded. YouTube imports likewise persist actual downloader byte counts, known totals, speed, ETA, and the last byte-progress timestamp in the job record. A retained partial can be retried with yt-dlp continuation; the import only cleans partial artifacts inside that job directory when it needs a fallback attempt. The engine checks the model cache on disk, so a pre-downloaded model (under `S6_DATA_PATH/models`) skips straight to transcription.

## Provider and fallback matrix

| Capability | Preferred | Missing or failing optional provider |
| --- | --- | --- |
| Fast clip cutting | Deterministic FFprobe windows and FFmpeg crop | No transcription, captions, model download, or API required |
| Smart transcription/timing | Local Faster-Whisper | Local Whisper supplies timing; an LLM never performs transcription |
| Smart clip selection | Optional OpenRouter ordering over validated local candidates | Deterministic local candidate planning |
| Visuals | Clip projects use the imported source. Optional B-roll is off by default and requires both a job opt-in and an eligible manually imported asset | Generated clips and project sources are never selected as automatic overlays |
| YouTube | Constrained local yt-dlp | Local upload remains available and the URL failure is scoped |

Automatic Library B-roll is off for new jobs. To use it, enable **Use eligible Library B-roll** when creating a project and mark individual manually imported image/video assets **Eligible for automatic B-roll** in the Library. Generated clips, project sources, and the current source are never candidates. Each job snapshots its choices before rendering so later clips and retries cannot select newly published outputs. Completed historical videos remain unchanged; use **Create source-only version** on a clip to render a new version from its saved original source while preserving the old output.

The application remains operational when OpenRouter is the only configured API. Clip mode also works with no API key. Script mode and AI Video have been retired; existing project records and completed outputs remain available for reading, download, export, and deletion. Optional provider failure becomes a visible warning and local fallback, not a corrupt project.

## Data, backup, restore, and removal

All server-side state is under `S6_DATA_PATH`:

```text
s6-cut.sqlite3      projects, jobs, business folders, blob references, Library metadata, caches
jobs/               project references, atomic journals, captions, clips
blobs/sha256/       shared content-addressed media used by projects and the Library
library/            legacy personal media retained in place during staged migration
models/             Faster-Whisper model cache
cache/              reusable analysis/media cache
exports/            ZIP bundles
secrets/            instance encryption and media-signing keys
temp/               bounded temporary work
```

Back up or snapshot the complete data directory while the stack is stopped, or use a filesystem-consistent snapshot. Restore by placing the directory at the configured path before starting the same or newer application version. Preserve `secrets/`; otherwise saved provider profiles and existing signed-link identity cannot be recovered.

- Uninstall but keep data: run `uninstall.sh` (or `docker compose down --rmi local` for the manual flow), leaving `S6_DATA_PATH` untouched. `uninstall.sh --purge --yes` additionally deletes the installation directory and everything in it — including your data; use it only when you are sure.
- Remove data: stop the stack, confirm the exact configured absolute data path, and remove that dataset/directory separately. Compose never declares a named volume that silently deletes the host dataset.
- Deleting one project never deletes a Library source as a side effect. Removing a Library record likewise leaves project and clip references usable.
- To empty the Library from the UI, open **Settings → Library data**, choose **Delete all Library content**, and type `DELETE ALL CONTENT`. This permanently removes Library media—including archived and protected items—and cascades linked projects and generated media, while preserving provider profiles, secrets, settings, the database, and business-folder records. The action is unavailable while a job is queued or processing.
- Business folders are organizational containers, not accounts or access-control boundaries; folder names never become filesystem paths.
- Back up and restore the entire `S6_DATA_PATH` together. The SQLite reference graph and `blobs/` content-addressed files are one backup unit. Existing `library/` files are migrated by reference without destructive startup moves.
- New managed media uses an atomic same-filesystem hard link into the shared blob store when supported, with an atomic copy fallback for filesystems that cannot hard-link. The schema is already separated into blobs and references so legacy media can be consolidated gradually without startup relocation.

## TrueNAS SCALE and Portainer

See [docs/TRUENAS_PORTAINER.md](docs/TRUENAS_PORTAINER.md) for dataset layout, Stack/Custom App configuration, update, backup, restore, and uninstall procedures.

## Local delivery quality

Final renders use one shared local delivery profile: H.264 (`libx264`), `slow`
preset with 4 reference frames, CRF 18, `yuv420p`, `+faststart`, and AAC at
192 kbps/48 kHz. Stereo sources remain stereo. This increases render time and
file size compared with disposable fast encodes, but avoids unnecessary quality
loss and keeps outputs broadly browser-compatible. The preset's own 5 reference
frames would mark a Full HD clip as H.264 level 5.0, which some phones, TVs, and
upload services refuse.

Portrait, square, and 4:5 renders preserve the complete source frame when a
centre crop would discard substantial detail. The full-frame foreground is fitted
with Lanczos scaling over an undarkened, blurred, aspect-cover background.
Bare parts of that background are encoded at the footage's own quality instead of
above it, which shortens the render; the footage, captions, credit, and overlays
keep the full profile.
Sources close to the target aspect use a simpler high-quality fit/crop. A 1080×1920
file made from a 360p source is still only 360p detail enlarged to a delivery
canvas; ordinary scaling cannot recreate missing detail. 1080p or better sources
are recommended. All processing remains free and local; no AI upscaler or cloud
restoration service is used.

## Quality checks

The native frontend checks and Compose configuration validation are:

```bash
npm run lint
npm run typecheck
npm test
npm run build
docker compose config
```

`npm run check` additionally runs the engine suite with the host's FFmpeg/FFprobe.
Do not use it to validate caption or typography goldens on a host renderer; those
goldens are pinned to the packaged engine image. For the complete engine suite
and combined supported quality gate, use the isolated provisioned check below.
It runs the frontend checks on the host and the engine suite inside a freshly built
engine image, with isolated temporary data. Neither `npm run check` nor the individual npm
commands run `docker compose config`; `npm run check:supported` does. The scan
that keeps retired providers out of customer-facing source runs with
`npm run check` (or on its own with `npm run check:providers`):

```bash
npm run check:supported
```

To run only the engine tests directly, use `.venv/bin/python -m pytest engine/tests -q`
on Linux/macOS or `.venv\Scripts\python -m pytest engine\tests -q` in Windows
PowerShell. Host-renderer caption/typography golden mismatches are not valid
results; use `npm run check:supported` for those tests.

The isolated real-browser OpenRouter fallback check builds a temporary Compose
stack, configures an in-memory provider failure seam, runs local Whisper and
FFmpeg, and removes its test dataset afterward:

```bash
npm run test:e2e:openrouter-fallback
```

Playwright retains a trace on failure; set `S6_ACCEPTANCE_TRACE=on` when a
successful run also needs a trace artifact. The seam requires both
`S6_TEST_MODE=1` and the harness-provided failure name,
is disabled by default, and is never used by normal provider requests.

Some acceptance specs need a disposable installation and must never run against
a live data directory:

- `tests/acceptance/bulk-export.spec.ts` requires its disposable data root to be writable by both the test runner and engine container. Run it against a dedicated isolated data root; do not change permissions on a live data directory to make the test pass. It is skipped unless `S6_ACCEPTANCE_ISOLATED=1`, `S6_ACCEPTANCE_URL` and `S6_ACCEPTANCE_COMPOSE_PROJECT` name that disposable stack, and it fails if they point at the default `s6-cut` project or ports 8080/8001.
- `tests/acceptance/library-project-sync-live.spec.ts` assumes a fresh, empty installation. Run it against a new disposable data root, never an existing user installation.

The live AI hook YouTube acceptance is opt-in (`S6_RUN_LIVE_AI_HOOK_TEXT=1`)
and runs against a separately provisioned isolated stack with a connected
OpenRouter profile. Set `S6_AI_HOOK_TEXT_ENGINE_CONTAINER` to that stack's
engine container ID; successful jobs use it for read-only FFmpeg control renders
and pixel checks inside the engine container. The live tests are Desktop
Chromium-only, skip by default, and never print provider credentials.

See [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md) for verified behavior, limitations, and exact evidence. See [ARCHITECTURE.md](ARCHITECTURE.md) for trust boundaries and durable processing. Third-party notices and the machine-readable provenance ledger are included.

## Responsible use

Only process content you own or are authorised to use. S6_cut does not bypass DRM, paywalls, authentication, or access controls. A code licence does not grant rights to downloaded media, models, fonts, voices, or brand assets. Exported ZIPs include provenance/credits and visible warning summaries when relevant.
