# Freefall 语音控制配置包 · 新电脑安装脚本（Windows x64）
# 用法：右键“以管理员身份运行”PowerShell -> cd 到解压目录 -> powershell -ExecutionPolicy Bypass -File scripts\install_new_pc.ps1
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$ScriptsSrc = Join-Path $Root "scripts"
$VoiceDir = Join-Path $env:USERPROFILE ".zcode\tools\freefall-voice"
$McpDir   = Join-Path $env:USERPROFILE ".zcode\tools\freefall-mcp"
$CfgDir   = Join-Path $env:USERPROFILE ".config\freefall"
New-Item -ItemType Directory -Force -Path $VoiceDir, $McpDir, $CfgDir | Out-Null
foreach ($f in @("freefall_voice.py", "speaker_lock.py", "freefall_patched.py", "volc_asr.py")) {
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

# 开机自启动快捷方式（启动文件夹）
$startup = [Environment]::GetFolderPath("Startup")
$lnkPath = Join-Path $startup "FreefallVoice.lnk"
$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut($lnkPath)
$lnk.TargetPath = $pyw
$lnk.Arguments = '"' + (Join-Path $VoiceDir "freefall_voice.py") + '"'
$lnk.WorkingDirectory = $VoiceDir
$lnk.WindowStyle = 7
$lnk.Description = "Freefall 语音触发器：按住右Ctrl说话"
$lnk.Save()
Write-Host "已创建开机自启快捷方式: $lnkPath"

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
    & $py -m pip install sherpa-onnx==1.12.40 -i https://pypi.tuna.tsinghua.edu.cn/simple
    if ($LASTEXITCODE -ne 0) { & $py -m pip install sherpa-onnx==1.12.40 }
}

# 离线自检
& $py (Join-Path $VoiceDir "freefall_voice.py") --selftest

Write-Host ""
Write-Host "== 还需手动完成（详见 README.md 第 4 步） =="
Write-Host "1) DeepSeek Key -> $env:USERPROFILE\.zcode\tools\deepseek-search-mcp\config.json  (内容 {`"api_key`":`"sk-...`"})"
Write-Host "2) 火山语音 API Key -> $volcKeyFile （单行粘贴）"
Write-Host "3) 启动：双击启动文件夹里的 FreefallVoice.lnk，或: `"$pyw`" `"$VoiceDir\freefall_voice.py`""
Write-Host "4) 日志：$env:USERPROFILE\.freefall\voice-trigger.log （最后一行应为 voice trigger ready ...）"
