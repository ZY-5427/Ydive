# Ydive

> 免费、本地可控、极速执行的 Windows 中文语音桌面助手 —— 默认按住右 Ctrl 说话、松手即做；也可一键切换「双击唤醒 + 小艺免提」。

![Ydive 演示：免提唤醒、一次双击精准打开、光标可见轨迹、声纹锁拦截旁人、「退下吧」语音退出](assets/demo.gif)

[![Release v20](https://img.shields.io/badge/release-v20-0A84FF?style=flat-square)](https://github.com/ZY-5427/Ydive/releases/latest)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-00A4EF?style=flat-square&logo=windows)](#)
[![License](https://img.shields.io/badge/license-MIT-30D158?style=flat-square)](LICENSE)

把 [Freefall](https://github.com/walidboulanouar/freefall)（v0.3.0 Windows 预览版）变成中文语音桌面助手的 Windows 配置与补丁包（当前版本：**v20 修订版 5（通用色卡磁吸、新标签防重复与循环稳定终版）**，Release 页与 123 云盘提供最新 v20 完整包）：

> 按住右 Ctrl 说话（默认）或双击右 Ctrl 喊「小艺」免提 → 火山引擎「豆包流式语音识别 2.0」实时上屏 → DeepSeek 极速规划 + UIA 元素定位 + 本地小脑批量执行 → 屏幕底部紧凑胶囊 HUD 与屏缘状态光晕。

本项目不是 OpenAI 官方 Skydive，也与 Freefall 上游无隶属关系；它是在 Freefall 之上增加中文语音交互与定位/速度增强的独立配置与补丁集。


## 核心交互原则（Mouse-First 视觉鼠标操控）

- **通用色卡磁吸与目标色解析（所有软件通用）**：本地色检自动识别你「要改成的目标色」（如「红色的正方形改回蓝色」准确锁定蓝色，不会误取物体原色），用 HSV 色相区分标准蓝/深蓝/紫、亮红/深红；色卡打开时点击附近即被代码**磁吸**到目标色块正中心。
- **浏览器新标签防重复与关标签安全执行**：链接在后台新标签打开时，代码直接比对浏览器标签列表自动切到新标签，拦截反复 `ctrl+t` 和重复输网址；你明确要求「关掉标签页 / 把重复的视频关掉」时，系统精确本地关标签（`Ctrl+W` 仅在此时授权放行，绝不放开 `Alt+F4` 关整窗，绝不关最后一个标签导致关掉整个浏览器）。
- **循环稳定不崩溃、不自我打断**：修复异常行导致的任务崩溃，坏行单独跳过不影响同批正确命令；内部切窗/发键全部携带自家标记，不再被误判为「用户打断」而截停后续步骤。

- **十字锚点相对纠偏 + 本地像素色检**：截图上的青色圆环与圆心点就是鼠标真实点击位置；颜色/填充任务还会用本地代码直接读十字正下方的真实 RGB 颜色和系统悬停提示（如「橙色」），并算出目标色块中心相对十字的精确偏移量，不再把橙色/深红误当亮红。
- **自我检查与自我纠正闭环**：每一步操作后主动看下一轮截图核对目标状态（颜色真变了且菜单关闭、开关状态对、目标窗口真在前台）再写 `done`；点偏了绝不原样重复坐标或被判 `stuck` 自杀退出，系统会自动附上点击落点的放大图并按十字偏移引导重试或换路径。
- **任务栏禁裸点坐标、切窗口走原生置顶**：任务栏图标间距很小，裸像素点击极易点到隔壁图标（如想点 PPT 点到文件夹）。代码已硬拦截任务栏裸点击：切出已开应用直接按窗口名置顶（`window "PPT"` / `window "演示文稿"`），必须点任务栏时只点 `Elements` 里精确匹配的任务栏按钮（`press #N`）。
- **麦克风被快捷键静音自动恢复**：若系统麦克风被 `Win+Alt+K` 或笔记本 Fn 静音键关掉导致听不到声音，每次按下右 Ctrl 录音前会自动检测并解除静音。

- **默认鼠标键盘直接操作界面，边看屏幕边做**：像人一样用鼠标左键/右键点击菜单、按钮、下拉项与色块，界面变化后按最新截图与 `Elements` 再点下一步，不凭记忆坐标盲点；小图标/色块/开关看不清先 `inspect` 放大看刻度再点。
- **命令行只用于简单确定的动作**：开应用/网址（`open`）、切已有窗口（`window`）、关窗（`close`）、简单文件读写；不用脚本替代软件内部鼠标点击。
- **开关与小控件策略**：优先识别 `Elements` 中的明确控件；识别不清时绝不瞎点，用视觉放大看清（如椭圆开关在最右，蓝底圆点在右为开、灰底在左为关），点完看截图确认状态翻转。

## 功能亮点（v20 终极修订版）

- **默认长按右 Ctrl 说话，一键可切双击免提**：默认 `ptt` 模式（按住右 Ctrl 说话、松手立即识别执行，不按绝不听，不受旁人说话干扰；任务执行中按下即可插话纠正）。在「⚙ 设置 → 对话模式」里一键切换为「双击右 Ctrl 唤醒 + 喊小艺连续对话」（停顿 1 秒自动执行，唤醒词可自定义，选择自动保存）。开机自启动、桌面快捷方式、系统托盘右键菜单（左键开设置，右键含开机自启开关与「彻底退出 Ydive」零残留退出）齐备，托盘与快捷方式使用统一 `ydive.ico` 图标。
- **极速执行大脑（多步打包 + 本地小脑原语）**：借鉴常驻小脑执行思路，内置本地原语 `settle`（画面像素一稳定就立刻走下一步，不再死等固定秒数）与 `waitfor "文字"`（本地轮询 UIA 等目标控件出现再执行）；引导模型把已知连续步骤**一轮打包发出（最多 12–16 行）**并在本地一气呵成执行完，支持 `say` 零废话播报。简单任务自动关闭思考档（thinking off，复杂任务也只给 low），`max_tokens` 预算收紧。
- **同批失败屏障 + 安全止损**：打包批次中任一步真正失败、被拒或 `waitfor` 超时，本批后续危险动作**自动跳过**（防呆不错点，且绝不盲目杀死整个任务，交回模型看新截图继续）；「防偷摸最大化拦截 / 已打开去重」等良性跳过不会误伤后续 `done` 收尾；连续 3 轮无有效命令自动止损退出，不再空转等超时。
- **兼容 DSML / tool_calls 兜底**：新增 `dsml.py` 流式过滤器，模型偶发吐出 DeepSeek 原生 DSML XML 标签或 OpenAI `tool_calls` 字段时自动实时翻译成命令行，杜绝「等了好几秒 0 条命令白跑一轮」。
- **绝不擅自全屏 / 最大化**：只有当用户本次明确说了「最大化 / 全屏 / 铺满」时才执行 `maximize` / `fullscreen` / `win+up`，否则在提示词和执行层双重硬拦截；打开 C 盘、此电脑、应用后绝不会自作主张全屏。
- **盘符 / 此电脑本地秒开 + 严格窗口识别**：「打开此电脑 / 我的电脑 / 小电脑 / 打开 C 盘 / 我的 C 盘 / 此电脑的 C 盘」全部走本地秒开（<0.5s，不过大模型）；已开窗口识别只认纯盘符根目录标题（如 `本地磁盘 (C:)`），绝不会误把你的其他文件夹窗口拽到前面；新开窗口强制弹到最前且不重复开窗。
- **搜索直达与防重复输入**：「在 B 站搜 X / 百度搜 X」直接 `open` 搜索 URL 直达结果页（中文自动 URL 编码），绕开随机热词命名的网页搜索框；内置同目标 20 秒重复 `type` 拦截 + 输入框元素打字前先清空（`Ctrl+A` 仅作用于元素输入框，绝不在桌面乱全选），不会叠出「三体三体三体」。
- **紧凑卡片 HUD + 屏缘光晕**：默认收起卡片尺寸精简至 **400×142**（设置与历史展开页保持 440 宽），屏缘呼吸柔光显示当前状态；内置声纹锁（可选本地离线 CAM++）、光标青色准星与点击光圈、0–1000 网格放大 `inspect`、`web`/`clipboard`/`shell` 快通道、本地资料夹与操作记忆。


## 思考强度与自定义接口（v20 修订版 2）

- **按接口自动实测可用档位**：「设置 → 模型配置 → 操作模型配置」自动实测你当前接口支持的思考档位并只显示可用按钮（只支持低/高就只出低/高；不支持关就无「关」；不支持思考就隐藏选项且运行时不发思考字段）。可点「重新检测接口」重测。
- **自定义接口四要素**：协议栏可点「选预设 ▾」也可**直接打字输入协议**（`openai-compatible` / `deepseek` / `doubao-ark` / `anthropic` / `gemini` 或「豆包 / 自定义」），自由填写接口地址、模型名称与 API Key。
- **拖动位置记忆**：悬浮窗底部「设置」与「取消」正中粗横条，按住左键拖到任意位置松手即记住；换分辨率/DPI 按比例自适应并夹在屏幕内。
- **防刷新死循环**：非用户明确要求刷新时，`Ctrl+R / F5` 每个任务最多执行一次，杜绝反复刷新页面找不到视频的死循环。

## 环境要求

1. Windows 10/11 x64。
2. [Python 3.13 x64](https://www.python.org/downloads/)（勾选 tcl/tk 与 `Add to PATH`）。
3. [Freefall v0.3.0 Windows MSI](https://github.com/walidboulanouar/freefall/releases)（上游下载安装；本仓库不附带 MSI。如果需要打包好安装包与模型的开箱即用 zip，见项目云盘或自行打包 `installers/`）。
4. DeepSeek API Key（规划模型）。
5. 火山引擎流式语音识别 2.0 API Key（也可切换其他 ASR 协议）。
6. 声纹锁可选依赖：`sherpa-onnx==1.12.40`（安装脚本自动安装）；模型 `campplus_zh_cn.onnx` 会在首次启用声纹时自动下载（约 28 MB），也可提前从 [sherpa-onnx releases](https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models) 下载 `3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx` 放到 `%USERPROFILE%\.zcode\tools\freefall-voice\models\campplus_zh_cn.onnx`。

## 安装

1. 安装 Freefall 0.3.0 MSI。
2. 在仓库根目录用 PowerShell 运行：

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\install_new_pc.ps1
   ```

3. 填入两个密钥（只在本地，勿提交，两种方式任选）：
   - **图形界面（推荐）**：启动后点悬浮窗「⚙ 设置 → 模型配置」，直接填写语音模型（火山 ASR）与规划模型（DeepSeek）的接口与 Key；
   - **配置文件**：DeepSeek Key 写入 `%USERPROFILE%/.zcode/tools/deepseek-search-mcp/config.json`（`{"api_key":"sk-..."}`），火山 ASR Key 写入 `%USERPROFILE%/.zcode/tools/freefall-voice/volc_api_key.txt`（单行）。
4. 启动：安装脚本默认已开启注册表开机自启动（`HKCU\...\Run\YdiveVoice`）并创建桌面「Ydive 语音助手.lnk」快捷方式（带 YDive 图标）。也可双击桌面快捷方式或运行 `pythonw "%USERPROFILE%\.zcode\tools\freefall-voice\freefall_voice.py"`；之后在「设置 → 开机自启动」或托盘右键菜单里可随时关闭自启。

## 对话模式设置（设置第一栏）

- **按住说话 · 长按右 Ctrl（默认）**：按住右 Ctrl 才收音、松手自动执行，不按绝不听；按下即暂停当前任务听新指令插话；轻点一下暂停/继续，双击右 Ctrl 取消关闭。
- **双击唤醒 · 叫「小艺」连续对话（可选切换）**：在「设置 → 对话模式」选中后自动保存（重启保持），双击右 Ctrl 开启免提，每句话以唤醒词开头（默认「小艺」，可在 `~/.freefall/dialog_mode.json` 的 `wake_word` 改），停顿超过 1 秒自动执行；不带唤醒词的旁人聊天一律忽略、不打断任务。

## 日常使用速查

- **默认长按模式**：**按住右 Ctrl 说话、松手执行**（例如「打开此电脑」「打开我的 C 盘」「在 B 站搜三体」「打开 C 盘然后打开里面的 Games 文件夹」）。轻点一下右 Ctrl 暂停/继续任务，双击右 Ctrl 取消并关闭语音。
- **切换免提后**：双击右 Ctrl 开始/关闭免提，指令前喊「小艺」，如「小艺打开 B 站」「小艺退下吧」。
- **开启声纹锁**：⚙ 设置 → 声纹锁 → 录入我的声音（15 秒自然读几句指令即可，灵敏度默认宽松）。

## 目录结构

```
config/                       默认配置与底层记忆示例
scripts/
  freefall_voice.py           语音触发守护与胶囊 HUD（主程序）
  speaker_lock.py             本地声纹识别（CAM++ ONNX，非阻塞超时放行）
  tray_app.py                 零依赖系统托盘、注册表自启开关、桌面快捷方式
  ydive.ico                   托盘与桌面快捷方式统一图标
  start_freefall_brain.py     可选：Freefall 本地 brain 启动器
  run_freefall_mcp.py         可选：ZCode MCP 启动器
  volc_asr.py                 火山流式 ASR WebSocket 客户端
  freefall_patched.py         启动器：加载本地 freefall_patch
  install_new_pc.ps1          一键安装脚本
  freefall_patch/             Freefall 0.3.0 Python 包副本 + 本地补丁
```

## 隐私与安全边界

- **发给云端的内容**：屏幕截图与任务文本发往你配置的规划模型（默认 DeepSeek）；语音音频发往火山引擎 ASR。
- **只在本地、绝不上传的内容**：声纹特征（`speaker_profile.json`）与声纹开关配置（`speaker_lock.json`）**完全不经过网络**，`.gitignore` 已默认排除；`voice_memory.md`、`task_model.json`、`volc_api_key.txt` 与本地资料夹同理只存本机。
- 点击/输入受 Freefall 安全层与风险闸门约束；`shell` 为关键词拦截而非沙箱，请合理评估权限边界。

## 许可证与致谢

- 本项目代码：MIT，Copyright (c) 2026 Ydive contributors。
- [Freefall](https://github.com/walidboulanouar/freefall)：MIT；[uiautomation](https://github.com/yinkaisheng/Python-UIAutomation-for-Windows)：Apache-2.0；[comtypes](https://github.com/comtypes/comtypes)：MIT；[OpenUltron](https://github.com/codeWithNitish01/OpenUltron)：Apache-2.0（思路灵感）。
- [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（Apache-2.0）与阿里 CAM++ 中文声纹模型（用于可选声纹锁本地推理）。

完整说明见 `THIRD_PARTY_NOTICES.md` 与 `LICENSES/`。
