param(
    [string]$InnoCompiler = '',
    [string]$PythonPath = '',
    [string]$ReleaseDirectory = '',
    [switch]$AppOnly,
    [switch]$InstallerOnly
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Python = if ($PythonPath) { $PythonPath } else { Join-Path $Root '.venv\Scripts\python.exe' }
$Icon = Join-Path $Root 'windows\workbench.ico'
$Release = if ($ReleaseDirectory) {
    $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ReleaseDirectory)
} else { Join-Path $Root 'tmp\desktop-release' }
$Dist = Join-Path $Release 'dist'
$Application = Join-Path $Dist 'LiteratureWorkbench'


if ($AppOnly -and $InstallerOnly) { throw 'Choose AppOnly or InstallerOnly.' }
New-Item -ItemType Directory -Path $Release -Force | Out-Null
Push-Location $Root
try {
    $Metadata = & $Python scripts/verify_preview.py --metadata | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or -not $Metadata.build) { throw 'Cannot determine build identity.' }
    $Version = $Metadata.version
    $Manifest = Join-Path $Release 'release.json'
    if ($InstallerOnly) {
        $Packed = Get-Content -Raw (Join-Path $Application '_internal/release.json') | ConvertFrom-Json
        if ($Packed.source_sha256 -ne $Metadata.source_sha256) { throw 'Outdated application. Rebuild first.' }
    } else {
        $Metadata | ConvertTo-Json | Set-Content -LiteralPath $Manifest -Encoding UTF8
        $Arguments = @(
            '--noconfirm', '--noconsole', '--onedir', '--noupx', '--name', 'LiteratureWorkbench',
            '--icon', $Icon,
            '--distpath', $Dist, '--workpath', (Join-Path $Release 'build'), '--specpath', $Release, '--paths', $Root,
            '--add-data', "$Root/app/templates:app/templates", '--add-data', "$Root/app/static:app/static",
            '--add-data', "$Root/migrations:migrations", '--add-data', "${Manifest}:.",
            '--hidden-import', 'uvicorn.protocols.http.h11_impl', '--hidden-import', 'uvicorn.lifespan.on',
            '--hidden-import', 'uvicorn.loops.asyncio', '--hidden-import', 'webview.platforms.winforms',
            '--hidden-import', 'webview.platforms.edgechromium', '--collect-data', 'webview',
            '--collect-binaries', 'webview', '--collect-all', 'pythonnet', 'app/desktop_entry.py'
        )
        & $Python -m PyInstaller @Arguments
        if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed.' }
    }
    if ($AppOnly) { Get-Item -LiteralPath (Join-Path $Application 'LiteratureWorkbench.exe'); return }
    if (-not $InnoCompiler) {
        $Candidates = @(
            (Join-Path $Root 'tmp\desktop-build-tools\Inno\ISCC.exe'),
            (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'),
            (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe')
        )
        $InnoCompiler = $Candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    }
    if (-not $InnoCompiler) { throw 'Inno Setup 6 compiler missing. Pass -InnoCompiler with its full path.' }
    & $InnoCompiler "/DAppVersion=$Version" "/DApplication=$Application" "/O$Release" 'windows\desktop.iss'
    if ($LASTEXITCODE -ne 0) { throw 'Inno Setup failed.' }
    $Installer = Join-Path $Release "LiteratureWorkbench-$Version-Windows-x64-Setup.exe"
    $Checksum = (Get-FileHash -Algorithm SHA256 -LiteralPath $Installer).Hash.ToLowerInvariant()
    Set-Content -LiteralPath "$Installer.sha256" -Value $Checksum -Encoding ASCII
    & $Python scripts/verify_preview.py $Release --version $Version --source $Metadata.source_sha256
    if ($LASTEXITCODE -ne 0) { throw 'Release verification failed.' }
    Get-Item -LiteralPath $Installer
} finally { Pop-Location }
