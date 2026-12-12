param(
    [string]$PythonExe = 'python',
    [string]$InnoCompiler = ''
)

$ErrorActionPreference = 'Stop'
$env:PYTHONIOENCODING = 'utf-8'
$env:YOLO_AUTOINSTALL = 'false'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
Set-Location -LiteralPath $projectRoot

& (Join-Path $PSScriptRoot 'smoke_test_upgrade_preflight.ps1')

if (-not $InnoCompiler) {
    $compilerCandidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
        'C:\Program Files (x86)\Inno Setup 6\ISCC.exe',
        'C:\Program Files\Inno Setup 6\ISCC.exe'
    )
    $InnoCompiler = $compilerCandidates |
        Where-Object { Test-Path -LiteralPath $_ } |
        Select-Object -First 1
}
if (-not $InnoCompiler -or -not (Test-Path -LiteralPath $InnoCompiler)) {
    throw 'Inno Setup 6 compiler (ISCC.exe) was not found.'
}

& $PythonExe -c 'import sys; sys.exit(1 if sys.version_info[:3] == (3, 10, 0) else 0)'
if ($LASTEXITCODE -ne 0) {
    throw 'Python 3.10.0 is not supported by this PyInstaller build; use Python 3.10.20 or a newer compatible release.'
}

$dependencyCheck = @'
import importlib
import sys
from pathlib import Path

prefix = Path(sys.prefix).resolve()
names = ('PyInstaller', 'PyQt5', 'cv2', 'lxml', 'ultralytics',
         'torch', 'pypinyin', 'send2trash', 'yamlloader')
outside = []
for name in names:
    module = importlib.import_module(name)
    path = Path(module.__file__).resolve()
    if not path.is_relative_to(prefix):
        outside.append('%s: %s' % (name, path))
if outside:
    raise SystemExit('Dependencies outside the build environment:\n' +
                     '\n'.join(outside))
print('Build dependencies verified in', prefix)
'@
& $PythonExe -c $dependencyCheck
if ($LASTEXITCODE -ne 0) {
    throw 'Build dependencies are missing or mixed across Python environments.'
}

$iconPath = Join-Path $projectRoot 'build\LabelImg2Custom.ico'
& $PythonExe (Join-Path $projectRoot 'packaging\create_icon.py') $iconPath
if ($LASTEXITCODE -ne 0) {
    throw 'Could not generate the application icon.'
}

& $PythonExe -m PyInstaller --clean --noconfirm `
    --distpath (Join-Path $projectRoot 'dist') `
    --workpath (Join-Path $projectRoot 'build\pyinstaller') `
    (Join-Path $projectRoot 'packaging\LabelImg2Custom.spec')
if ($LASTEXITCODE -ne 0) {
    throw 'PyInstaller failed.'
}

& (Join-Path $PSScriptRoot 'smoke_test_windows.ps1') `
    (Join-Path $projectRoot 'dist\LabelImg2Custom\LabelImg2Custom.exe')
if (-not $?) {
    throw 'The packaged executable did not pass the startup smoke test.'
}

$broker = Join-Path $projectRoot 'dist\LabelImg2Custom\LabelImg2MCP.exe'
$reply = '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | & $broker
$brokerExit = $LASTEXITCODE
$toolNames = ($reply | ConvertFrom-Json).result.tools.name
$missing = @('preview_box','list_tasks','claim_task','current_task_image','edit_labels_and_next','patch_labels_and_next') |
    Where-Object { $_ -notin $toolNames }
if ($brokerExit -ne 0 -or $missing) {
    throw 'Packaged MCP console executable failed its stdio smoke test.'
}

$appVersion = & $PythonExe -c 'from libs.version import __version__; print(__version__)'
if ($LASTEXITCODE -ne 0 -or -not $appVersion) {
    throw 'Could not read the application version.'
}

& $InnoCompiler "/DAppVersion=$appVersion" `
    (Join-Path $projectRoot 'packaging\LabelImg2Custom.iss')
if ($LASTEXITCODE -ne 0) {
    throw 'Inno Setup compilation failed.'
}

$installerPath = Join-Path $projectRoot (
    "dist\installer\LabelImg2Custom-$appVersion-Setup.exe")
if (-not (Test-Path -LiteralPath $installerPath)) {
    throw 'The installer was not created at the expected path.'
}
Write-Output "Installer ready: $installerPath"
