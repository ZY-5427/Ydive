# Ydive

把 [Freefall](https://github.com/walidboulanouar/freefall)（v0.3.0 Windows 预览版）变成中文语音桌面助手的 Windows 配置与补丁包：

> 按住右 Ctrl 说话 → 火山引擎「豆包流式语音识别 2.0」实时上屏 → DeepSeek 视觉规划 + Freefall 整屏执行 → 屏幕底部信息胶囊 HUD。

本项目不是 OpenAI 官方 Skydive，也与 Freefall 上游无隶属关系；只是给 Freefall 加了一层中文语音入口和若干定位增强补丁。

## 功能

- **按住右 Ctrl 说话**：全局热键，任何窗口可用；紫色胶囊显示状态、流式识别文本、AI 当前动作与步数。
- **边执行边改口**：执行中再按住右 Ctrl 说话可打断重规划；说「停/停止」暂停，说「继续」恢复，说「取消/算了」结束。
- **鼠标接管 = 暂停**：点击、滚轮或移动鼠标超过阈值即暂停，点胶囊「继续」接着跑（不丢目标）。
- **双击右 Ctrl**：立即取消当前任务并关闭胶囊。
- **底层记忆**：`voice_memory.md` 的规则每次任务自动 prepend 到提示词；语音说「记住规则：……」可自动追加。
- **最近任务记忆**：内存中保留最近 20 条完成任务摘要，辅助上下文。
- **Freefall 定位增强补丁**（`scripts/freefall_patch/`）：
  - **inspect 放大图内嵌 0–1000 网格刻度**：小图标/小文字放大后带红蓝刻度线，模型直接读坐标。
  - **Windows UIA 元素列表**：每轮把前台窗口、任务栏/托盘、以及**已展开的弹窗菜单**（`#32768`、ComboBox 下拉、浮动面板）中有名字的控件以 `#N role "名字" @x,y` 形式放进提示词（@ 为 0–1000 网格中心）。例如 `tab "插入"`、`menuitem "保存(S) Ctrl+S"`、`button "微信"`、`button "Microsoft Edge 已固定"` 都能按名字精确命中。
  - **`clipboard "文件名"` 命令**：从桌面/文档/下载读取本地 csv/tsv/txt（CSV 自动转制表符）写入系统剪贴板，随后点目标表格第一格 `press ctrl+v` 即可整表粘贴；文件内容不会发给模型。xlsx 请先另存为 CSV。
- **可选近似/私有模式**：`--private-foreground` 只操作说话时前台应用；也可用 `--app notepad` 固定目标应用。
- **模型可换**：胶囊「⚙ 设置」或 `voice_model.json` / `task_model.json` 中配置 ASR 与规划模型；默认 DeepSeek `deepseek-flash`，支持其他 OpenAI 兼容/DeepSeek 协议。

## 环境要求

1. Windows 10/11 x64。
2. [Python 3.13 x64](https://www.python.org/downloads/)（安装时勾选 tcl/tk 与 `Add to PATH`；需要 `pythonw.exe`）。
3. [Freefall v0.3.0 Windows MSI](https://github.com/walidboulanouar/freefall/releases)（从上游 Release 下载安装；本仓库不附带 MSI）。
4. DeepSeek 开放平台 API Key（规划模型，默认直连 `api.deepseek.com`）。
5. 火山引擎「豆包语音」流式语音识别 2.0 的 API Key（[控制台](https://console.volcengine.com/speech/new/) 开通，按量后付费；也可切换其他 ASR 协议）。
6. 能访问 `api.deepseek.com` 与 `openspeech.bytedance.com`。

## 安装

1. 安装 Freefall 0.3.0 MSI，确认存在：
   - `C:\Program Files\Freefall\brain\python\python.exe`
   - `C:\Program Files\Freefall\bin\freefall-windows.exe`
2. 克隆本仓库后，在仓库根目录以 PowerShell 运行：

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\install_new_pc.ps1
   ```

   脚本会：
   - 拷贝脚本到 `%USERPROFILE%\.zcode\tools\freefall-voice\`（以及可选的 `freefall-mcp` 目录）；
   - 写入默认配置 `%USERPROFILE%\.config\freefall\config.toml`（首次）；
   - 建好 `volc_api_key.txt` 与 DeepSeek `config.json` 空模板、`voice_memory.md`（首次示例）；
   - 建开机自启快捷方式 `FreefallVoice.lnk` 并跑 `--selftest`。

3. 填两个密钥（**不要提交到 Git / 不要发到聊天**）：
   - DeepSeek API Key → `%USERPROFILE%\.zcode\tools\deepseek-search-mcp\config.json`：
     ```json
     {"api_key": "sk-你的key"}
     ```
   - 火山引擎豆包流式 ASR API Key → `%USERPROFILE%\.zcode\tools\freefall-voice\volc_api_key.txt`（单行）。

4. 自检并启动：

   ```powershell
   python "%USERPROFILE%\.zcode\tools\freefall-voice\freefall_voice.py" --selftest
   ```

   看到 `selftest passed: mouse flags ['0x4', '0x10', '0x40'] | key-up events 11` 即通过。然后双击启动文件夹里的 `FreefallVoice.lnk`，日志 `%USERPROFILE%\.freefall\voice-trigger.log` 最后一行应出现 `voice trigger ready: hold RCONTROL to talk ...`。

## 使用示例

- 「在 PowerPoint 里点插入选项卡」——UIA 元素表会给出 `tab "插入" @x,y`，直接点中心。
- 「插入一个正方形」——通过功能区/菜单/绘图工具操作（自绘面板仍可能靠视觉回退，复杂步骤建议分步说）。
- 「把桌面的 data.csv 粘贴到 Prism 表格左上角」——模型先 `clipboard "data.csv"`，点第一格，再 `press ctrl+v`。
- 「打开 Edge，搜索 XXX」——先确认前台是 Edge 再 `ctrl+t` 搜索。
- 「记住规则：打开浏览器默认用 Edge」——写入本地 `voice_memory.md`。

其他设置：

- 换 PTT 热键：环境变量 `FREEFALL_PTT_KEY`（`RCONTROL` 默认 / `LCONTROL` / `F9` / `F10`）。
- ASR 静音断句时长：`FREEFALL_ASR_SILENCE_MS`（默认 5000 ms）。
- 强制 DeepSeek ASR 兜底：`FREEFALL_ASR=deepseek`。
- 单应用私有模式：`pythonw freefall_voice.py --private-foreground`（或 `--app notepad`）。

## 目录结构

```
Ydive/
├─ README.md
├─ LICENSE                      MIT（本项目 + 上游 Freefall 版权声明见 LICENSES/）
├─ THIRD_PARTY_NOTICES.md
├─ LICENSES/                    第三方完整许可证文本
├─ config/
│  ├─ freefall-config.toml      默认 Freefall 模型配置
│  ├─ voice_memory.example.md   底层记忆示例（安装时复制为 voice_memory.md）
│  ├─ volc_api_key.example.txt  火山 Key 填写示例
│  └─ freefall_mcp_snippet.json
└─ scripts/
   ├─ freefall_voice.py         语音触发器守护进程（标准库 + tkinter）
   ├─ volc_asr.py               火山流式识别客户端
   ├─ freefall_patched.py       启动器：优先加载 freefall_patch 副本
   ├─ install_new_pc.ps1        新电脑安装脚本
   ├─ start_freefall_brain.py / run_freefall_mcp.py（可选 MCP）
   └─ freefall_patch/           Freefall 0.3.0 Python 包副本 + 本地补丁 + _vendor
```

## 隐私与安全边界

- **屏幕与任务文本**会发送给你配置的规划模型（默认 DeepSeek）；**语音**会发往火山引擎 ASR。处理未发表数据/敏感内容前请自行评估。
- **密钥与本机配置只在本地**：`.zcode/tools/...` 下的 Key 文件、`voice_memory.md`、`voice_terms.txt`、`voice_model.json`、`task_model.json` 均不应提交或分享；`.gitignore` 已做基本排除。
- `clipboard` 命令会把本地文件内容放进系统剪贴板（**会覆盖当前剪贴板**），文件内容仅在本地，不上传模型；但剪贴板可能被其他应用读取。
- 点击/输入走 Freefall 原有安全闸门；发送、删除、支付等高风险动作会询问。请勿用于绕过权限或批量破坏性操作。

## 已知限制

- 基于 Freefall 0.3.0 Windows preview，上游本身仍在演进；Windows MSI 未签名/未附在本仓库。
- 自绘界面（如部分应用的表格单元格、复杂图表设置面板）不在 UIA 元素表里，只能靠截图 + 坐标网格/`inspect` 回退，精度有限。
- 单任务默认最多 10 轮规划（`freefall_voice.py` 的 `--max-turns`）；复杂任务建议拆成多句或中途插话纠正。
- 语音口述长数字表不可靠；请使用 CSV + `clipboard` 命令。
- 若出现 `ConnectError (api.deepseek.com)`，多为系统代理拦截：脚本已把 `api.deepseek.com` 加入子进程 `NO_PROXY`；仍失败请检查系统代理/环境变量。
- 修改 `freefall_patch` 后请删除其中 `__pycache__`（副本可能带 hash-based unchecked pyc，导致旧字节码被加载）。

## 许可证与致谢

- 本项目代码：MIT，Copyright (c) 2026 Ydive contributors。
- [Freefall](https://github.com/walidboulanouar/freefall)：MIT，Copyright (c) 2026 Freefall contributors。`scripts/freefall_patch/freefall/` 是 0.3.0 副本加本地补丁，详见 `THIRD_PARTY_NOTICES.md`。
- [uiautomation](https://github.com/yinkaisheng/Python-UIAutomation-for-Windows)：Apache-2.0（vendored）。
- [comtypes](https://github.com/comtypes/comtypes)：MIT（vendored）。
- [OpenUltron](https://github.com/codeWithNitish01/OpenUltron)：Apache-2.0，UIA 按名字定位的思路灵感来源（未打包其源码）。

第三方完整许可证文本见 `LICENSES/`。
