param(
    # 默认输出到 desktop\dist\ 和 desktop\build\
    [string]$DistPath = "dist",
    [string]$WorkPath = "build"
)

$ErrorActionPreference = "Stop"
$DesktopRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $DesktopRoot
$VenvScripts = Join-Path $RepoRoot ".venv-desktop\Scripts"
if (-not (Test-Path (Join-Path $VenvScripts "python.exe"))) {
    $FallbackVenv = Join-Path $DesktopRoot ".venv\Scripts"
    if (Test-Path (Join-Path $FallbackVenv "python.exe")) {
        $VenvScripts = $FallbackVenv
    } else {
        throw "未找到桌面打包虚拟环境，请先创建 .venv-desktop 或 desktop\.venv 并安装 desktop\requirements.txt"
    }
}

$PythonExe = Join-Path $VenvScripts "python.exe"
$PyInstallerExe = Join-Path $VenvScripts "pyinstaller.exe"

Push-Location $DesktopRoot
$OriginalPath = $env:PATH
try {
    Write-Host "[1/2] 生成应用图标..."
    & $PythonExe "scripts\make_icon.py"
    if ($LASTEXITCODE -ne 0) { throw "生成图标失败 (exit $LASTEXITCODE)" }

    $PythonHome = (& $PythonExe -c "import sys; print(sys.base_prefix)").Trim()
    $env:PATH = @(
        $VenvScripts,
        $PythonHome,
        (Join-Path $env:SystemRoot "System32"),
        $env:SystemRoot
    ) -join ";"

    Write-Host "[2/2] 打包单文件免安装 StockFloater.exe..."
    & $PyInstallerExe --noconfirm --clean --distpath $DistPath --workpath $WorkPath "StockFloater.spec"
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败 (exit $LASTEXITCODE)" }

    $ExePath = Join-Path (Resolve-Path $DistPath) "StockFloater.exe"
} finally {
    $env:PATH = $OriginalPath
    Pop-Location
}

Write-Host ("打包完成: {0} ({1:N1} MB)" -f $ExePath, ((Get-Item $ExePath).Length / 1MB))
