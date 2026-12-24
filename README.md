# Ydive

> 免费、本地可控、能挡住旁人插话的 Windows 中文语音桌面助手 —— 双击右 Ctrl 唤醒，喊一声「小艺」它才动手。

![Ydive 演示：免提唤醒、一次双击精准打开、光标可见轨迹、声纹锁拦截旁人、「退下吧」语音退出](assets/demo.gif)

[![Release v20](https://img.shields.io/badge/release-v20-0A84FF?style=flat-square)](https://github.com/ZY-5427/Ydive/releases/latest)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-00A4EF?style=flat-square&logo=windows)](#)
[![License](https://img.shields.io/badge/license-MIT-30D158?style=flat-square)](LICENSE)

把 [Freefall](https://github.com/walidboulanouar/freefall)（v0.3.0 Windows 预览版）变成中文语音桌面助手的 Windows 配置与补丁包（版本：**v20**，Release 页提供 v20 完整包）：

> 双击右 Ctrl 免提说话 → 火山引擎「豆包流式语音识别 2.0」实时上屏 → DeepSeek 视觉规划 + UIA 元素定位 + Freefall 整屏执行 → 屏幕底部胶囊 HUD 与屏缘状态光晕。

本项目不是 OpenAI 官方 Skydive，也与 Freefall 上游无隶属关系；它是在 Freefall 之上增加中文语音交互与定位/速度增强的独立配置与补丁集。

## 功能亮点（v20）

- **「小艺」点名才应 + 自主看屏决策（默认连续对话）**：双击右 Ctrl 开启免提监听，指令以唤醒词开头（如「小艺帮我打开B站并搜索三体」），停顿超过 **1 秒**自动执行；不带唤醒词的旁人聊天一律忽略，也不会打断正在跑的任务。模型内置「先看当前屏幕再决策」原则（识别任务栏遮挡/全屏状态，优先 `open`/`window` 等原生路径，不靠固有图标位置盲猜）；唤醒词可在本地配置中自定义。
- **打开应用/文件夹：自动置前 + 绝不连开多个窗口（v20 强化）**：说「小艺打开此电脑 / 记事本 / 浏览器」直接走本地毫秒级通道，新开的窗口会被**强制弹到最前面**（绕过 Windows 前台锁，不会只闪任务栏）；「此电脑」直达带 C/D 盘符的原生盘符视图（不再误用 Win+E 打开「主文件夹」），浏览器/记事本/此电脑等已开着时只切到已有窗口、绝不新开一堆。内置严格防重（`open` 去重 + 任务栏 8 秒防连点 + `Win+E` 单任务限一次）和 UIA 扫描 2 秒限时+最新帧重取，窗口打开后不会再因为看旧截图而反复重开。
- **语音退出与一次到位**：带唤醒词说 **「小艺退下吧 / 小艺退出语音助手」**（或在按住模式下说「退下吧」）立即收起语音胶囊；打开文件夹/程序默认一次 `double` 或一次 `open` 到位，内置防连点护栏。
- **声纹锁（可选，本地离线防旁人抢话）**：设置面板一键录入 15 秒声纹（阿里 CAM++ ONNX 模型本地推理）。旁人说话不会执行新指令，也不会打断正在跑的任务；开启声纹后**不卡界面、0.85 秒超时兜底放行**。声音和特征不出本机，不存录音。
- **光标可见性 + 丝滑轨迹**：
  - 模型截图上自动画青色十字准星（让模型知道鼠标现在停在哪）；
  - 鼠标平滑滑行移动（不再瞬移），点击落点弹出青色光圈（你对准落点一目了然，且光圈对模型截图隐身）；
  - 本地微移秒指令：直接说「往右移一点」「往左移80」「点一下」约 0.1 秒响应，无需等大模型思考。
- **定位与执行增强**：
  - **UIA 元素表 + 元素双击**：控件编号 `press #N` / `double #N` / `type #N "文本"`，实时回读中心坐标；
  - **网格放大 inspect**：自带 0–1000 红蓝网格刻度；
  - **原生快命令**：`open`（打开应用/网址/文件夹）、`window`（切窗口）、`close`（毫秒关窗，等同右上角 X）、`maximize` / `restore`（原生最大化/还原，规避 Win11 Win+Up 分屏吸附）、`web`（DOM 操作）、`clipboard`（本地表格整表粘贴）、`shell`（受限代码生成 Word/Excel/PPT）、长文本 `type` 自动剪贴板粘贴；
  - **资料夹与记忆**：本地个人资料夹按需读取（说「资料夹」才读），语音自然说法追加操作记忆，胶囊可最小化为小胶囊（记忆状态），屏缘三色呼吸柔光指示状态。
- **模型可换与自适应思考**：默认 DeepSeek `deepseek-flash`（思考开关开启时简单任务 off、复杂任务 medium）；支持在 ⚙ 设置面板配置 ASR 和规划模型协议/Key。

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
4. 启动：`pythonw "%USERPROFILE%\.zcode\tools\freefall-voice\freefall_voice.py"`（安装脚本已建开机自启快捷方式 `FreefallVoice.lnk`）。

## 对话模式设置（设置第一栏）

- **双击唤醒 · 叫「小艺」连续对话**（默认）：双击右 Ctrl 开启免提，每次指令以唤醒词开头（如「小艺帮我打开B站」），停顿超过 1 秒自动执行；不带唤醒词的旁人说话一律忽略也不打断任务（微移「往右一点」和退出「退下吧」同样需带唤醒词）。唤醒词可在 `~/.freefall/dialog_mode.json` 的 `wake_word` 中自定义（可交给你的 Agent 代改）。
- **按住说话 · 旧版经典模式**：按住右 Ctrl 才收音、松手自动执行，不受旁人说话干扰；按住说话会立即暂停当前任务进行插话；轻点一下暂停/继续，双击关闭。选择自动记忆保存。

## 日常使用速查

- **双击右 Ctrl**：开始免提连续听 / 正在听时再次双击则**取消并关闭**（设置面板开着也能强制关）。
- **单击右 Ctrl**：暂停当前任务或暂停倾听（再单击恢复）。
- **说话指令（默认连续对话模式）**：每条指令以唤醒词开头，如「小艺打开 B 站」「小艺往右一点」「小艺点一下」「小艺继续」「小艺退下吧」。单喊一声「小艺」会叮一声进入 6 秒待命，可直接接一句指令。物理快捷键单击暂停/继续、双击关闭始终有效（在「按住说话」模式下也可直接说「退下吧」）。
- **开启声纹锁**：⚙ 设置 → 声纹锁 → 录入我的声音（15 秒自然读几句指令即可，灵敏度默认宽松）。

## 目录结构

```
config/                       默认配置与底层记忆示例
scripts/
  freefall_voice.py           语音触发守护与胶囊 HUD（主程序）
  speaker_lock.py             本地声纹识别（CAM++ ONNX，非阻塞超时放行）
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
