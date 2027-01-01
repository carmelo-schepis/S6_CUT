<#
.SYNOPSIS
    S6_cut Installer for Windows (PowerShell)
.DESCRIPTION
    Bootstrap installer that clones/updates the S6_cut repository from GitHub,
    then installs/updates using Docker Compose. Preserves existing .env, projects,
    Library, media, outputs, models, and persistent Docker state.

      irm https://raw.githubusercontent.com/carmelo-schepis/S6_CUT/main/Install-S6_CUT.ps1 | iex
.NOTES
    Installs into $HOME\s6_cut by default. Safe to run repeatedly.
#>

param(
    [Parameter(Mandatory=$false)]
    [string]$InstallDir = "$env:USERPROFILE\s6_cut",

    [Parameter(Mandatory=$false)]
    [string]$RepoUrl = "https://github.com/carmelo-schepis/S6_CUT.git",

    [Parameter(Mandatory=$false)]
    [string]$Branch = "main",

    [Parameter(Mandatory=$false)]
    [int]$StartTimeout = 300,

    [Parameter(Mandatory=$false)]
    [switch]$ForceRecreate
)

$InstallDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir)
$GitImage = "alpine/git:2.54.0@sha256:4fac439ee3b9204bec99c712b8a15942999632458f716ae8149fbb97cb760cd4"

# --- formatting ---------------------------------------------------------------

function Write-Info { param([string]$Message) Write-Host "`n$Message" -ForegroundColor Cyan }
function Write-Step { param([string]$Message) Write-Host "  -> $Message" -ForegroundColor Gray }
function Write-Ok   { param([string]$Message) Write-Host "  [OK] $Message" -ForegroundColor Green }
function Write-Warn { param([string]$Message) Write-Host "  [!] $Message" -ForegroundColor Yellow }
function Write-Fail { param([string]$Message) Write-Host "  [FAIL] $Message" -ForegroundColor Red }

function Die {
    param([string]$Message)
    Write-Fail $Message
    exit 1
}

# --- checks -------------------------------------------------------------------

Write-Info "S6_cut Installer (Windows PowerShell)"

# Check OS
if (-not ([Environment]::OSVersion.Platform -eq "Win32NT")) {
    Die "This installer is for Windows only. Use install.sh on Linux/macOS."
}
Write-Ok "Windows detected"

# Check prerequisites
$CurrentStep = "checking prerequisites"

# Docker
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Die "Docker is not installed. Install Docker Desktop from https://www.docker.com/products/docker-desktop/, then re-run the install command."
}
Write-Ok "Docker found"

# Docker engine running
docker info > $null 2>&1
if ($LASTEXITCODE -ne 0) {
    Die "Docker is installed but its engine is not running or not reachable. Start Docker Desktop, wait until it is ready, then re-run the install command."
}
Write-Ok "Docker engine is running"

# Docker Compose 2.26+
$ComposeVersionOutput = @(docker compose version 2>&1) -join [Environment]::NewLine
if ($LASTEXITCODE -ne 0) {
    Die "Docker Compose 2.26 or newer is required but the 'docker compose' command is missing or unavailable. Install Docker Compose 2.26 or newer (https://docs.docker.com/compose/install/), then re-run the install command."
}
if ($ComposeVersionOutput -match 'v?(\d+)\.(\d+)') {
    $ComposeMajor = [int]$Matches[1]
    $ComposeMinor = [int]$Matches[2]
    if ($ComposeMajor -lt 2 -or ($ComposeMajor -eq 2 -and $ComposeMinor -lt 26)) {
        Die "Docker Compose 2.26 or newer is required; found $ComposeVersionOutput. Upgrade Docker Compose (https://docs.docker.com/compose/install/), then re-run the install command."
    }
}
else {
    Die "Could not determine the Docker Compose version from '$ComposeVersionOutput'. Install Docker Compose 2.26 or newer (https://docs.docker.com/compose/install/), then re-run the install command."
}
Write-Ok "Docker Compose found"

$UseDockerGit = -not (Get-Command git -ErrorAction SilentlyContinue)
if ($UseDockerGit) {
    Write-Step "Using Git inside Docker (no separate Git installation needed)"
}
else {
    Write-Ok "Git found"
}

# --- other installations ------------------------------------------------------

# Compose finds containers by project name, not by folder. Starting a second
# folder under the same name would replace the first installation's containers.
$CurrentStep = "checking for another S6_cut installation"

# The project name Compose itself uses in the installation folder.
function Get-ComposeProject {
    Push-Location -LiteralPath $InstallDir
    try { $Output = @(docker compose config --format json) }
    finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) {
        Die "Could not read the Docker Compose configuration in $InstallDir. Fix the error above and re-run the install command."
    }
    return (($Output -join [Environment]::NewLine) | ConvertFrom-Json).name
}

$ChosenProject = $env:COMPOSE_PROJECT_NAME
$SavedProject = "s6-cut" # the name in compose.yaml
if ($ChosenProject -and $ChosenProject -cnotmatch '^[a-z0-9][a-z0-9_-]*$') {
    Die "COMPOSE_PROJECT_NAME '$ChosenProject' is not valid. Use lowercase letters, digits, dashes, and underscores, starting with a letter or digit."
}
if (Test-Path -LiteralPath (Join-Path $InstallDir "compose.yaml")) {
    $env:COMPOSE_PROJECT_NAME = $null
    try { $SavedProject = Get-ComposeProject }
    finally { $env:COMPOSE_PROJECT_NAME = $ChosenProject }
}
$ProjectName = if ($ChosenProject) { $ChosenProject } else { $SavedProject }
# Go raw strings: Windows PowerShell 5.1 drops double quotes inside native arguments.
$Owners = @(docker ps -a --filter "label=com.docker.compose.service=engine" --format '{{.Label `com.docker.compose.project`}}|{{.Label `com.docker.compose.project.working_dir`}}')
if ($LASTEXITCODE -ne 0) {
    Die "Could not list the existing Docker containers. Check 'docker ps -a' and re-run the install command."
}
$OtherInstall = $null
foreach ($Line in $Owners) {
    $Owner, $Folder = "$Line".Split('|', 2)
    if (-not $Folder) { continue }
    if ($Folder.TrimEnd('\', '/') -ine $InstallDir.TrimEnd('\', '/')) {
        if ($Owner -ceq $ProjectName) { $OtherInstall = $Folder }
    }
    elseif ($Owner -cne $ProjectName) {
        # Two projects started from one folder would share its database.
        Die "The S6_cut in $InstallDir already uses the Docker project name '$Owner', so nothing was changed. To install a second copy as '$ProjectName', also choose a new folder with -InstallDir. To rename this copy, first run 'docker compose -p $Owner down' (this keeps your data)."
    }
}
if ($OtherInstall) {
    $InstallCommand = "& ([scriptblock]::Create((irm https://raw.githubusercontent.com/carmelo-schepis/S6_CUT/main/Install-S6_CUT.ps1))) -InstallDir"
    Die @"
Another S6_cut already uses the Docker project name '$ProjectName', from $OtherInstall.
  Installing into $InstallDir would replace its containers, so nothing was changed.

  To update that copy:
    $InstallCommand '$OtherInstall'
  To install a second copy beside it, on its own ports:
    `$env:COMPOSE_PROJECT_NAME='$ProjectName-2'; `$env:S6_PORT='127.0.0.1:8081'; `$env:S6_ENGINE_PORT='8002'
    $InstallCommand '$InstallDir'
  If you moved or deleted that folder, remove its old containers (this keeps your data), then install again:
    docker compose -p $ProjectName down
"@
}

# --- repository ----------------------------------------------------------------

function Invoke-RepositoryGit {
    if ($UseDockerGit) {
        & docker run --rm --mount "type=bind,source=$InstallDir,target=/s6_cut" --workdir /s6_cut $GitImage -c safe.directory=/s6_cut @args
    }
    else {
        & git @args
    }
}

$CurrentStep = "preparing repository"
$ComposeFile = "compose.yaml"

if (Test-Path (Join-Path $InstallDir ".git")) {
    Write-Ok "S6_cut repository found at $InstallDir"
    Write-Step "Updating repository..."
    Set-Location $InstallDir
    Invoke-RepositoryGit fetch --quiet origin
    if ($LASTEXITCODE -eq 0) {
        Invoke-RepositoryGit pull --quiet --ff-only origin $Branch 2>$null
        if ($LASTEXITCODE -ne 0) {
            Write-Warn "Could not fast-forward to the latest ${Branch} (local changes?). Keeping the current source."
        }
    }
    else {
        Write-Warn "Could not reach the repository remote. Keeping the current source."
    }
    Write-Ok "Repository updated"
}
elseif (Test-Path (Join-Path $InstallDir $ComposeFile)) {
    Write-Warn "Found an existing S6_cut installation at $InstallDir (not a git checkout). Reusing it in place."
    Write-Ok "Repository ready"
    Set-Location $InstallDir
}
elseif ((Test-Path $InstallDir) -and (Get-ChildItem $InstallDir -Force)) {
    Die "$InstallDir already exists and is not an S6_cut installation. Move it aside, or use a different location."
}
else {
    Write-Step "Downloading S6_cut into $InstallDir..."
    New-Item -ItemType Directory -Path $InstallDir -Force -ErrorAction Stop | Out-Null
    Set-Location $InstallDir -ErrorAction Stop
    Invoke-RepositoryGit clone --quiet --depth 1 --branch $Branch $RepoUrl .
    if ($LASTEXITCODE -ne 0) {
        Die "Could not download S6_cut. Check your network connection and re-run the install command."
    }
    Write-Ok "Repository downloaded"
}
Set-Location $InstallDir -ErrorAction Stop

# --- configuration ------------------------------------------------------------

$CurrentStep = "preparing configuration"
if (Test-Path ".env") {
    Write-Ok "Configuration ready (.env preserved)"
}
elseif (Test-Path ".env.example") {
    Copy-Item ".env.example" ".env"
    Write-Ok "Configuration ready (created .env from the template)"
}
else {
    Write-Warn ".env.example is missing; using the built-in defaults."
    Write-Ok "Configuration ready (defaults)"
}
# Without this, a later 'docker compose' command here would act on another copy.
# Ports are saved with the name: this installer does not pick free ports by itself.
# Compose uses the last value, so this also replaces earlier ones.
if ($ChosenProject) {
    $EnvLines = @(if (Test-Path ".env") { Get-Content ".env" })
    $NewSettings = @(foreach ($Name in "COMPOSE_PROJECT_NAME", "S6_PORT", "S6_ENGINE_PORT") {
        $Value = [Environment]::GetEnvironmentVariable($Name)
        $Saved = $EnvLines | Where-Object { $_ -cmatch "^$Name=" } | Select-Object -Last 1
        if ($Value -and "$Name=$Value" -cne $Saved) { "$Name=$Value" }
    })
    if ($NewSettings) {
        Add-Content -Path ".env" -Encoding Ascii -Value (@("", "# Chosen at install; keeps this copy separate from others.") + $NewSettings)
        Write-Ok "Saved in .env: $($NewSettings -join ', ')"
    }
}

function Get-NumericPort {
    param([string]$Value, [string]$Name)

    $Port = 0
    if ($Value -notmatch '^\d{1,5}$' -or
        -not [int]::TryParse($Value, [ref]$Port) -or $Port -lt 1 -or $Port -gt 65535) {
        Die "$Name must be a numeric port from 1 through 65535."
    }
    return $Port
}

function Resolve-WebBinding {
    param([string]$Binding)

    $Address = $null
    $PortText = $Binding
    if ($Binding -match '^(?<address>(?:\d{1,3}\.){3}\d{1,3}):(?<port>\d{1,5})$') {
        $Address = $Matches.address
        $PortText = $Matches.port
        $ParsedAddress = $null
        if (-not [System.Net.IPAddress]::TryParse($Address, [ref]$ParsedAddress) -or
            $ParsedAddress.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork) {
            Die "S6_PORT must be a numeric port or an IPv4 binding such as 127.0.0.1:8080."
        }
        $Address = $ParsedAddress.ToString()
    }
    elseif ($Binding -notmatch '^\d{1,5}$') {
        Die "S6_PORT must be a numeric port or an IPv4 binding such as 127.0.0.1:8080."
    }

    $Port = Get-NumericPort -Value $PortText -Name "S6_PORT"

    $UrlHost = if (-not $Address -or $Address -eq "0.0.0.0") { "localhost" } else { $Address }
    $HealthHost = if (-not $Address -or $Address -eq "0.0.0.0") { "127.0.0.1" } else { $Address }
    return [PSCustomObject]@{ Port = $Port; UrlHost = $UrlHost; HealthHost = $HealthHost }
}

function Get-ResolvedComposePort {
    param([object]$ComposeConfig, [string]$ServiceName, [int]$TargetPort, [string]$SettingName)

    $ServiceProperty = $ComposeConfig.services.PSObject.Properties[$ServiceName]
    if ($null -eq $ServiceProperty) {
        Die "Docker Compose configuration is missing the '$ServiceName' service."
    }
    $Mappings = @($ServiceProperty.Value.ports | Where-Object { [int]$_.target -eq $TargetPort })
    if ($Mappings.Count -ne 1) {
        Die "Docker Compose configuration must publish exactly one $SettingName mapping to container port $TargetPort."
    }
    $Mapping = $Mappings[0]
    $Published = [string]$Mapping.published
    if ([string]::IsNullOrEmpty($Published)) {
        Die "Docker Compose did not resolve $SettingName to a published host port."
    }
    return [PSCustomObject]@{ HostIp = [string]$Mapping.host_ip; Published = $Published }
}

# Ask Compose to resolve .env syntax, interpolation, defaults, and process-env
# overrides exactly as it will for `compose up`. Compose v2.26+ returns JSON
# with `--format json` when interpolation is enabled; ConvertFrom-Json is
# available in PowerShell 5.1.
$ComposeConfigOutput = @(docker compose config --format json)
if ($LASTEXITCODE -ne 0) {
    Die "Could not resolve Docker Compose configuration and port bindings. Ensure Docker Compose 2.26 or newer is installed and that compose.yaml and .env are valid."
}
try {
    $ComposeConfig = ($ComposeConfigOutput -join [Environment]::NewLine) | ConvertFrom-Json -ErrorAction Stop
}
catch {
    Die "Docker Compose returned invalid JSON while resolving port bindings."
}

$WebMapping = Get-ResolvedComposePort -ComposeConfig $ComposeConfig -ServiceName "web" -TargetPort 8080 -SettingName "S6_PORT"
$WebBinding = if ($WebMapping.HostIp) { "$($WebMapping.HostIp):$($WebMapping.Published)" } else { $WebMapping.Published }
$Web = Resolve-WebBinding -Binding $WebBinding
$EngineMapping = Get-ResolvedComposePort -ComposeConfig $ComposeConfig -ServiceName "engine" -TargetPort 8001 -SettingName "S6_ENGINE_PORT"
if ($EngineMapping.HostIp -ne "127.0.0.1") {
    Die "S6_ENGINE_PORT must remain published on 127.0.0.1 only."
}
$EnginePort = Get-NumericPort -Value $EngineMapping.Published -Name "S6_ENGINE_PORT"

# --- containers ---------------------------------------------------------------

$CurrentStep = "building and starting the containers"
Write-Step "Building S6_cut (the first build can take several minutes)..."
Write-Step "Starting containers..."

$ComposeArgs = @("compose", "up", "-d", "--build")
if ($ForceRecreate) { $ComposeArgs += "--force-recreate" }
docker @ComposeArgs

if ($LASTEXITCODE -ne 0) {
    Die "Docker Compose failed to start. Run 'docker compose logs' for details."
}
Write-Ok "Containers started"

# --- wait for ready -----------------------------------------------------------

$CurrentStep = "waiting for S6_cut to become ready"
$Url = "http://$($Web.HealthHost):$($Web.Port)/api/health"
Write-Step "Waiting for S6_cut to become ready (timeout ${StartTimeout}s)..."

$Deadline = [DateTime]::Now.AddSeconds($StartTimeout)
$Ready = $false

while ([DateTime]::Now -lt $Deadline) {
    try {
        $Response = Invoke-WebRequest -Uri $Url -Method Get -TimeoutSec 5 -ErrorAction Stop -UseBasicParsing
        if ($Response.StatusCode -eq 200) {
            $Ready = $true
            break
        }
    }
    catch {
        # Ignore errors, keep polling
    }
    Start-Sleep -Seconds 3
}

if (-not $Ready) {
    Write-Fail "S6_cut did not become ready within ${StartTimeout} seconds."
    Write-Host ""
    Write-Info "Diagnostics -- service status"
    docker compose ps
    Write-Host ""
    Write-Info "Diagnostics -- recent container logs"
    docker compose logs --tail=60
    Die "S6_cut failed to start. Review the diagnostics above, fix the cause, and re-run the install command."
}

Write-Ok "S6_cut is ready"

# --- summary ------------------------------------------------------------------

Write-Host ""
Write-Info "Services"
docker compose ps

Write-Host ""
Write-Ok "S6_cut is running"
Write-Host ""
Write-Host "  Frontend: http://$($Web.UrlHost):$($Web.Port)"
Write-Host "  Backend:  http://localhost:$EnginePort"
Write-Host ""
Write-Info "Next steps"
Write-Host "  * Open the Frontend URL in your browser to start creating projects."
Write-Host "  * The Backend engine (and its API docs) listens on localhost only."
Write-Host "  * Install directory: $InstallDir  (your data lives under ${InstallDir}\data)"
Write-Host "  * Update S6_cut later: re-run the same install command."
Write-Host "  * Uninstall (keeps your data): run uninstall.ps1 -- see the README."
