# Windows PowerShell 5.1 / PowerShell 7，当前用户安装。
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$base = Join-Path $env:LOCALAPPDATA 'SyncBridge-app'
$runtime = Join-Path $base 'electron-44.10.1'
$exe = Join-Path $runtime 'electron.exe'
$url = 'https://github.com/electron/electron/releases/download/v44.10.1/electron-v44.10.1-win32-x64.zip'
$sha = '5099bdc11c6a78edff35851491c1f8228a1c2e844e1b376eee219402c42c6011'
$revision = git -C $project rev-parse --short HEAD
if ($LASTEXITCODE -ne 0 -or $revision -notmatch '^[0-9a-f]{4,64}$') {
    throw '未能读取 Git 提交号。请在项目仓库内运行。'
}
if (-not (Test-Path -LiteralPath (Join-Path $project 'bin\syncthing.exe') -PathType Leaf)) {
    throw '缺少 bin\syncthing.exe，请先准备好本机同步引擎。'
}
Add-Type -AssemblyName System.IO.Compression.FileSystem
$null = [IO.Directory]::CreateDirectory($base)
$version = Join-Path $base $revision
$work = Join-Path $base ('install-' + [Guid]::NewGuid().ToString('N'))
$null = [IO.Directory]::CreateDirectory($work)
try {
    $archive = Join-Path $work 'project.zip'
    $stage = Join-Path $work 'project'
    git -C $project archive --format=zip "--output=$archive" HEAD
    if ($LASTEXITCODE -ne 0) { throw 'git archive HEAD 导出失败。' }
    if ((git -C $project rev-parse --short HEAD) -ne $revision) { throw '安装期间 HEAD 已改变，请重试。' }
    [IO.Compression.ZipFile]::ExtractToDirectory($archive, $stage)
    foreach ($file in 'desktop\main.js','desktop\login.js','desktop\package.json','desktop\preload.js','desktop\syncbridge.ico','syncbridge.py','start.cmd') {
        if (-not (Test-Path -LiteralPath (Join-Path $stage $file) -PathType Leaf)) {
            throw "HEAD 中没有 $file，请先提交桌面程序和图标。"
        }
    }
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
        if (Test-Path -LiteralPath $runtime) { throw "Electron 目录存在但不完整，请检查 $runtime" }
        $zip = Join-Path $work 'electron.zip'
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $zip
        if ((Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash -ne $sha) {
            throw 'Electron 压缩包 SHA256 校验失败，已停止安装。'
        }
        $unpacked = Join-Path $work 'runtime'
        [IO.Compression.ZipFile]::ExtractToDirectory($zip, $unpacked)
        if (-not (Test-Path -LiteralPath (Join-Path $unpacked 'electron.exe') -PathType Leaf)) {
            throw '压缩包中缺少 electron.exe。'
        }
        [IO.Directory]::Move($unpacked, $runtime)
    }

    # 版本目录按提交复用。更新 bin 时跳过内容相同的运行中文件。
    $dest = $stage
    if (Test-Path -LiteralPath $version) {
        if (-not (Test-Path -LiteralPath (Join-Path $version 'desktop\main.js') -PathType Leaf)) {
            throw "已有版本目录不完整，请检查 $version"
        }
        $dest = $version
    }
    $bin = Join-Path $dest 'bin'
    $null = [IO.Directory]::CreateDirectory($bin)
    foreach ($source in Get-ChildItem -LiteralPath (Join-Path $project 'bin') -File -Filter '*.exe') {
        $target = Join-Path $bin $source.Name
        if ((Test-Path -LiteralPath $target) -and
            (Get-FileHash -LiteralPath $source.FullName).Hash -eq (Get-FileHash -LiteralPath $target).Hash) { continue }
        Copy-Item -LiteralPath $source.FullName -Destination $target -Force
    }
    if ($dest -eq $stage) { [IO.Directory]::Move($stage, $version) }

    $launcher = Join-Path $base '启动 SyncBridge.cmd'
    $batch = @'
@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem 只接受本地提交号，避免把 current.txt 里的任意内容当作命令执行。
set "VER="
set /p VER=<"%~dp0current.txt"
if not defined VER goto invalid
set VER | "%SystemRoot%\System32\findstr.exe" /i /r /x "VER=[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]*" >nul
if errorlevel 1 goto invalid
if not "%VER:~64%"=="" goto invalid
set "HIDDEN="
if /i "%~1"=="--hidden" set "HIDDEN=--hidden"
set "EXE=%~dp0electron-44.10.1\electron.exe"
if not exist "%EXE%" goto browser
if not exist "%~dp0%VER%\desktop\main.js" goto invalid
start "" "%EXE%" "%~dp0%VER%\desktop" %HIDDEN%
exit /b %errorlevel%

:browser
if not exist "%~dp0%VER%\start.cmd" goto invalid
if defined HIDDEN (
  call "%~dp0%VER%\start.cmd" --no-browser
) else (
  call "%~dp0%VER%\start.cmd"
)
exit /b %errorlevel%

:invalid
echo 无法启动同桥，请检查 current.txt 和版本目录。
if /i not "%~1"=="--hidden" pause
exit /b 1
'@
    $gbk = [Text.Encoding]::GetEncoding(936)
    [IO.File]::WriteAllText($launcher, (($batch -replace '\r?\n', "`r`n") + "`r`n"), $gbk)
    $stableIcon = Join-Path $base 'syncbridge.ico'
    if (-not (Test-Path -LiteralPath $stableIcon -PathType Leaf)) {
        Copy-Item -LiteralPath (Join-Path $version 'desktop\syncbridge.ico') -Destination $stableIcon
    }
    $shell = New-Object -ComObject WScript.Shell
    foreach ($folder in 'DesktopDirectory', 'Programs') {
        $dir = [Environment]::GetFolderPath($folder)
        if (-not $dir) { throw "无法找到当前用户的 $folder 目录。" }
        # 改名「同桥」之前的快捷方式：确认指向我们的启动器才删，同名的别人的不动
        $oldLink = Join-Path $dir 'SyncBridge 对话台.lnk'
        if (Test-Path -LiteralPath $oldLink -PathType Leaf) {
            $old = $shell.CreateShortcut($oldLink)
            if ($old.TargetPath -eq $launcher -or $old.Arguments -like "*$launcher*") {
                Remove-Item -LiteralPath $oldLink
            } else {
                Write-Host "保留了不是本程序的快捷方式：$oldLink"
            }
        }
        $shortcut = $shell.CreateShortcut((Join-Path $dir '同桥.lnk'))
        $shortcut.TargetPath = $launcher
        $shortcut.Arguments = ''
        $shortcut.WorkingDirectory = $base
        $shortcut.IconLocation = $stableIcon + ',0'
        $shortcut.WindowStyle = 7
        $shortcut.Description = '同桥'
        $shortcut.Save()
    }
    [IO.File]::WriteAllText((Join-Path $base 'current.txt'), $revision, [Text.Encoding]::ASCII)
    # 开机自启的文件也换成新名字（内容不变）
    $startup = [Environment]::GetFolderPath('Startup')
    $oldAuto = Join-Path $startup 'SyncBridge.cmd'
    $newAuto = Join-Path $startup '同桥.cmd'
    if ($startup -and (Test-Path -LiteralPath $oldAuto -PathType Leaf) -and -not (Test-Path -LiteralPath $newAuto)) {
        Move-Item -LiteralPath $oldAuto -Destination $newAuto
    }
    Write-Host "同桥已安装到 $version"
} finally {
    # 只清理由本次安装创建的临时目录。
    $full = [IO.Path]::GetFullPath($work)
    if ([IO.Path]::GetDirectoryName($full) -eq [IO.Path]::GetFullPath($base) -and
        [IO.Path]::GetFileName($full) -match '^install-[0-9a-f]{32}$') {
        Remove-Item -LiteralPath $full -Recurse -Force
    }
}
