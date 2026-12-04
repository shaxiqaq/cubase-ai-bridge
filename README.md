# Cubase AI Bridge

让 Claude / Codex 直接在 Cubase 里做音乐的 MCP 服务：写和弦、旋律、贝斯、鼓，选音色，编曲，剪音频，混音，做母带，导出交付。每一步都在 Cubase 里真实执行，并把结果读回来核对。

> An MCP server that lets Claude / Codex work inside Cubase through its official MIDI Remote API: write and edit MIDI, arrange, edit audio, mix, master and deliver - 108 `cubase_*` tools, every change read back and verified. No keyboard / mouse simulation, no Mackie Control. Windows, Cubase 14 / 15. MIT.

- **不模拟键盘鼠标，也不依赖 Mackie Control**：走 Cubase 官方的 MIDI Remote API（Cubase 15.0.20+ 的 direct access 能读写整个混音台对象树）。
- **108 个 `cubase_*` 工具**，从“搭一首歌”到“交付母带”全流程。
- **每个改动都读回核对**：工具结果里有 `ok` / `verified`，写进去的音符、推子、EQ、发送、自动化、和弦都会从 Cubase 读回来对比。
- **耳朵用测量代替**：响度（BS.1770）、真峰值、频谱、掩蔽、相位、起音、音高、和弦……AI 听不见，就量出来再决定。

## 它是怎么工作的

```
Claude / Codex ──stdio MCP──▶ Python 服务（cubase_ai_bridge）──SysEx / loopMIDI──▶ Cubase 里的 MIDI Remote 脚本
                                  │                                                        │
                                  ├─ Cubase 自己的导出（DAWproject、MIDI 文件、速度轨）读回时间线
                                  ├─ numpy / scipy 做音频分析和处理（处理后的音频导回工程，原文件不动）
                                  ├─ 工程文件（.cpr）同尺寸补丁：API 改不了的路由、发送目标、插件状态
                                  └─ Windows 窗口消息：保存框、导出框、各种对话框
```

- Cubase 里运行脚本 `midi_remote/cubaseaibridge_aibridge.js`（版本 1.5.0），通过两个 loopMIDI 端口和 Python 端收发消息。
- API 读不到的东西（时间线上的片段和音符、速度轨、和弦轨、插件预设），用 Cubase 自己的导出功能导出后读回。
- 一些 API 改不了的设置（把发送接到已有的 FX 通道、侧链、预设加载），会给工程文件打补丁，然后重开工程。
- 安全分级：工具描述里标了 green（只读）/ yellow（会改工程）/ red（删除类，要 `confirm=true`）；有工程还原点（`cubase_checkpoint`）和混音快照（`cubase_snapshot_*`）可以退回。

## 能做什么

### 1. 工程、轨道、走带

| 工具 | 做什么 |
|---|---|
| `cubase_bridge_status` / `cubase_list_projects` | 连接状态、脚本版本、打开的工程、当前弹出的对话框 |
| `cubase_open_project` / `cubase_new_project` / `cubase_save_project` / `cubase_close_project` | 开、建、存、关工程（自动应付打开时的对话框）；同一时间只开一个工程 |
| `cubase_checkpoint` | 工程还原点：一串改动之前存一个，不满意一步退回 |
| `cubase_setup_song` | 一次搭好一首歌：速度拍号、按段落排好的循环标记（Intro / Verse / Chorus…）、轨道和乐器、混响 |
| `cubase_add_track` / `cubase_rename_track` / `cubase_duplicate_track` / `cubase_remove_track` | 加 / 改名 / 复制 / 删轨道（任何语言的名字） |
| `cubase_name_tracks` | 把 “Audio 01”“音频 02” 这种默认名字按内容改成 Kick / Bass / Vocal / Pad / Keys…（听不见就量：衰减、泛音、颤音、和声） |
| `cubase_get_transport` / `cubase_set_transport` | 播放、停止、录音、循环、节拍器、速度、光标、循环区 |
| `cubase_search_commands` / `cubase_run_command` | 搜索并执行 Cubase 的任意快捷键命令（不模拟按键） |
| `cubase_project_check` / `cubase_project_report` | 体检（忘关的独奏 / 监听、没接的输出……各附修法）；把整个工程写成一份 Markdown 说明交给混音师 |
| `cubase_batch` | 一次调用里按顺序执行多个工具 |
| `cubase_answer_dialog` / `cubase_direct_access` | 回答 Cubase 弹出的对话框；底层对象树读写（其他工具没覆盖到时） |

### 2. 作曲与编曲

| 工具 | 做什么 |
|---|---|
| `cubase_write_midi` | 写 MIDI：和弦进行（`'Fmaj7 Em7 \| Dm7:2 G7:2'`，平滑排位 / 琶音 / 脉冲）、贝斯（根音、根五、自己写）、鼓型（`'x...x...'`，重音、轻音、鬼音、摇摆）、音符、CC / 弯音 / 延音踏板、导入 MIDI 文件的某几轨某几小节；`bass_follow` 让贝斯跟着底鼓，`counter_to` 对着旋律写副旋律（三音七音的引导音线，不交叉、无平行五八度） |
| `cubase_edit_midi` | 改已有的 MIDI：移调、量化（含摇摆、律动模板、从鼓 loop 取律动）、力度（设定 / 缩放 / 渐变 / 压缩）、人性化、时值、吸附到音阶、加和声、琶音、扫弦、叠八度、变稀、贴和弦、折进乐器音域、**和弦重新排位**（平滑连接 / drop2 / drop3 / open）、**MIDI 清理**（重复触发、重叠、碎音、卡住的长音）、**整体挪几毫秒**（军鼓往后坐）、**鬼音** |
| `cubase_write_chords` / `cubase_read_chords` | 写 / 读和弦轨 |
| `cubase_chords_from_audio` | 从录音（吉他、钢琴、整首歌）扒和弦写进和弦轨 |
| `cubase_analyze_harmony` / `cubase_check_harmony` | 分析调性与每小节和弦；检查小二度冲突、贝斯不在和弦里、调外音、平行五八度、低音区音程太近发浑 |
| `cubase_drum_loop` / `cubase_drum_fill` / `cubase_transition_fx` | 用采样拼鼓 loop；段落交界加过门；合成上扬 / 下落 / 冲击等过渡音效 |
| `cubase_edit_arrangement` / `cubase_song_form` / `cubase_edit_event` | 插入 / 删除 / 复制 / 移动小节和带名字的标记；按段落拼出整首歌（某段去掉哪些轨）；片段的静音 / 复制 / 移动 |
| `cubase_modulate` | 转调：从某小节起整首升降（MIDI 移调、音频保留共振峰变调、和弦轨改名） |
| `cubase_set_tempo_map` / `cubase_read_tempo_map` / `cubase_follow_tempo` / `cubase_click_track` | 速度变化和渐变、拍号；让工程跟着没打节拍器的录音走；按速度轨生成节拍器音轨 |
| `cubase_read_arrangement` | 读时间线：每条轨的片段、音符、速度、拍号、标记 |

### 3. 音色、插件、采样

| 工具 | 做什么 |
|---|---|
| `cubase_list_plugins` / `cubase_load_plugin` / `cubase_remove_plugin` | 搜已安装的插件；把效果器装进插入槽、把乐器装上乐器轨（不打开插件界面） |
| `cubase_get_plugin_params` / `cubase_set_plugin_param` / `cubase_set_insert_state` | 读写任意插件参数（按名字，用插件自己的显示值，如 `-3 dB`、`1/8 D`）；开关 / 旁通 |
| `cubase_list_sounds` / `cubase_list_presets` / `cubase_save_preset` / `cubase_load_preset` | 插件暴露的鼓组 / 风格 / 预设选项；.vstpreset 的列出、保存、加载 |
| `cubase_fx_chain` | 效果器链存成模板、套到别的轨、在轨之间复制 |
| `cubase_index_samples` / `cubase_find_samples` | 给采样库建索引（速度、调性、类型、明暗、音色指纹），按条件或“像这个声音”搜 |

### 4. 音频编辑（`cubase_edit_audio` 等）

`cubase_edit_audio` 处理一个音频事件：在 Python 里处理后导回原位或放到新轨，原文件不动。

| 类别 | 操作 |
|---|---|
| 基本 | 淡入淡出、切开、删除、按静音切开（像 Detect Silence）、增益、标准化、统一响度（LUFS）、反转 |
| 时间和音高 | 变调（保持时长 / 可保留共振峰）、磁带变速、拉伸、对齐到小节数或速度、磁带停止 / 启动、量化（对网格、带摇摆、对另一条轨的起音）、移到目标调、音准修正、整体校音（A=432→440）、只移共振峰、往后 / 往前挪几毫秒 |
| 录音清理 | 降噪、去咔哒声、门限、去交流声（50/60 Hz 及谐波）、去喷麦、去齿音、压换气声 |
| 生成 | 和声（三度上下，按调）、人工双轨、反向混响 |
| 音色和空间 | 宽度、低频单声道、瞬态、饱和（磁带 / 电子管 / 硬削）、滤波、降位、降采样、磁带抖动（wow / flutter）、节奏门、跟速度的自动声像 |
| 切片和碎核 | 按网格切片重排（`'1 2 3 3 - r4'`），**滚奏** `13*4`、**切片变调** `5^-12`，**碎核式自动剪 break**（`break_edit`：按强度和种子换片、反转、变调、留空、军鼓滚奏过门） |

其他音频工具：`cubase_audio_to_midi`（旋律 / 和弦 / 鼓转 MIDI）、`cubase_render`（渲染成音频）、`cubase_comp_takes`（多遍录音按乐句挑最好的拼成一遍）、`cubase_drum_replace`（用采样替换或加厚录好的鼓，逐个对齐）、`cubase_align_phase`（多话筒相位对齐）、`cubase_export_chops`（按静音导出切片，文件名带音名）、`cubase_find_loop` / `cubase_export_loop`（找最适合循环的小节、导出带循环点的无缝 loop）、`cubase_import_audio` / `cubase_import_midi`。

### 5. 混音

| 工具 | 做什么 |
|---|---|
| `cubase_list_channels` / `cubase_set_channel` / `cubase_get_meters` | 推子（按 dB 精确到读回）、声像、静音独奏、录音监听；电平表 |
| `cubase_get_channel_strip` / `cubase_set_channel_filter` / `cubase_set_channel_eq` / `cubase_set_strip_module` | 通道条：低切高切、四段 EQ、门 / 压缩 / 饱和 / 限制模块 |
| `cubase_set_send` / `cubase_create_bus` / `cubase_set_routing` | 发送电平、新建 FX / 编组通道、把发送和输出接到已有通道（含侧链输入） |
| `cubase_gain_stage` / `cubase_balance` / `cubase_ride_volume` | 增益分级；按每条轨的目标响度推推子；像混音师一样跟着人声电平推自动化 |
| `cubase_compress` / `cubase_gain_match` | 按测量设压缩器（目标压缩量和风格）；插件开关前后响度对齐 |
| `cubase_unmask` / `cubase_tame_resonances` / `cubase_clean_lows` / `cubase_match_eq` | 掩蔽的轨自动让位（EQ 和声像）；压固定共振；低切设到每条轨最低音下面；按参考曲匹配 EQ |
| `cubase_spread_pan` / `cubase_reverb_depth` / `cubase_sync_delay` | 自动声像布局；用一个混响排出前中后层次；延时和预延迟按音符时值同步 |
| `cubase_write_automation` / `cubase_read_automation` / `cubase_clear_automation` | 自动化：音量、声像、发送、滤波、EQ、插件参数；渐变、LFO、步进、折线、跟随另一条轨电平的避让 |
| `cubase_snapshot_save` / `_list` / `_diff` / `_restore` | 混音快照：存、比较、恢复 |

### 6. 检查、分析、母带、交付

| 工具 | 做什么 |
|---|---|
| `cubase_mix_check` / `cubase_mono_check` / `cubase_energy_map` / `cubase_timing_check` | 混音体检（对参考曲、分轨找掩蔽）；单声道兼容；整首歌每小节的响度 / 亮度 / 宽度 / 密度；节奏松紧（对网格、对底鼓、认得出摇摆） |
| `cubase_analyze_audio` / `cubase_analyze_song` / `cubase_compare_song` | 分析 WAV（响度、真峰值、频谱、速度、调性）；画出参考曲的结构（段落、能量、和弦）并和本曲对比 |
| `cubase_master_loudness` / `cubase_master_qc` | 按响度目标做母带（限制器）；交付质检（格式、削波、真峰值、直流、掉音、咔哒声、单声道、各平台会调低多少、动态） |
| `cubase_export_mixdown` / `cubase_export_stems` / `cubase_export_midi` / `cubase_deliver` | 导出缩混（可顺带分析）、分轨、MIDI 文件；一键交付包（母带、混音、分轨、MIDI、说明） |

每个工具的参数、实测记录和已知限制见 [docs/ai_bridge.md](docs/ai_bridge.md)。

## 用起来是什么样子

直接用中文说要做什么，Claude 会挑工具、一步步做并核对。例如：

- “新建一首 82 BPM 的 lofi：Intro 4 小节、Verse 8、Chorus 8，Am7 – Fmaj7 – C – G，Rhodes 弹和弦、贝斯跟底鼓、鼓带 58% 摇摆，军鼓往后坐 20 ms 加鬼音。”
- “Pad 太挤了，帮它和人声让位，再把整首歌左右铺开，用一个混响排出前后层次。”
- “这段人声有交流声和喷麦，清理一下，再做一轨上三度和声。”
- “把这个 break 对到 174 BPM，强度 0.7 剪成碎核，每两小节加一组滚奏。”
- “最后一遍副歌升一个全音，母带做到 −14 LUFS，跑一遍交付质检，出交付包。”

`skills/cubase-music/SKILL.md` 是给 Claude 看的用法手册：做一首歌的先后顺序，以及工具描述里没写的经验。

## 环境要求

- Windows、Cubase 14 或 15（加载 / 删除插件、读写整个混音台需要 15.0.20 及以上；大部分新功能按 Cubase 15 实测）
- [loopMIDI](https://www.tobias-erichsen.de/software/loopmidi.html)，建两个端口：`AIBRIDGE_TO_CUBASE`、`AIBRIDGE_FROM_CUBASE`
- Python 3.11（`requirements.txt`：`mcp` 1.x、`mido`、`python-rtmidi`、`pywin32`、`numpy`、`scipy`）
- Node.js（只有离线检查 MIDI Remote 脚本时才需要）

## 安装

```powershell
py -3.11 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
& .\.venv\Scripts\python.exe -m cubase_ai_bridge.generate --from-table --install
```

最后一步把脚本装到 `文档\Steinberg\Cubase\MIDI Remote\Driver Scripts\Local\cubaseaibridge\aibridge\`。装好后重启 Cubase 并打开一个工程，脚本会按端口名自动识别。在 `工作室设置 → MIDI 端口设置` 里把两个 AIBRIDGE 端口从 `All MIDI Inputs` 里去掉。调用 `cubase_bridge_status`，`script_version` 显示 `1.5.0` 就说明连上了。

<details>
<summary>从旧的 KIStudio 脚本迁移</summary>

这个项目以前的脚本叫 `KIStudio AIBridge`，装在 `Local\kistudio\aibridge\`。两个脚本用相同的端口，不要同时装着：保存并退出 Cubase → 运行上面的 `generate --from-table --install` → 删掉旧文件夹 `...\Driver Scripts\Local\kistudio` → 启动 Cubase（MIDI Remote 管理器里还有旧条目就删掉）→ `cubase_bridge_status` 确认 `1.5.0`。协议没变，服务也能连旧脚本 1.3.0，但写 / 读自动化需要 1.5。

</details>

## 接入 MCP 客户端

入口是 `run_server.py`，任意工作目录都能启动。`<repo>` 换成本仓库的路径。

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

同一时间只让一个 MCP 服务连这两个 loopMIDI 端口。改了 Python 代码后要重新连接 MCP 服务（Claude Code 桌面版里开一个新会话）才会生效。

用法手册装到 Claude Code：

```powershell
New-Item -ItemType Directory -Force "$HOME\.claude\skills\cubase-music" | Out-Null
Copy-Item .\skills\cubase-music\SKILL.md "$HOME\.claude\skills\cubase-music\SKILL.md"
```

## 做不到 / 要注意的

- **只支持 Windows**（窗口消息、loopMIDI、pywin32）。
- **不打开插件界面**，也进不了 Cubase 自绘的预设浏览器：音色只能选插件以参数形式暴露出来的（鼓组、风格、预设号），或者用 .vstpreset 文件。
- **通道条的压缩 / 门等模块不能用 API 加载**（只能调已经在的）；新轨道的通道条默认未激活，通道 EQ 要重开一次工程才真正发声（工具会自动处理）。
- **路由**（把发送接到已有通道、侧链）要改工程文件并重开工程；侧链开关还要在插件窗口里点一次。
- **自动化是实时播放写入的**，范围多长就要播多久。
- **同一时间只开一个工程**；有几个工程开着时，涉及快捷键的操作会拒绝执行。
- AI 听不见：所有“好不好听”的判断都基于测量；最终还是要你来听。

完整的已知限制见 [docs/ai_bridge.md](docs/ai_bridge.md#已知限制)。

## 项目结构

```
cubase_ai_bridge/        Python 服务（80 个模块，约 2.5 万行）
  server.py, tools.py      MCP 服务和 108 个工具的定义 / 分派
  client.py, protocol.py   loopMIDI SysEx 通信
  ops.py, direct.py        混音台、插件、走带（MIDI Remote / direct access）
  project.py, desktop.py   工程、轨道、对话框、窗口
  arrangement.py           读时间线（DAWproject / MIDI / 速度轨导出）
  compose.py, midiedit.py  写 MIDI、改 MIDI；counter.py, voicing.py, midiclean.py ...
  audioedit.py             音频事件处理；audiofx.py, shaping.py, motion.py, hum.py, plosive.py ...
  mixing.py, mixcheck.py   通道条、混音体检；balance.py, dynamics.py, eqcarve.py, stereo.py, depth.py ...
  analysis.py, songmap.py  响度 / 频谱、整首歌结构
midi_remote/             Cubase 里运行的 MIDI Remote 脚本（由 generate 生成）
skills/cubase-music/     给 Claude 的用法手册
docs/ai_bridge.md        工具说明、每轮实测记录、已知限制
tests/                   自测试（模拟 Cubase）和服务冒烟测试
```

## 测试

```powershell
& .\.venv\Scripts\python.exe -m tests.ai_bridge_selftest     # 模拟 Cubase，不用 MIDI 端口（约 6 分钟，超过 5 秒的测试会打印用时）
& .\.venv\Scripts\python.exe -m tests.server_smoketest       # 通过 stdio 启动服务，列出全部工具，做一次离线音频分析
node tests\ai_bridge_js_harness.js                            # 离线检查 MIDI Remote 脚本
```

每个功能除了自测试，都在真实的 Cubase 15 工程里实测过，过程和数字记在 [docs/ai_bridge.md](docs/ai_bridge.md) 的“第 N 轮实测”里。

## 许可证

MIT，见 [LICENSE](LICENSE)。
