<#
.SYNOPSIS
  Start a pinned LibreTranslate, mint fresh API keys, run the black-box suite, stop the server.

.EXAMPLE
  .\qe\run.ps1                       # normal run
  .\qe\run.ps1 -ServerApiKeys false  # mutation check: keys disabled -> suite must go red
  .\qe\run.ps1 -ServerCharLimit -1   # mutation check: char limit removed -> suite must go red
#>
param(
    [string]$ServerApiKeys = "true",   # LT_API_KEYS
    [int]$ServerCharLimit = 100,       # LT_CHAR_LIMIT (server); tests read QE_CHAR_LIMIT
    [int]$KeyReqLimit = 3,             # per-minute quota of the dedicated rate-limit key
    [int]$Port = 5000,
    [int]$ReadyTimeoutS = 900
)
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
Set-Location $root

# PS 5.1 turns any native stderr line into a terminating error under "Stop"; judge by exit code instead.
function Invoke-Native([scriptblock]$cmd) {
    $ErrorActionPreference = "Continue"
    & $cmd 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Command failed ($LASTEXITCODE): $cmd" }
}

# ---- 1. Pinned, isolated environments (server and tests do NOT share a venv)
if (-not (Test-Path "$root\.venv\Scripts\libretranslate.exe")) {
    Invoke-Native { py -3.10 -m venv "$root\.venv" }
    Invoke-Native { & "$root\.venv\Scripts\python" -m pip install -q -r requirements-server.txt }
}
if (-not (Test-Path "$root\.venv-tests\Scripts\pytest.exe")) {
    Invoke-Native { py -3.10 -m venv "$root\.venv-tests" }
    Invoke-Native { & "$root\.venv-tests\Scripts\python" -m pip install -q -r requirements-tests.txt }
}

# ---- 2. Refuse to test whatever else is already listening on the port
$probe = New-Object Net.Sockets.TcpClient
try { $probe.Connect("127.0.0.1", $Port); throw "Port $Port already in use - stop the other process first." }
catch [Net.Sockets.SocketException] { } finally { $probe.Dispose() }

# ---- 3. Fresh key DB per run -> rate-limit windows never leak between runs
$runtime = "$root\.runtime"
Remove-Item -Recurse -Force $runtime -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force "$runtime" | Out-Null
$db = "$runtime\api_keys.db"
New-Item -ItemType File $db | Out-Null          # ltmanage refuses to run on a missing DB file
$apiKey = [guid]::NewGuid().ToString()
$rlKey  = [guid]::NewGuid().ToString()
Invoke-Native { & "$root\.venv\Scripts\ltmanage.exe" keys --api-keys-db-path $db add 1000 --key $apiKey }
Invoke-Native { & "$root\.venv\Scripts\ltmanage.exe" keys --api-keys-db-path $db add $KeyReqLimit --key $rlKey }

# ---- 4. Server config (env vars are LibreTranslate's documented LT_* equivalents of CLI flags)
$serverEnv = @{
    LT_HOST = "127.0.0.1"; LT_PORT = "$Port"
    LT_LOAD_ONLY = "en,es"                  # only the pair under test -> faster first boot
    LT_API_KEYS = $ServerApiKeys
    LT_API_KEYS_DB_PATH = $db
    LT_REQ_LIMIT = "0"                      # docs: req-limit 0 + api-keys = key always required
    LT_CHAR_LIMIT = "$ServerCharLimit"
    LT_DISABLE_WEB_UI = "true"; LT_DISABLE_FILES_TRANSLATION = "true"
    ARGOS_CHUNK_TYPE = "MINISBD"            # same as scripts/entrypoint.sh in the Docker image
    PYTHONIOENCODING = "utf-8"             # Windows cp1252 console crashes on the '→' in model download logs
    # Persist models between runs in a project-local cache (not the user's global one)
    XDG_DATA_HOME  = "$root\.cache\data"
    XDG_CACHE_HOME = "$root\.cache\cache"
    XDG_CONFIG_HOME = "$root\.cache\config"
}
$testEnv = @{
    QE_BASE_URL = "http://127.0.0.1:$Port"
    QE_API_KEY = $apiKey; QE_RATE_LIMITED_KEY = $rlKey; QE_RATE_LIMIT = "$KeyReqLimit"
    QE_CHAR_LIMIT = "100"                   # the REQUIREMENT under test, deliberately not tied to -ServerCharLimit
    QE_READY_TIMEOUT_S = "$ReadyTimeoutS"
}
$all = $serverEnv + $testEnv
$saved = @{}; foreach ($k in $all.Keys) { $saved[$k] = [Environment]::GetEnvironmentVariable($k); Set-Item "env:$k" $all[$k] }

$server = $null
try {
    $log = "$runtime\server.log"
    $server = Start-Process -FilePath "$root\.venv\Scripts\libretranslate.exe" -PassThru -NoNewWindow `
        -RedirectStandardOutput $log -RedirectStandardError "$runtime\server.err.log"
    Write-Host "LibreTranslate PID $($server.Id); logs in $runtime. Waiting for port $Port (first boot downloads models)..."
    # Fail fast if the process dies during boot, instead of letting pytest wait out its full readiness timeout.
    $deadline = (Get-Date).AddSeconds($ReadyTimeoutS)
    while ($true) {
        if ($server.HasExited) {
            Get-Content "$runtime\server.err.log" -Tail 15
            throw "LibreTranslate exited during boot (code $($server.ExitCode)). See $runtime."
        }
        $c = New-Object Net.Sockets.TcpClient
        try { $c.Connect("127.0.0.1", $Port); break } catch { } finally { $c.Dispose() }
        if ((Get-Date) -gt $deadline) { throw "Port $Port not open after ${ReadyTimeoutS}s" }
        Start-Sleep -Seconds 3
    }
    # ---- 5. Tests (readiness gate lives in tests/conftest.py)
    $ErrorActionPreference = "Continue"
    & "$root\.venv-tests\Scripts\pytest.exe" -c "$root\pytest.ini" --rootdir "$root"
    $code = $LASTEXITCODE
} finally {
    if ($server -and -not $server.HasExited) { Stop-Process -Id $server.Id -Force }
    foreach ($k in $saved.Keys) { Set-Item "env:$k" $saved[$k] -ErrorAction SilentlyContinue; if ($null -eq $saved[$k]) { Remove-Item "env:$k" -ErrorAction SilentlyContinue } }
}
exit $code
