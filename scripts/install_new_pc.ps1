param([switch]$NoAutoStart)
# Freefall 语音控制配置包 · 新电脑安装脚本（Windows x64）
# 用法：右键“以管理员身份运行”PowerShell -> cd 到解压目录 -> powershell -ExecutionPolicy Bypass -File scripts\install_new_pc.ps1
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$ScriptsSrc = Join-Path $Root "scripts"
$VoiceDir = Join-Path $env:USERPROFILE ".zcode\tools\freefall-voice"
$McpDir   = Join-Path $env:USERPROFILE ".zcode\tools\freefall-mcp"
$CfgDir   = Join-Path $env:USERPROFILE ".config\freefall"
New-Item -ItemType Directory -Force -Path $VoiceDir, $McpDir, $CfgDir | Out-Null
foreach ($f in @("freefall_voice.py", "speaker_lock.py", "tray_app.py", "freefall_patched.py", "volc_asr.py", "ydive.ico", "effort_probe.py")) {
    Copy-Item (Join-Path $ScriptsSrc $f) $VoiceDir -Force
}
$patchSrc = Join-Path $ScriptsSrc "freefall_patch"
$patchDst = Join-Path $VoiceDir "freefall_patch"
if (Test-Path $patchSrc) {
    New-Item -ItemType Directory -Force -Path $patchDst | Out-Null
    Copy-Item (Join-Path $patchSrc "*") $patchDst -Recurse -Force
}
foreach ($f in @("start_freefall_brain.py", "run_freefall_mcp.py")) {
    Copy-Item (Join-Path $ScriptsSrc $f) $McpDir -Force
}
$cfgDst = Join-Path $CfgDir "config.toml"
if (-not (Test-Path $cfgDst)) { Copy-Item (Join-Path $Root "config\freefall-config.toml") $cfgDst }
$volcKeyFile = Join-Path $VoiceDir "volc_api_key.txt"
if (-not (Test-Path $volcKeyFile)) {
    [System.IO.File]::WriteAllText($volcKeyFile, "", (New-Object System.Text.UTF8Encoding($false)))
}
$memDst = Join-Path $VoiceDir "voice_memory.md"
if (-not (Test-Path $memDst)) { Copy-Item (Join-Path $Root "config\voice_memory.example.md") $memDst }

$modelsSrc = Join-Path $ScriptsSrc "models"
$modelsDst = Join-Path $VoiceDir "models"
if (Test-Path $modelsSrc) {
    New-Item -ItemType Directory -Force -Path $modelsDst | Out-Null
    Copy-Item (Join-Path $modelsSrc "*") $modelsDst -Recurse -Force
}

# 找 python / pythonw（优先 PATH，其次默认安装路径）
$py = $null
$cmd = Get-Command python.exe -ErrorAction SilentlyContinue
if ($cmd) { $py = $cmd.Source }
if (-not $py -or -not (Test-Path $py)) {
    $py = Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"
}
if (-not (Test-Path $py)) {
    Write-Host "找不到 python.exe，请先安装 Python 3.13 x64 (python.org)，勾选 tcl/tk 和 Add to PATH。" -ForegroundColor Red
    exit 1
}
$pyw = Join-Path (Split-Path -Parent $py) "pythonw.exe"
if (-not (Test-Path $pyw)) { $pyw = $py }

# 验证解释器必须带 tkinter（Freefall 内嵌 Python 没有 tkinter，不能用来跑悬浮窗守护进程）
& $py -c "import tkinter" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "当前 Python 缺少 tkinter（不可用 Freefall 内嵌 Python 跑悬浮窗）。请安装 python.org 官方 Python 3.13 x64 并勾选 tcl/tk。" -ForegroundColor Red
    exit 1
}

# 桌面快捷方式（Ydive 语音助手.lnk）：双击启动；已在后台运行时弹出设置面板
$desktop = [Environment]::GetFolderPath("Desktop")
$deskLnk = Join-Path $desktop "Ydive 语音助手.lnk"
$ws = New-Object -ComObject WScript.Shell
$dlnk = $ws.CreateShortcut($deskLnk)
$dlnk.TargetPath = $pyw
$dlnk.Arguments = '"' + (Join-Path $VoiceDir "freefall_voice.py") + '"'
$dlnk.WorkingDirectory = $VoiceDir
$dlnk.WindowStyle = 7
$dlnk.Description = "Ydive 语音助手（双击启动/唤出设置）"
$icoFile = Join-Path $VoiceDir "ydive.ico"
if (Test-Path $icoFile) { $dlnk.IconLocation = "$icoFile,0" }
$dlnk.Save()
Write-Host "已创建桌面快捷方式: $deskLnk"

# 开机自启动：写 HKCU Run 注册表（默认开启；用户可在设置页或托盘右键菜单随时关闭）
# 清理旧的启动文件夹快捷方式（移入回收站），统一由 Run 键管理，避免重复启动或关不掉
$startupLnk = Join-Path ([Environment]::GetFolderPath("Startup")) "FreefallVoice.lnk"
if (Test-Path $startupLnk) {
    try {
        Add-Type -AssemblyName Microsoft.VisualBasic
        [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile($startupLnk, 'OnlyErrorDialogs', 'SendToRecycleBin')
    } catch {}
}
$runKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
if (-not $NoAutoStart) {
    $runCmd = '"' + $pyw + '" "' + (Join-Path $VoiceDir "freefall_voice.py") + '"'
    Set-ItemProperty -Path $runKey -Name "YdiveVoice" -Value $runCmd -Type String
    Write-Host "已开启开机自启动（注册表 Run: YdiveVoice）"
} else {
    Remove-ItemProperty -Path $runKey -Name "YdiveVoice" -ErrorAction SilentlyContinue
    Write-Host "按参数 -NoAutoStart 未开启开机自启动"
}

# 检查 Freefall 是否已安装（没装则提示；MSI 在 installers\ 下）
$ff = "C:\Program Files\Freefall\brain\python\python.exe"
if (-not (Test-Path $ff)) {
    Write-Host "未检测到 Freefall（$ff）。请先以管理员身份运行:" -ForegroundColor Yellow
    Write-Host "  msiexec /i `"$Root\installers\Freefall-windows-x64.msi`""
}

# 声纹锁依赖（sherpa-onnx 二进制包，离线本地推理）
$spkCheck = & $py -c "import sherpa_onnx" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "正在安装声纹锁依赖 sherpa-onnx（约 40MB）..." -ForegroundColor Yellow
    & $py -m pip install sherpa-onnx==1.12.40 numpy -i https://pypi.tuna.tsinghua.edu.cn/simple
    if ($LASTEXITCODE -ne 0) { & $py -m pip install sherpa-onnx==1.12.40 numpy }
}

# 离线自检
& $py (Join-Path $VoiceDir "freefall_voice.py") --selftest

Write-Host ""
Write-Host "== 还需手动完成（详见 README.md 第 4 步） =="
Write-Host "1) DeepSeek Key -> $env:USERPROFILE\.zcode\tools\deepseek-search-mcp\config.json  (内容 {`"api_key`":`"sk-...`"})"
Write-Host "2) 火山语音 API Key -> $volcKeyFile （单行粘贴）"
Write-Host "3) 启动：双击桌面「Ydive 语音助手.lnk」或已自动后台运行（开机自启默认开启）。默认长按右 Ctrl 说话。"
Write-Host "4) 日志：$env:USERPROFILE\.freefall\voice-trigger.log （最后一行应为 voice trigger ready ...）"

# 安装完成后立即后台启动守护进程（若尚未在运行）
$running = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*freefall_voice.py*" }
if (-not $running) {
    Start-Process -FilePath $pyw -ArgumentList ('"' + (Join-Path $VoiceDir "freefall_voice.py") + '"') -WorkingDirectory $VoiceDir
    Write-Host "已在后台启动 Ydive 语音助手（默认长按右 Ctrl 说话）。" -ForegroundColor Green
}
