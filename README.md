# Cubase AI Bridge

一个独立的 stdio MCP 服务，让 Claude / Codex 通过 Cubase 官方的 MIDI Remote API 操作 Cubase：
调混音台（音量声像、前置滤波、通道 EQ、通道条、发送、新建 FX/编组通道、接到已有通道的路由）、加载和调节插件、读工程内容（轨道、片段、音符、速度、拍号、标记）、速度轨（速度变化、渐变）和拍号、和弦轨、按和弦 / 贝斯 / 鼓型 / 音符描述写 MIDI（含 CC、弯音、延音踏板）、改已有的 MIDI（替换、删除、移调、量化、摇摆、律动、力度、人性化、时值、音阶吸附、和声、琶音、扫弦）、分析调性与和弦、音频转 MIDI（旋律 / 和弦）、用采样拼鼓 loop、编曲结构（插入 / 删除 / 复制 / 移动小节、带名字的标记）、写 / 读 / 清空自动化（音量、声像、静音、发送、前置滤波、通道 EQ、快速控制、插件参数；渐变、LFO、步进、折线）、渲染成音频、片段的静音 / 重复 / 移动、音频事件编辑（淡入淡出、切开、变调、磁带变速、拉伸、对齐小节或速度、磁带停止、滤波、降位、切片重排）、侧链路由和“抽吸”自动化、选音色（插件暴露的鼓组 / 风格 / 预设，.vstpreset 的列出 / 保存 / 加载）、采样库索引与搜索（速度、调性、类型、明暗）、导入音频/MIDI（MIDI 文件可放到任意轨的任意小节、取其中几条轨或几个小节）、导出 MIDI 文件（选轨、选小节）、导出缩混并分析响度、分析音频的速度 / loop 长度 / 调性、鼓 loop 转 MIDI、分轨导出、按响度目标做母带、按参考曲匹配 EQ、增益分级、按每条轨的响度目标推推子、效果器链的保存 / 套用 / 复制、按段落拼出整首歌（可指定某段去掉哪些轨）、整首歌的能量曲线（每小节 / 每段的响度、亮度、宽度、轨数）、分析参考曲的结构并和本曲对比、段落过门和过渡音效、音频量化 / 移调到调性 / 音准修正、MIDI 叠八度 / 变稀、人声电平跟随、一键交付包（母带、混音、分轨、MIDI、说明）、参考曲的和弦进行、旋律贴和弦、贝斯跟底鼓、对着旋律写副旋律、转调（从某小节起整体升降）、节奏松紧检查（对网格、对底鼓、摇摆）、按内容给轨道起名、混响前后层次、找最适合循环的小节、一次搭好一首歌（速度、轨道、段落标记、混响）、录音清理（降噪、去咔哒声、门限）、音频生成和声 / 人工双轨、掩蔽轨自动让位（EQ 和声像）、压共振、MIDI 折进乐器音域、和弦重新排位（平滑连接、drop2）、MIDI 清理和力度压缩、军鼓往后坐和鬼音、碎核式剪 break（滚奏、变调切片、按强度和种子自动改编）、低音区音程检查、按音色找相似采样、去齿音和换气声、多话筒相位对齐、按测量设压缩器、跟随自由速度的录音（写速度轨）、用采样替换 / 加厚录好的鼓、多遍录音按乐句挑最好的拼接、单声道兼容检查、无缝 loop 导出（带循环点）、声部和声冲突检查、录音的和弦写进和弦轨、音频对齐到另一条轨（贝斯对底鼓）、跟随电平的避让自动化、延时 / 预延迟按音符时值同步、按速度轨生成节拍器轨、音频事件统一响度、按静音切开音频、MIDI 演奏跟随速度、整体音高校准（A = 432 → 440）、一次执行多个调用、音色处理（宽度、低频单声道、瞬态、饱和、反向混响、保留共振峰的变调）、混音体检（对比参考曲、分轨找频段掩蔽）、低频清理（低切设到每条轨的最低音下面）、插件电平匹配、母带交付质检、工程说明文档、按静音导出切片（带音名）、只移共振峰、去交流声、磁带抖动（wow / flutter）、节奏门、按速度自动声像、去喷麦、自动声像布局、工程体检、工程还原点、保存/对比/恢复混音快照、走带控制、执行快捷键命令、管理工程和轨道。共 108 个 `cubase_*` 工具。
不模拟键盘鼠标，也不依赖 Mackie Control。

工作方式：Cubase 里运行一个 MIDI Remote 脚本（`midi_remote/cubaseaibridge_aibridge.js`），
它和 Python 端通过两个 loopMIDI 端口收发 SysEx 消息。
工具列表、实测结果和已知限制见 [docs/ai_bridge.md](docs/ai_bridge.md)。

## 环境要求

- Windows、Cubase 14 或 15（加载和删除插件需要 15.0.20 及以上）
- [loopMIDI](https://www.tobias-erichsen.de/software/loopmidi.html)，建两个端口：`AIBRIDGE_TO_CUBASE`、`AIBRIDGE_FROM_CUBASE`
- Python 3.11（依赖见 `requirements.txt`：`mcp` 1.x、`mido`、`python-rtmidi`、`pywin32`；响度分析用 `numpy`、`scipy`）
- Node.js（只有跑脚本的离线检查时才需要）

## 安装

```powershell
py -3.11 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
& .\.venv\Scripts\python.exe -m cubase_ai_bridge.generate --from-table --install
```

最后一步把脚本装到 `文档\Steinberg\Cubase\MIDI Remote\Driver Scripts\Local\cubaseaibridge\aibridge\`。
装好后重启 Cubase 并打开一个工程，脚本会通过端口名自动识别。
在 `工作室设置 → MIDI 端口设置` 里，把两个 AIBRIDGE 端口从 `All MIDI Inputs` 里去掉。

### 从旧的 KIStudio 脚本迁移

这个项目以前的脚本叫 `KIStudio AIBridge`，装在 `Local\kistudio\aibridge\` 里。两个脚本用的端口相同，不要同时装着：

1. 在 Cubase 里保存工程，然后退出 Cubase。
2. 运行上面的 `generate --from-table --install`。
3. 删除（或移走）旧文件夹 `...\Driver Scripts\Local\kistudio`。
4. 启动 Cubase、打开工程。如果 MIDI Remote 管理器里还有旧的 KIStudio 条目，就删掉它。
5. 调用 `cubase_bridge_status`，`script_version` 显示 `1.5.0` 就说明换好了。

协议和命令表没变，所以这个服务也能连旧脚本（版本 1.3.0），脚本可以以后再换；写 / 读自动化需要 1.5 脚本（新的绑定和流式写值）。
新建工程用的空白模板缓存改到了 `%LOCALAPPDATA%\CubaseAIBridge\Blank.cpr`，第一次新建工程时会自动重建（约 25 秒）。

## 接入 MCP 客户端

入口是 `run_server.py`，任意工作目录都能启动。下面 `<repo>` 换成本仓库的路径。

Claude Code（`~/.claude.json` 的 `mcpServers`）：

```json
"cubase": {
  "type": "stdio",
  "command": "<repo>\\.venv\\Scripts\\python.exe",
  "args": ["<repo>\\run_server.py"],
  "env": {}
}
```

Codex（`~/.codex/config.toml`）：

```toml
[mcp_servers.cubase]
command = '<repo>\.venv\Scripts\python.exe'
args = ['<repo>\run_server.py']
startup_timeout_sec = 60
```

同一时间只让一个 MCP 服务连这两个 loopMIDI 端口。

### 用法手册（Claude Code skill）

`skills/cubase-music/SKILL.md` 写的是做一首歌时各个工具的先后顺序和工具描述里没有的经验。复制到
`~/.claude/skills/cubase-music/`，Claude Code 在用 `cubase_*` 工具做音乐时会自动读它：

```powershell
New-Item -ItemType Directory -Force "$HOME\.claude\skills\cubase-music" | Out-Null
Copy-Item .\skills\cubase-music\SKILL.md "$HOME\.claude\skills\cubase-music\SKILL.md"
```

## 测试

```powershell
& .\.venv\Scripts\python.exe -m tests.ai_bridge_selftest     # 模拟 Cubase，不用 MIDI 端口
& .\.venv\Scripts\python.exe -m tests.server_smoketest       # 通过 stdio 启动服务，列出工具
node tests\ai_bridge_js_harness.js                            # 离线检查 MIDI Remote 脚本
```

## 许可证

MIT，见 [LICENSE](LICENSE)。
