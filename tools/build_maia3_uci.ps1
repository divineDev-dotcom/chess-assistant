$ErrorActionPreference = "Stop"

$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$maiaSource = Join-Path $root "vendor\maia3"
$buildRoot = Join-Path $root "build\maia3"
$venv = Join-Path $buildRoot "venv"
$python = Join-Path $venv "Scripts\python.exe"
$dist = Join-Path $root "build\maia3-dist"

if (-not (Test-Path (Join-Path $maiaSource "maia3\uci.py"))) {
    throw "Vendored Maia-3 source is missing. See vendor/maia3/CHESS_ASSISTANT_UPSTREAM.txt."
}

if (-not (Test-Path $python)) {
    $basePython = Join-Path $root ".venv311\Scripts\python.exe"
    if (-not (Test-Path $basePython)) {
        $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
        if ($pythonCommand) { $basePython = $pythonCommand.Source }
    }
    if (-not (Test-Path $basePython)) {
        throw "Python 3.11 was not found. Install it or provide .venv311\Scripts\python.exe."
    }
    & $basePython -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw "Could not create the Maia-3 build environment." }
}

& $python -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "Could not upgrade pip in the Maia-3 build environment." }
& $python -m pip install --index-url https://download.pytorch.org/whl/cpu torch
if ($LASTEXITCODE -ne 0) { throw "Could not install the CPU-only PyTorch runtime required by Maia-3." }
& $python -m pip install pyinstaller huggingface-hub numpy python-chess
if ($LASTEXITCODE -ne 0) { throw "Could not install Maia-3 packaging dependencies." }
& $python -m pip install --no-deps $maiaSource
if ($LASTEXITCODE -ne 0) { throw "Could not install the vendored Maia-3 source." }

if (Test-Path $dist) {
    $resolvedDist = (Resolve-Path $dist).Path
    if (-not $resolvedDist.StartsWith($root, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to clear Maia build output outside the repository: $resolvedDist"
    }
    Remove-Item -LiteralPath $resolvedDist -Recurse -Force
}

& $python -m PyInstaller --noconfirm --clean --onedir --console `
    --name maia3-uci --distpath $dist --workpath (Join-Path $buildRoot "work") `
    --specpath $buildRoot --paths $maiaSource --collect-all maia3 `
    --collect-all huggingface_hub --exclude-module tensorboard `
    (Join-Path $root "tools\maia3_uci_entry.py")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed to freeze Maia-3 into its Windows UCI executable." }

if (-not (Test-Path (Join-Path $dist "maia3-uci\maia3-uci.exe"))) {
    throw "PyInstaller did not create the Maia-3 UCI executable."
}

$executable = Join-Path $dist "maia3-uci\maia3-uci.exe"
$handshakeOutput = "uci`nisready`nquit`n" | & $executable --model maia3-5m --local-files-only 2>&1
$handshakeText = $handshakeOutput -join "`n"
if ($LASTEXITCODE -ne 0 -or $handshakeText -notmatch "(?m)^uciok$" -or $handshakeText -notmatch "(?m)^readyok$") {
    throw "The bundled Maia-3 executable failed its offline UCI handshake: $($handshakeOutput -join ' | ')"
}

Write-Output $executable
