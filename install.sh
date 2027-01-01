#!/usr/bin/env bash
#
# S6_cut installer for Linux and macOS
# ====================================
# One-command install/update via Docker Compose.
#
#   curl -fsSL https://raw.githubusercontent.com/carmelo-schepis/S6_CUT/main/install.sh | bash
#
# Installs into ~/s6_cut by default. Safe to run repeatedly: an existing
# installation is updated and rebuilt in place, and your .env, projects,
# Library, media, outputs, models, and persistent Docker state are never
# deleted or overwritten.
#
# Environment overrides (set these before running the command):
#   S6_INSTALL_DIR    installation directory      (default: ~/s6_cut)
#   S6_REPO_URL       repository to clone/update  (default: https://github.com/carmelo-schepis/S6_CUT.git)
#   S6_BRANCH         branch to track             (default: main)
#   S6_START_TIMEOUT  seconds to wait for startup (default: 300)
#   S6_FORCE_RECREATE force recreate containers   (default: false)
#   COMPOSE_PROJECT_NAME  Docker project name     (default: s6-cut; a second copy needs its own)

set -Eeuo pipefail

INSTALL_DIR="${S6_INSTALL_DIR:-$HOME/s6_cut}"
REPO_URL="${S6_REPO_URL:-https://github.com/carmelo-schepis/S6_CUT.git}"
BRANCH="${S6_BRANCH:-main}"
START_TIMEOUT="${S6_START_TIMEOUT:-300}"
FORCE_RECREATE="${S6_FORCE_RECREATE:-false}"
COMPOSE_FILE="compose.yaml"
DEFAULT_WEB_BINDING="127.0.0.1:8080"
DEFAULT_PROJECT="s6-cut" # the name in compose.yaml
NEW_PROJECT=""
INSTALL_COMMAND="curl -fsSL https://raw.githubusercontent.com/carmelo-schepis/S6_CUT/main/install.sh"
CURRENT_STEP="starting"
[[ "$INSTALL_DIR" == /* ]] || INSTALL_DIR="$PWD/$INSTALL_DIR"
GIT_VIA_DOCKER=false
GIT_IMAGE="alpine/git:2.54.0@sha256:4fac439ee3b9204bec99c712b8a15942999632458f716ae8149fbb97cb760cd4"

# --- formatting ---------------------------------------------------------------

info() { printf '\n\033[1m%s\033[0m\n' "$*"; }
step() { printf '  \033[36m→\033[0m %s\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
fail() { printf '\033[31m✗ %s\033[0m\n' "$*" >&2; }

die() {
  fail "$*"
  exit 1
}

report_failure() {
  local code=$?
  fail "S6_cut installation failed (${CURRENT_STEP})."
  if [[ -f "$INSTALL_DIR/$COMPOSE_FILE" ]]; then
    echo
    info "Diagnostics — service status"
    (cd "$INSTALL_DIR" && docker compose ps) 2>/dev/null || true
    echo
    info "Diagnostics — recent container logs"
    (cd "$INSTALL_DIR" && docker compose logs --tail=60) 2>/dev/null || true
  fi
  exit "$code"
}
trap report_failure ERR

# --- checks -------------------------------------------------------------------

check_os() {
  CURRENT_STEP="checking the operating system"
  case "$(uname -s)" in
    Linux|Darwin) : ;;
    MINGW*|MSYS*|CYGWIN*)
      die "Windows shells are not supported by this installer. On Windows, use Install-S6_CUT.ps1 from the repository." ;;
    *)
      warn "Unrecognised operating system '$(uname -s)'. This installer targets Linux and macOS; continuing anyway." ;;
  esac
}

check_prerequisites() {
  CURRENT_STEP="checking prerequisites"
  # SSH and other non-login shells on macOS may omit Docker Desktop/Homebrew
  # from PATH even when Docker is installed and running.
  if ! command -v docker >/dev/null 2>&1 && [[ "$(uname -s)" == "Darwin" ]]; then
    local docker_dir
    for docker_dir in "$HOME/.docker/bin" \
      "/Applications/Docker.app/Contents/Resources/bin" \
      "$HOME/Applications/Docker.app/Contents/Resources/bin" \
      /opt/homebrew/bin /usr/local/bin; do
      if [[ -x "$docker_dir/docker" ]]; then
        export PATH="$docker_dir:$PATH"
        break
      fi
    done
  fi
  command -v docker >/dev/null 2>&1 \
    || die "Docker is not installed. S6_cut runs in Docker: install Docker Engine on Linux (https://docs.docker.com/engine/install/) or Docker Desktop on macOS (https://docs.docker.com/desktop/), then re-run the install command."
  ok "Docker found"
  docker info >/dev/null 2>&1 \
    || die "Docker is installed but its engine is not running or not reachable. Start Docker (for example Docker Desktop), wait until it is ready, then re-run the install command."
  ok "Docker engine is running"
  if [[ "$(uname -s)" == "Linux" ]]; then
    local engine_version engine_major engine_suffix
    if ! engine_version=$(docker version --format '{{.Server.Version}}' 2>/dev/null) ||
      [[ ! "$engine_version" =~ ^([0-9]{1,9})\.[0-9]+\.[0-9]+([-+~][a-zA-Z0-9][a-zA-Z0-9._+~-]*)?$ ]]; then
      die "Could not verify the Docker Engine server version. Linux installs require Docker Engine 28.0.0 or newer. Check 'docker version' and re-run the install command."
    fi
    engine_major="${BASH_REMATCH[1]}"
    engine_suffix="${BASH_REMATCH[2]}"
    # Accept stable build metadata and numeric distribution package revisions.
    if (( 10#$engine_major < 28 )) ||
      [[ -n "$engine_suffix" && "$engine_suffix" != +* && "$engine_suffix" != [-~][0-9]* ]]; then
      die "Docker Engine $engine_version is installed. Linux installs require a stable Docker Engine release of 28.0.0 or newer. Upgrade Docker Engine and re-run the install command."
    fi
  fi
  local compose_version_output compose_major compose_minor compose_patch
  if ! compose_version_output=$(docker compose version 2>&1); then
    die "Docker Compose 2.3 or newer is required but the 'docker compose' command is missing. Install Docker Compose 2.3 or newer (https://docs.docker.com/compose/install/), then re-run the install command."
  fi
  if [[ "$compose_version_output" =~ ([0-9]+)\.([0-9]+)(\.[0-9]+)? ]]; then
    compose_major="${BASH_REMATCH[1]}"
    compose_minor="${BASH_REMATCH[2]}"
    compose_patch="${BASH_REMATCH[3]}"
  else
    die "Could not determine the Docker Compose version from: $compose_version_output. Docker Compose 2.3 or newer is required."
  fi
  if (( compose_major < 2 || (compose_major == 2 && compose_minor < 3) )); then
    die "Docker Compose $compose_major.$compose_minor$compose_patch is installed, but version 2.3 or newer is required. Update Docker Compose (https://docs.docker.com/compose/install/), then re-run the install command."
  fi
  ok "Docker Compose $compose_major.$compose_minor$compose_patch found"
  command -v curl >/dev/null 2>&1 \
    || die "curl is not installed. Install it (for example 'sudo apt install curl' on Debian/Ubuntu or 'brew install curl' on macOS), then re-run the install command."
  ok "curl found"
  # Apple's git shim can open a developer-tools installation dialog. Docker
  # supplies Git when it is missing, including Macs without Command Line Tools.
  if ! command -v git >/dev/null 2>&1 || \
    { [[ "$(uname -s)" == "Darwin" ]] && ! xcode-select -p >/dev/null 2>&1; }; then
    GIT_VIA_DOCKER=true
    step "Using Git inside Docker (no separate Git installation needed)"
  else
    ok "Git found"
  fi
}

# The project name Compose itself uses in the current folder.
compose_project() {
  local config line
  config="$(docker compose config)" || return 1
  while IFS= read -r line; do
    if [[ "$line" == "name: "* ]]; then
      line="${line#name: }"
      printf '%s' "${line//\"/}"
      return
    fi
  done <<< "$config"
  # Early Compose 2.x releases do not print the name.
  read_env COMPOSE_PROJECT_NAME "$DEFAULT_PROJECT"
}

# Compose finds containers by project name, not by folder. Starting a second
# folder under the same name would replace the first installation's containers.
check_other_installation() {
  CURRENT_STEP="checking for another S6_cut installation"
  local project="${COMPOSE_PROJECT_NAME:-$DEFAULT_PROJECT}" saved="$DEFAULT_PROJECT" owners owner folder target
  [[ "$project" =~ ^[a-z0-9][a-z0-9_-]*$ ]] \
    || die "COMPOSE_PROJECT_NAME '$project' is not valid. Use lowercase letters, digits, dashes, and underscores, starting with a letter or digit."
  if [[ -f "$INSTALL_DIR/$COMPOSE_FILE" ]]; then
    project="$(cd "$INSTALL_DIR" && compose_project)" && saved="$(cd "$INSTALL_DIR" && unset COMPOSE_PROJECT_NAME && compose_project)" \
      || die "Could not read the Docker Compose configuration in $INSTALL_DIR. Fix the error above and re-run the install command."
  fi
  owners="$(docker ps -a --filter "label=com.docker.compose.service=engine" \
    --format '{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.project.working_dir"}}')"
  while IFS='|' read -r owner folder; do
    [[ -n "$folder" ]] || continue
    # -ef also matches the same folder reached through a symlink.
    if [[ "$folder" == "$INSTALL_DIR" || "$folder" -ef "$INSTALL_DIR" ]]; then
      [[ "$owner" == "$project" ]] && continue
      # Two projects started from one folder would share its database.
      die "The S6_cut in $INSTALL_DIR already uses the Docker project name '$owner', so nothing was changed. To install a second copy as '$project', also set S6_INSTALL_DIR to a new folder. To rename this copy, first run 'docker compose -p $owner down' (this keeps your data)."
    fi
    [[ "$owner" == "$project" ]] || continue
    printf -v target '%q' "$INSTALL_DIR"
    die "Another S6_cut already uses the Docker project name '$project', from $folder.
  Installing into $INSTALL_DIR would replace its containers, so nothing was changed.

  To update that copy:
    $INSTALL_COMMAND | S6_INSTALL_DIR=$(printf '%q' "$folder") bash
  To install a second copy beside it:
    $INSTALL_COMMAND | COMPOSE_PROJECT_NAME=$project-2 S6_INSTALL_DIR=$target bash
  If you moved or deleted that folder, remove its old containers (this keeps your data), then install again:
    docker compose -p $project down"
  done <<< "$owners"
  if [[ "$project" != "$saved" ]]; then
    NEW_PROJECT="$project"
  fi
}

# --- repository ----------------------------------------------------------------

repository_git() {
  if [[ "$GIT_VIA_DOCKER" == "true" ]]; then
    docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp \
      --mount "type=bind,source=$INSTALL_DIR,target=/s6_cut" \
      --workdir /s6_cut "$GIT_IMAGE" -c safe.directory=/s6_cut "$@"
  else
    git "$@"
  fi
}

prepare_repository() {
  CURRENT_STEP="downloading S6_cut"
  if [[ -d "$INSTALL_DIR/.git" ]]; then
    ok "S6_cut repository found at $INSTALL_DIR"
    if (cd "$INSTALL_DIR" && repository_git fetch --quiet origin); then
      if ! (cd "$INSTALL_DIR" && repository_git pull --quiet --ff-only origin "$BRANCH" 2>/dev/null); then
        warn "Could not fast-forward to the latest ${BRANCH} (local changes?). Keeping the current source."
      fi
    else
      warn "Could not reach the repository remote. Keeping the current source."
    fi
    ok "Repository updated"
  elif [[ -d "$INSTALL_DIR" && -f "$INSTALL_DIR/$COMPOSE_FILE" ]]; then
    warn "Found an existing S6_cut installation at $INSTALL_DIR (not a git checkout). Reusing it in place."
    ok "Repository ready"
  elif [[ -d "$INSTALL_DIR" && -n "$(ls -A "$INSTALL_DIR" 2>/dev/null)" ]]; then
    die "$INSTALL_DIR already exists and is not an S6_cut installation. Move it aside, or set S6_INSTALL_DIR to a different location."
  else
    step "Downloading S6_cut into $INSTALL_DIR..."
    mkdir -p "$INSTALL_DIR"
    (cd "$INSTALL_DIR" && repository_git clone --quiet --depth 1 --branch "$BRANCH" "$REPO_URL" .)
    ok "Repository downloaded"
  fi
  cd "$INSTALL_DIR"
}

# --- configuration --------------------------------------------------------------

prepare_environment() {
  CURRENT_STEP="preparing configuration"
  if [[ -f .env ]]; then
    ok "Configuration ready (.env preserved)"
  elif [[ -f .env.example ]]; then
    cp .env.example .env
    ok "Configuration ready (created .env from the template)"
  else
    warn ".env.example is missing; using the built-in defaults."
    ok "Configuration ready (defaults)"
  fi
  # Without this, a later 'docker compose' command here would act on another copy.
  # Compose uses the last value, so this also replaces an earlier name.
  if [[ -n "$NEW_PROJECT" ]]; then
    printf '\n# Docker project name chosen at install; keeps this copy separate from others.\nCOMPOSE_PROJECT_NAME=%s\n' "$NEW_PROJECT" >> .env
    ok "Docker project name $NEW_PROJECT saved in .env"
  fi
}

# --- containers -----------------------------------------------------------------

start_containers() {
  CURRENT_STEP="building and starting the containers"
  local published_web output status assigned_binding assigned_port service target name
  local unhealthy_container dependency_service
  local recover_engine=false recover_web=false engine_default=false web_default=false
  local build_flag=--build
  local -a up_args=(-d) compose_env=(env)
  [[ -z "${S6_ENGINE_PORT+x}" && "$(read_env S6_ENGINE_PORT 8001)" == "8001" ]] && engine_default=true
  [[ -z "${S6_PORT+x}" && "$(read_env S6_PORT "$DEFAULT_WEB_BINDING")" == "$DEFAULT_WEB_BINDING" ]] && web_default=true
  # A container whose start failed comes back without its network attachment,
  # so a stack left in the created state by an earlier attempt must be recreated.
  if [[ "$FORCE_RECREATE" == "true" ]] || [[ -n "$(docker compose ps -aq --status created 2>/dev/null)" ]]; then
    up_args+=(--force-recreate)
  fi
  output="$(mktemp)"
  step "Building S6_cut (the first build can take several minutes)..."
  step "Starting containers..."
  # At most two retries: each default binding can be replaced once. Docker
  # allocates port 0 atomically; internal container ports remain unchanged.
  while true; do
    if "${compose_env[@]}" docker compose up "${up_args[@]}" "$build_flag" 2>&1 | tee "$output"; then
      break
    else
      status=$?
    fi
    # Web starts after the engine. Check which service reached the bind attempt
    # when a custom port overlaps the other service's default.
    if [[ "$engine_default" == true && "$recover_engine" == false ]] &&
      grep -Eq '127\.0\.0\.1:8001.*(address already in use|port is already allocated)' "$output" &&
      [[ -z "$(docker compose ps -q --status running engine)" ]]; then
      warn "Engine port 8001 is already in use; asking Docker for a free loopback port."
      compose_env+=(S6_ENGINE_PORT=0)
      recover_engine=true
    elif [[ "$web_default" == true && "$recover_web" == false ]] &&
      grep -Eq ':8080([^0-9]|$).*(address already in use|port is already allocated)' "$output" &&
      [[ -n "$(docker compose ps -q --status running engine)" ]]; then
      warn "Frontend port 8080 is already in use; asking Docker for a free loopback port."
      compose_env+=(S6_PORT=127.0.0.1:0)
      recover_web=true
    else
      if [[ $(<"$output") =~ [Cc]ontainer[[:blank:]]+([[:alnum:]_.-]+)[[:blank:]]+is[[:blank:]]+unhealthy ]]; then
        unhealthy_container="${BASH_REMATCH[1]}"
        dependency_service="$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.service" }}' "$unhealthy_container" 2>/dev/null)" || dependency_service=""
        if [[ "$dependency_service" =~ ^[[:alnum:]_.-]+$ ]]; then
          warn "The $dependency_service service did not become healthy. Run 'docker logs --tail 60 $unhealthy_container'."
        else
          warn "Container $unhealthy_container did not become healthy. Run 'docker logs --tail 60 $unhealthy_container'."
        fi
      elif grep -Eq 'address already in use|port is already allocated' "$output"; then
        warn "If a published port is occupied, change S6_ENGINE_PORT or S6_PORT in $INSTALL_DIR/.env and re-run the installer."
      fi
      rm -f "$output"
      return "$status"
    fi
    # A failed port bind can leave containers in `created` without network
    # attachments. Recreate the stack before retrying with the replacement port.
    if [[ " ${up_args[*]} " != *" --force-recreate "* ]]; then
      up_args+=(--force-recreate)
    fi
    build_flag=--no-build
  done
  rm -f "$output"
  published_web="$("${compose_env[@]}" docker compose port web 8080)"
  published_web="$(check_published_binding "$published_web" web 8080)"
  case "$published_web" in
    0.0.0.0:*) published_web="127.0.0.1:${published_web##*:}" ;;
    \[::\]:*|:::*) published_web="[::1]:${published_web##*:}" ;;
  esac
  WEB_URL="http://$published_web"
  ENGINE_PORT="$("${compose_env[@]}" docker compose port engine 8001)"
  ENGINE_PORT="$(check_published_binding "$ENGINE_PORT" engine 8001)"
  ENGINE_PORT="${ENGINE_PORT##*:}"
  for service in engine web; do
    if [[ "$service" == engine && "$recover_engine" == true ]]; then
      assigned_binding="$ENGINE_PORT"
      target=8001
      name=S6_ENGINE_PORT
    elif [[ "$service" == web && "$recover_web" == true ]]; then
      assigned_binding="$published_web"
      target=8080
      name=S6_PORT
    else
      continue
    fi
    assigned_port="${assigned_binding##*:}"
    # Append only the selected overrides, preserving existing configuration.
    printf '\n# Installer-selected port: the default %s was occupied.\n%s=%s\n' "$target" "$name" "$assigned_binding" >> .env
    ok "$service host port $assigned_port saved in .env"
  done
  # Docker picks a new port 0 address at every start, so a restart or reboot would
  # move the app. Recreate the containers on the saved ports.
  if [[ "$recover_engine" == true || "$recover_web" == true ]]; then
    step "Restarting on the saved ports..."
    docker compose up -d --no-build
  fi
  ok "Containers started"
}

check_published_binding() {
  local binding="${1%%$'\n'*}" service="$2" target="$3" port
  port="${binding##*:}"
  if [[ "$binding" != ?*:* || ! "$port" =~ ^[0-9]{1,5}$ ]] ||
    (( 10#$port < 1 || 10#$port > 65535 )); then
    die "Could not determine Docker's published address. Check 'docker compose port $service $target'."
  fi
  printf '%s' "$binding"
}

read_env() {
  local name="$1" default="$2" value=""
  # Compose gives exported variables precedence over the .env file.
  value="${!name:-}"
  if [[ -z "$value" && -f .env ]]; then
    value="$(grep -E "^${name}=" .env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" || true)"
  fi
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"
  # Ignore unquoted inline comments (`S6_PORT=8080 # note`), not `#` inside values.
  [[ "$value" == *" #"* ]] && value="${value%% #*}"
  value="${value%"${value##*[![:space:]]}"}"
  printf '%s' "${value:-$default}"
}

wait_for_ready() {
  CURRENT_STEP="waiting for S6_cut to become ready"
  local deadline
  step "Waiting for S6_cut to become ready (timeout ${START_TIMEOUT}s)..."
  deadline=$(( $(date +%s) + START_TIMEOUT ))
  while (( $(date +%s) < deadline )); do
    if curl -fsS --noproxy '*' --max-time 5 -o /dev/null "$WEB_URL/api/health" 2>/dev/null; then
      ok "S6_cut is ready"
      return 0
    fi
    sleep 3
  done
  fail "S6_cut did not become ready within ${START_TIMEOUT} seconds."
  echo
  info "Diagnostics — service status"
  docker compose ps || true
  echo
  info "Diagnostics — recent container logs"
  docker compose logs --tail=60 || true
  die "S6_cut failed to start. Review the diagnostics above, fix the cause, and re-run the install command."
}

# --- summary --------------------------------------------------------------------

report_status() {
  CURRENT_STEP="checking the service status"
  echo
  info "Services"
  docker compose ps
}

print_summary() {
  echo
  ok "S6_cut is running"
  echo
  printf '  Frontend: %s\n' "$WEB_URL"
  printf '  Backend:  http://localhost:%s\n' "$ENGINE_PORT"
  echo
  info "Next steps"
  echo "  • Open the Frontend URL in your browser to start creating projects."
  echo "  • The Backend engine (and its API docs) listens on localhost only."
  echo "  • Install directory: $INSTALL_DIR  (your data lives under ${INSTALL_DIR}/data)"
  echo "  • Update S6_cut later: re-run the same install command."
  echo "  • Uninstall (keeps your data): run uninstall.sh — see the README."
}

# --- run ------------------------------------------------------------------------

main() {
  info "S6_cut Installer"
  check_os
  check_prerequisites
  check_other_installation
  prepare_repository
  prepare_environment
  start_containers
  wait_for_ready
  report_status
  print_summary
}

main "$@"
