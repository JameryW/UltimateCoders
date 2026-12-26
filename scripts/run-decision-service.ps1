# Start the Valen-CUA-Preview decision service beside the UltimateAgents Gateway.
#
# The script picks a Python interpreter that already has torch, transformers,
# PyAV and Pillow installed (override with -Python or UC_DECISION_PYTHON).
# On this workstation that is the ComfyUI embedded Python with CUDA torch.
#
# Example:
#   pwsh scripts/run-decision-service.ps1 -Port 8088
#   UC_MEDIA_AGENT=decision UC_MEDIA_DECISION_URL=http://127.0.0.1:8088/v1/decide cargo run -p uc-grpc-server
[CmdletBinding()]
param(
    [int]$Port = 8088,
    [string]$ModelPath = $env:UC_DECISION_MODEL_PATH,
    [string]$ModelId = $(if ($env:UC_DECISION_MODEL_ID) { $env:UC_DECISION_MODEL_ID } else { 'Valen-Team/Valen-CUA-Preview' }),
    [string]$Revision = $(if ($env:UC_DECISION_MODEL_REVISION) { $env:UC_DECISION_MODEL_REVISION } else { '44124ee8bf33e12fd371d4e1bb77e0a3680d48ff' }),
    [ValidateSet('auto', '4bit', '8bit', 'none')]
    [string]$Quantization = $(if ($env:UC_DECISION_QUANTIZATION) { $env:UC_DECISION_QUANTIZATION } else { 'auto' }),
    [string]$Python = $env:UC_DECISION_PYTHON,
    [switch]$NoDownload
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path

if (-not $Python) {
    $candidates = @(
        'C:\ComfyUI_windows_portable\python_embeded\python.exe',
        (Join-Path $repoRoot '.venv\Scripts\python.exe')
    )
    foreach ($candidate in $candidates) {
        if (-not (Test-Path -LiteralPath $candidate)) { continue }
        $probe = & $candidate -c "import importlib.util as u; print(int(all(u.find_spec(m) for m in ['torch','transformers','av','PIL'])))" 2>$null
        if ($probe -eq '1') {
            $Python = $candidate
            break
        }
    }
}
if (-not $Python) {
    throw 'No Python with torch, transformers, PyAV and Pillow found. Set UC_DECISION_PYTHON or pass -Python.'
}

if (-not $ModelPath) {
    # Known local snapshot downloaded on this workstation.
    $known = 'D:\huggingface\Valen-CUA-Preview'
    if (Test-Path -LiteralPath (Join-Path $known 'config.json')) {
        $ModelPath = $known
    }
}

$pythonDir = (Join-Path $repoRoot 'python').Replace("'", "''")
$arguments = @(
    '--host', '127.0.0.1',
    '--port', "$Port",
    '--quantization', $Quantization
)
if ($ModelPath) {
    $arguments += @('--model-path', $ModelPath)
} else {
    $arguments += @('--model-id', $ModelId, '--revision', $Revision)
}
if ($NoDownload) {
    $arguments += '--no-download'
}

Write-Host "Starting Valen decision service on http://127.0.0.1:$Port using $Python"
$bootstrap = "import sys; sys.path.insert(0, r'$pythonDir'); from ultimate_agents.realtime.decision_server import main; raise SystemExit(main())"
& $Python -c $bootstrap @arguments
exit $LASTEXITCODE
