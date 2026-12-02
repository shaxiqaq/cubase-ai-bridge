# AI 桥接连接步骤

> 本文件随仓库维护。

AI 桥接走 Cubase 官方的 MIDI Remote 接口，不依赖 Mackie Control，也不模拟键盘鼠标。
代码在独立仓库 `cubase-ai-bridge`，入口 `run_server.py`（stdio MCP 服务）。桥接脚本当前版本 1.5.0
（1.3.0 是改名前装在 `kistudio` 文件夹里的旧脚本，协议相同）。

- **Cubase 15.0.20 及以上**（本机 15.0.30）：全部功能，包括加载、删除插件和乐器（MIDI Remote API 1.3 的 Direct Access 和插件管理器）。
- **Cubase 14**：除加载、删除插件外的功能；插件参数走旧方式（会选中轨道，较慢）。
- 工程和轨道管理只在 Windows 上可用（要处理 Cubase 的窗口和对话框）。

## 一次性设置

1. loopMIDI 里有两个端口：`AIBRIDGE_TO_CUBASE`、`AIBRIDGE_FROM_CUBASE`，loopMIDI 要保持运行。
2. 脚本装在 `文档\Steinberg\Cubase\MIDI Remote\Driver Scripts\Local\cubaseaibridge\aibridge\cubaseaibridge_aibridge.js`
   （Cubase 14 和 15 共用这个目录），打开工程后自动启动。在 MIDI Remote 管理器里显示为 `CubaseAIBridge` / `AIBridge`。
3. 在 `工作室设置 → MIDI 端口设置` 里，确认两个 AIBRIDGE 端口不在 `All MIDI Inputs` 里（防止被当成演奏输入）。

## 工具（Claude / Codex 里显示为 cubase_*）

**工程与轨道**（Windows）

| 工具 | 作用 |
|---|---|
| `cubase_list_projects` | 打开的工程、桥接是否在线、当前挂着的 Cubase 对话框及其按钮 |
| `cubase_open_project` | 打开 .cpr（Cubase 没开就启动它）；默认先关掉其他工程 |
| `cubase_new_project` | 新建空工程（默认放在 `文档\Cubase Projects\<名字>`）；默认先关掉其他工程，结果的 `closed` 列出关掉了哪些 |
| `cubase_save_project` / `cubase_close_project` | 保存 / 关闭当前工程；有未保存改动时关闭要明确 `save=true/false` |
| `cubase_add_track` | 加轨：audio、instrument、midi、group、fx、folder 等，可命名、可一次加多条。FX 轨加好后是空的：Cubase「添加 FX 轨」对话框预选的效果器（默认 REVerence）会被删掉，列在 `removed_dialog_effects`，之后 `cubase_load_plugin` 装进第 1 槽｜删除需 Cubase 15 |
| `cubase_setup_song` | 一次把歌搭起来：速度和拍号；轨道（`[{name, type, instrument}]` 或名字，已有的不动）；段落从第 1 小节起首尾相接，加成带名字的循环标记（`[{name, bars}]` 或 `["Intro:4", "Verse:8"]`；中间不读编配，最后一起核对）；`reverb={from: [轨], name, plugin, level_db}` 最后做——第一条轨发送新建 FX 通道，其余的一次重开工程接过去。`dry_run=true` 只给计划 |
| `cubase_rename_track` / `cubase_duplicate_track` | 改名（中文也行；Cubase 15 直接写通道名参数，不用选中轨道）/ 复制轨道 |
| `cubase_create_bus` | 从某条轨道新建并接好一条通道：`type="fx"` 新建 FX 通道并从该轨道开一路发送（可设 `level_db`、`pre_fader`）；`type="group"` 新建编组并把该轨道的输出路由进去。可命名，`plugin` 换掉 FX 通道第 1 槽的效果器（默认是「添加 FX 轨」对话框预选的，通常 REVerence）｜Cubase 15 |
| `cubase_set_routing` | 把发送或通道输出接到**已有**的通道：`changes=[{channel, send: 1–8, to: FX/编组, on（默认 true）, level_db}]` 或 `{channel, output: true, to: 编组/FX/输出}`。API 改不了路由，所以保存工程、关闭、在工程文件里改掉目标总线的 UID、再打开；改之前把 .cpr 复制到 `%LOCALAPPDATA%\CubaseAIBridge\backups`，重开后路由不对就放回备份。需 `confirm=true`；约 10 秒 + 工程加载时间｜Cubase 15。`sidechain=<目标通道上的插槽>` 把发送接到那个插件的侧链输入（之后要在插件窗口里点一次“激活侧链”：这个开关存在插件的总线配置里，桥接改不到） |
| `cubase_remove_track` | 删除轨道，需 `confirm=true` |
| `cubase_checkpoint` | 整个工程的还原点：`action="save"`（保存工程，再把 .cpr 复制到 `<工程>\.ai_checkpoints\<名字>.cpr`）、`"list"`、`"restore"`（不保存关闭工程，放回还原点再打开；上一次保存的状态另存到 `%LOCALAPPDATA%\CubaseAIBridge\backups`；需 `confirm=true`）。之后新写的音频文件留在磁盘上，还原后的工程不再用到 |
| `cubase_project_check` | 工程体检：独奏 / 监听 / 录音待命没关、输出或发送接到“无总线”、发送开着但电平 -∞、推子高于 +6 dB 或在 -∞、插件被关掉或旁通、乐器轨没装乐器、前级增益过大、总输出推子不在 0 dB，每条都写明用哪个工具修。`deep=true` 再读编曲找空轨、导出总混查削波和响度 |
| `cubase_answer_dialog` | 按按钮文字回答 Cubase 的对话框（只在意图明确时用） |

**读工程内容**（Windows）

| 工具 | 作用 |
|---|---|
| `cubase_read_arrangement` | 读时间线：速度（含变化）、拍号（含变化）、每条音频 / 乐器 / MIDI 轨的片段（起止位置、名字、音频文件、音符数）和音符（位置、音高号、音名 C3 = 60、时值按四分音符计、力度），以及位置标记和循环标记（编号、位置）。位置按 Cubase 的"小节+节拍"格式（`5. 1. 1.  0`）。`tracks` / `from_bar` / `to_bar` 缩小范围；`notes="auto"` 时音符不超过 `max_notes`（默认 400）才列出。音频片段还给出源文件偏移、淡入淡出秒数、是否被拉伸。约 10 秒 |
| `cubase_read_tempo_map` | 只读速度轨和拍号（`File/Export Master Track`），渐变标成 `ramp`。约 2 秒 |
| `cubase_read_chords` | 读和弦轨：每个和弦事件的位置、和弦名、长度、Cubase 给它的发声音符（在临时 MIDI 轨上做 `Chords to MIDI`，读完删掉）。约 10 秒｜Cubase 15 |
| `cubase_analyze_harmony` | 分析工程里已有的音符（乐器 / MIDI 轨；按名字排除鼓轨，`exclude` 再排除）：调性（Krumhansl 模板，附第二候选）、每小节 / 半小节 / 每拍（`per`）的和弦和级数、每条轨的音域 / 每小节音数 / 最大复音数。一次编曲读取，约 10 秒 |

**写音乐内容**（Windows，Cubase 15）

| 工具 | 作用 |
|---|---|
| `cubase_write_midi` | 从第 `bar` 小节起往乐器轨或 MIDI 轨写音符：和弦进行（`"Fmaj7 Em7 \| Dm7:2 G7:2 \| %"`，默认每个和弦一小节，`:数字` 是四分音符数，`%` 重复上一个；支持 maj7、m7、7、m9、add9、sus4、m7b5、dim7、13、斜杠和弦等），声部 `voicing` = smooth（自动选转位，手不乱跳）/ root / spread（根音低八度），`style` = block / arp / arp_down / pulse；贝斯 `bass` = `"roots"`、`"root_fifth"`（跟着和弦）或 `"F1:4 E1:2 r:2"`；鼓 `drums` = `{"kick": "x...x...", "snare": "....x...", "hat": "x.x.x.x."}`（每个字符一个十六分音符，x 普通、X 重音、o 轻、g 鬼音、. 休止，GM 鼓号）；`notes` 直接给音符 `[音高, 起点, 时值, 力度]`（四分音符为单位，从起始小节算）。`swing` 50–75（`swing_unit` 16 或 8），`repeat` 重复整块，`play_chords=false` 时和弦只用来生成贝斯。目标轨不存在时 `new_track="instrument"`/`"midi"` 新建（`instrument` 顺便装乐器）。写完读回逐个核对音符（`verify`）。`dry_run=true` 只生成不写入，`file` 另存 .mid。约 15–20 秒。`controllers=[...]` 在片段里写 CC / 弯音 / 触后曲线（`cc` 编号或 mod / expression / sustain / cutoff 等名字，`pitchbend: true` + `range` 半音，`aftertouch: true`；曲线写法同自动化：points / ramp / lfo / steps，按小节位置），`sustain="chords"`（每个和弦换踏板）/ `"bar"` / `"half"` / `"1/2"` / `"hold"` 写延音踏板；读回时逐个核对控制器事件。`midi_file=<.mid>` 把外部 MIDI 文件的音符和控制器写到这里（音乐位置，文件自己的速度不影响；`midi_track` 取其中一条轨——名字或第几条；`midi_bars=[起, 止]` 取文件里的几个小节，`repeat` 按这个长度精确循环）。`bass_follow=<鼓轨>`：贝斯跟着这条轨的底鼓（MIDI 的 C1 / B0 音符，或音频的低频起音）弹和弦根音，每个音持续到下一下（最多两拍），这时和弦本身不弹。`counter_to`（旋律轨）：在 `chords` 上对着这条旋律写副旋律——每个和弦落在引导音（三音、七音）上，整条线一起选出最平滑的连接；默认在旋律下面（`counter_above=true` 在上面），不交叉、不同度、不和旋律构成小二度 / 大七度、不出平行五八度，尽量反向进行；旋律休止或长音进入下一个和弦的地方用调内音级走过去，旋律密的地方保持长音（弦乐、铜管、第二个合成器） |
| `cubase_edit_midi` | 改乐器轨 / MIDI 轨上已有的音符：起点落在 `from_bar`–`to_bar`（不给 `to_bar` 就到结尾；`pitch_low`/`pitch_high` 再按音高缩小）的音。`action="modify"` 时可以同时给：`transpose` 移调半音、`quantize` 量化（`"1/16"`、`"1/8T"` 等，`strength` 强度 %，`quantize_ends` 连结尾一起）、`velocity` 设定 / `velocity_scale` 按 % 缩放 / `velocity_add` 加减、`humanize_timing`（± tick，480 = 一拍）/ `humanize_velocity` 人性化（`seed` 固定随机，可复现）、`length`（`"legato"` 连奏或四分音符数）/ `length_scale`；`action="delete"` 删掉；`action="replace"` 删掉后写入 `new={...}`（参数同 `cubase_write_midi`）。只重写含这些音的片段（控制器数据保留，自动化不动），写完整轨读回逐个核对。`dry_run=true` 只列出改前 / 改后。约 20 秒。还有：`swing`（配合 `quantize`，50–75）；`groove_from=<轨>` 按那条轨每个网格位置的平均偏移和重音量化（`groove_bars`、`groove_velocity`）；`scale`（"A minor"、"F# dorian"、"C minor pentatonic"…，调外音吸附到最近的音阶音）+ `harmonize`（按音阶度数加声部：[3]、[-3]、[3, 5]、[6]）；`velocity_ramp {from, to}`；`arpeggiate {rate, pattern up/down/updown/random, octaves}`；`strum`（tick）+ `strum_direction`；`controllers` / `sustain` 替换范围内那几路控制器（只给它们时音符不动，比如给已有的钢琴补踏板）。`double=[12]` 叠加按半音的声部（比如高八度，力度稍轻）；`thin={keep: "beats" | "offbeats" | "every" + n, min_velocity}` 减少音符（拍上 / 拍后 / 每 n 个时刻留一个——和弦算一个 / 力度门限），做稀一点的主歌。`fit_chords`（`"Am F | C G"` 从 `from_bar` 起，或 `"chord_track"`，或 `{chords, on: "beats" | "all"}`）：把拍上的音（或全部）移到当时和弦最近的和弦音，经过音保留。`fold_range`（`["E0", "G3"]` / MIDI 号，或乐器 / 声部名 `bass`、`cello`、`violin`、`flute`、`trumpet`、`guitar`、`soprano`、`tenor` 等）：音域外的音按八度挪进来，放在最后一步，叠在同一位置的音合并。`revoice`（`smooth` / `drop2` / `drop3` / `open`，或 `{style, keep_bass（默认 true）, keep_top, range}`）：已经写好的和弦（3 个以上同时开始的音）重新排位——smooth 选彼此最近的转位（原位的柱式和弦变成平滑连接），drop2 / drop3 / open 是吉他、大乐队、铺底的展开排法；最低音（keep_top 时还有最高音）不动，力度和时值跟着声部走。`cleanup`（`true` 或 `{min_ticks 30, max_quarters}`，最先做）：同一个音高同时出现两次的去掉一个，同一个音还在响时又开始的把前一个截短，短于 min_ticks 的碎音去掉，长于 max_quarters 的截短——弹进来的或 `cubase_audio_to_midi` 转出来的 MIDI 整理干净。`velocity_compress`（1–100 %）：每个力度往平均值拉这么多（100 = 全部一样）。`nudge_ms`（−200…200）：音整体往后（负数往前）挪这么多毫秒——配合 `pitch_low` / `pitch_high` 就是把军鼓往后坐（lofi、Dilla 那种慵懒的律动）、把踩镲往前推。`ghosts`（`true` 或 `{key 38, velocity 28, density 0.6, grid "1/16", seed}`）：在这个鼓（默认军鼓）每个主击的前一个十六分、后一个十六分、后一个八分加轻声的鬼音，那里本来没有这个鼓的才加 |
| `cubase_edit_arrangement` | 编曲结构，一次作用于所有轨：`insert_bars`（`bar` 前插入 `bars` 个空小节，后面右移）、`delete_bars`（删掉 `from_bar`–`to_bar`，后面左移）、`copy_bars`（复制到第 `to` 小节；`insert=true` 默认先腾出位置，`false` 叠在原有内容上）、`move_bars`（移到原来的第 `to` 小节之前）、`add_marker`（`bar` + `name`；给 `to_bar` 就是循环标记）。插入 / 删除时标记跟着移动。复制 / 移动先在范围边界切开所有轨；跨过边界的音会被切成两个，所以会先停下并列出它们，`allow_split=true` 才执行。`tracks=[...]`（乐器 / MIDI 轨）改为只按音符复制 / 移动，什么都不切、不移位。前后各读一遍编曲，逐个核对音符、音频事件和标记；`dry_run=true` 只给计划。约 30 秒 |
| `cubase_song_form` | 用工程里已有的段落拼一首歌：`sections={"A": [9, 12], "B": [13, 16]}` 给段落的小节范围，`form` 按顺序列出段落（名字，或 `{section, name, repeat, bars: [段内第几小节, 到第几小节], drop: [这一段里静音的轨]}`），每段复制到工程结尾之后（或 `at` 起）的下一个空小节，所有轨（音符、音频、片段）一起，每段加一个带名字的循环标记（`markers=false` 不加）。先在各段边界切开；跨边界的音会停下列出，`allow_split=true` 才执行。粘贴前选中范围里最上面有内容的轨（Cubase 从选中的轨开始粘贴，否则会新建同名轨）。`drop` 的轨只把这一段的副本静音（`Edit/Unmute Events` 可恢复）。前后各读一遍，逐个核对音符、音频事件、标记和静音；`dry_run=true` 给出每段落在哪几个小节。约 20 秒 + 每次复制约 4 秒 |
| `cubase_drum_fill` | 在鼓轨（乐器 / MIDI；默认 GM 音符，`drum_notes` 可改）的段落转换处加过门：每个段落开始前一小节的最后 `beats` 拍（0.5–4）换成 `style` = `snare`（十六分渐强）/ `toms`（通鼓从高到低）/ `build`（八分转十六分渐强）/ `stop`（停空），`velocity=[起, 止]`；过门前的律动和下一小节保留，`crash=true`（默认）在新段落第一拍加镲片。`at` = 段落开始的小节，或 `"markers"`（默认，循环标记和标记，比如 `cubase_song_form` 加的）。每个过门是对两小节的一次 `cubase_edit_midi` 替换，逐个音读回；约 25 秒一个 |
| `cubase_transition_fx` | 按工程速度合成过渡音效，放到段落开始处的音频轨上（`track`，没有就新建，默认 Transitions）：`riser`（上升噪声扫频 + 升调，正好结束在第一拍）、`reverse_cymbal`（反向镲，结束在第一拍）、`impact`（第一拍上的重击）、`downlifter`（从第一拍往下扫），长 `bars`（0.25–16）小节，`gain_db`。`at` 同上。WAV 写进工程的 Audio 文件夹，每个都核对放置位置；约 5 秒一个 |
| `cubase_write_automation` | 往一条轨写自动化：实时播放 `from_bar`–`to_bar`（`to_bar` 整小节；只给 `points` 时用点的首尾当范围），打开这条轨的"写入自动化"，像推推子一样把曲线送进去（Direct Access 写的值不会被录）。`parameter`：`volume`（dB，`"-inf"` 静音）、`pan`（-100 左 … 100 右）、`mute`（0/1）、`send_level`（dB）/ `send_on` + `send` 1–8、`low_cut` / `high_cut`（Hz，滤波器没开会先打开）、`eq_gain`（dB）/ `eq_freq`（Hz）/ `eq_q` + `band` 1–4、`quick_control`（0..1）+ `index` 1–8（乐器参数靠分配给它的快速控制）、`plugin`（`insert` + `param`；0..1，`display=true` 用插件自己显示的数字）。曲线：`points` `[[位置, 值], ...]`（`interpolation="hold"` 为阶梯）、`ramp` `{from, to, shape}`（linear / ease_in / ease_out / s_curve）、`lfo` `{min, max, period "1/4", wave, phase}`（sine / triangle / square / saw_up / saw_down）、`steps` `{values, every "1/8"}`；直线按参数自己的 0..1 范围走，和 Cubase 两点之间画的线一样。`lanes=[...]` 一遍写同一条轨的几个参数。写完在每条曲线上取点读回核对（`verify`，不对就再写一遍）；`quiet=true`（默认）播放时静音主输出；`dry_run=true` 只给计划。耗时 = 范围长度 + 约 8 秒。`duck {trigger, from, to, attack, hold, release, keys, band}`：在触发轨的每个音符（乐器 / MIDI 轨）或每个起音（音频轨，`band` 低频 = 底鼓）处压下、再恢复——不用侧链的“抽吸”。`duck.mode='follow'`：值跟着触发轨的电平走——安静时是 `from`，响的时候是 `to`，中间按 dB 线性（默认响 = 触发轨的 90 分位，安静 = 低 20 dB；可给 `loud_db` / `quiet_db`），比如人声唱的时候把 Pad 压低 |
| `cubase_read_automation` | 读一条轨某个参数的自动化数值：`from_bar`–`to_bar` 每 `every`（默认 `"1/4"`，也可以 `"1 bar"`；最多 128 个位置）把光标移过去，读 Cubase 跟着自动化给出的值（读取自动化暂时打开）。参数字段和写自动化相同。每个位置约 0.15 秒 + 约 4 秒，光标放回原处 |
| `cubase_clear_automation` | 删掉一条轨的**全部**自动化（所有参数），用工程逻辑编辑器预设；列出删掉了哪些（DAWproject 导出前后对比）。Cubase 的“循环内 / 光标前后”版本实测都作用于整条轨，所以不提供按范围删（用写自动化覆盖一段）。需 `confirm=true`；约 15 秒 |
| `cubase_set_tempo_map` | 写速度轨和拍号（`File/Import Master Track`）：`tempo` 是一个数（整首一个速度）或 `[{bar 或 position, bpm, ramp}]`（`ramp=true` 从上一个点线性渐变到这里）；`signature` 是 `"3/4"` 或 `[{bar, signature}]`。`mode="replace"`（列表就是新的整条轨；没给第 1 小节就保留原值）或 `"merge"`（加进去，同位置的替换）。位置按新的拍号数小节。片段、音符、自动化跟着小节走；线性时间轨上的音频保持秒数（不拉伸）。写完读回核对；旧的速度轨留在轨道版本里，Edit/Undo 能撤回。约 5 秒 |
| `cubase_write_chords` | 往和弦轨写和弦（没有和弦轨会新建；这一段原有的和弦事件被替换），和弦写法同 `cubase_write_midi`。在临时 MIDI 轨上写音符后执行 `Chords/Make Chords`，再用 `Chords to MIDI` 读回核对；Cubase 按音符识别和弦、不保留斜线低音（C/E 读回是 C，会注明）。约 20 秒｜Cubase 15 |
| `cubase_render` | 渲染成音频（Render in Place）：整条轨，或第 `bar` 小节那个片段，渲染到新音频轨 `<名字> (R)`，原片段被 Cubase 静音。渲染方式按 Cubase 的 Render Setup（自绘窗口，改不了；默认通道设置）。耗时约等于素材长度｜Cubase 15 |
| `cubase_edit_audio` | 改一个音频事件（`track` 上 `at` 位置的那个）：`action="fade"`（`fade_in` / `fade_out` 长度如 `"1/8"`、`"1 bar"`，`remove_fades=true`；Cubase 自己的淡入淡出，读回核对）、`"split"`（`positions` 切开）、`"delete"`，或 `"process"`：按顺序处理音频后导回原位——`gain_db`、`normalize_db`（峰值）、`reverse`、`pitch`（半音，时长不变）、`speed`（磁带式变速，0.5 = 半速降八度）、`stretch`（长度倍数，音高不变）、`lowpass_hz`、`highpass_hz`、`bitcrush`（位数）、`downsample_hz`（采样保持）、`chop` `{grid: "1/8", pattern: "1 2 3 3 - r4"}`（按编号重排切片，`-` 静音，`r` 反转，`3*4` 第 3 片在自己那一格里连打 4 下——滚奏、卡顿，`3^-12` 第 3 片降八度（磁带式，截到 / 补满一格），可以组合如 `r5*2^-7`）。处理后的 WAV 写进工程的 Audio 文件夹，原有淡入淡出会重新加上；`replace=false` 放到新音频轨。切开 / 删除会核对其他轨没被动过（否则自动 Edit/Undo）。15–30 秒｜Cubase 15。处理还有 `fit_bars`（N 小节，`mode` stretch 保持音高 / speed 磁带）、`fit_bpm`（音频自己的速度 → 工程速度）、`tape_stop` / `tape_start`（如 `"1/2"`）。还有 `quantize`（网格如 `"1/16"`，或 `{grid, strength, window}`：在起音处切片、移到工程网格上，报告移动前后到网格的平均距离）、`to_key`（`"A minor"`：检测音频的调性，移到目标调，-6..+5 半音，跨大小调按关系大调算）、`tune`（`"A minor"` 或 `{scale, strength}`：单声部音准修正，每个音往最近的音阶音移，报告前后平均偏差的音分）。录音清理：`denoise`（从最安静的十分之一学噪声样本做频谱门限，要有停顿；报告噪声降了多少、响的部分变了多少）、`declick`（二阶差分里孤立的尖峰用三次样条补上，鼓的起音不算，锯齿 / 脉冲波每个周期重复的跳变也不算；前后各数一次）、`gate`（乐句之间的安静部分压下去，阈值默认取在底噪和素材之间）。生成：`harmony`（`3` = 上三度、`-3` = 下三度，或 `{interval, scale, keep_between}`：每个音移到调内相隔那么远的音上，再检测一遍结果的音高）、`double`（缓慢游移的延时做人工双轨，几音分的失谐）；这两个默认放到新轨（`replace=true` 才原地替换）。人声：`deess`（`freq` 以上的频段在冒出来时压下去：超过人声响段电平 + `threshold_db`（默认 -12）的部分，最多 `reduction_db`；报告这一段最响的 1 % 前后）、`breaths`（乐句之间 0.12–1 秒、没有音高、噪声样的换气压低 `reduction_db`，默认 10 dB，带 10 ms 淡变）。`shift_ms`：整段往后（负数往前）挪几毫秒，长度不变（相位对齐用）。音色和空间：`width`（0 单声道 … 1 不变 … 3）、`mono_bass`（Hz，默认 120：低频合成单声道）、`transient`（`{attack_db, sustain_db}`，各 -12…12）、`saturate`（`drive_db`，或 `{drive_db, type: tape | tube | hard}`，电平不变；tube 带偶次谐波）、`reverse_reverb`（秒，默认 1.5：吸进声音起点的反向混响，放到新轨、提前这么多开始）。`pitch` 也可以是 `{semitones, formant: true}`（保留共振峰，人声音色不变）；`harmony` 默认保留共振峰（`formant=false` 关掉）。`concert_pitch`（要调到的 A4，默认 440）：从频谱峰找出音频自己的调音（比如 A = 432 的采样），整体移过去。`action='split_silence'`：在每段至少 `min_silence_s`（默认 0.3 秒）的静音边缘切开（各留 `pad_s` 在静音里，乐句前的渐入、换气还在），`silence.delete=true` 再删掉静音段（相当于 Cubase 的 Detect Silence）。`quantize` 的网格可以带 `swing`（50–75：每两格的第二格往后推，和 MPC 的摇摆一样）。`quantize` 也可以是 `{to_track, band, strength, window_ms}`：对齐到另一条轨的起音（比如贝斯对齐底鼓），不对网格。`loudness`（目标 LUFS，−40…−5）：把事件的增益调到测得这个响度——几遍录音、几个采样调成一样响。`formant`（半音 −12…12）：只移共振峰、音高不变（+ 更小更亮，− 更大更暗：人声的音色）。`dehum`（`"auto"`、50 或 60）：找出交流声（50 / 60 Hz 和它的谐波，实际在哪就在哪——电网会漂到 59.9；没有基频只有奇次谐波的嗡声也算），每条线用约 1.5 Hz 宽的零相位陷波去掉，中间的音不动；报告每条线前后的突出程度。`wobble`（磁带抖动：`wow_cents`，或 `{wow_cents 15, wow_hz 0.6, flutter_cents 4, flutter_hz 8, drift 0..1}`：音高慢慢摇晃并带快速颤动，长度不变）。`pattern_gate`（`{grid: "1/16", pattern: "x-x- xx-x", depth_db: -60, fade_ms: 3}`：从事件开头按网格开关音量的节奏门，`-` 的格压低，边缘有淡变不出咔哒声）。`break_edit`（强度 0–1，或 `{grid: "1/16", intensity: 0.5, seed, keep_downbeats}`）：碎核式地剪一段 break——切片换成别的小节同一位置的（律动不散）或本小节的别的片、反转、变调、留空，每两小节结尾一个越打越密的军鼓滚奏；默认保留每小节的强拍；同一个种子结果相同；生成的切片图案会报告出来，可以拿去用 `chop` 手改。`deplosive`（`true`、`cut_hz`，或 `{cut_hz 120, sensitivity 0.5..3}`：近讲人声里 p / b 的喷麦——150 Hz 以下 10–150 ms 的冲击，比人声自己的低频高很多——只在它那一段做高通，其余不动；报告每个喷麦的时间和低频降了多少）。`autopan`（一个周期的音符时值 `"1/4"` … `"2 bars"`，或 `{rate, depth 0..1（0.6）, shape sine / triangle, phase_deg}`：跟着歌曲速度左右来回的等功率声像） |
| `cubase_edit_event` | 任何轨上 `at` 位置的片段 / 事件：`mute` / `unmute`、`duplicate`（`count` 个副本紧接其后，像 Edit/Duplicate）、`move`（移到 `to`）。从导出读回核对，并比较其他轨前后有没有被动（动了就 Edit/Undo）。约 20 秒 |
| `cubase_audio_to_midi` | 从一个音频事件里读出音符：`mode="melody"`（单声部，YIN 基频跟踪：位置、音高、时值、力度；`quantize` 吸附）或 `"chords"`（每小节 / 半小节的和弦、匹配度、级数），以及调性（按识别出的音符 / 和弦音算），或 `"drums"`（鼓 loop 的底鼓 / 军鼓 / 踩镲和力度，按每个起音的能量在哪个频段上升来分：150 Hz 以下 / 150 Hz–4 kHz / 9 kHz 以上；默认 GM 音符 C1 / D1 / F#1，`drum_notes` 可改）。`write_to=<轨>` 写过去（`new_track` + `instrument` 新建；走 `cubase_write_midi`，读回核对）。只读 WAV；约 15 秒 |
| `cubase_drum_loop` | 用单发采样拼鼓 loop（不用鼓插件），导到音频轨（没有就新建）：`pattern` 写法同 `cubase_write_midi` 的鼓，`kit={鼓: 文件或关键词}`（没给的鼓件在采样索引里按完整词挑：kick / snare / hat / open_hat / clap / rim…，文件夹名就是鼓件名的优先，反转 / fx / loop 的排后），`repeat`、`swing`、`humanize_ms` / `humanize_velocity`、`gain_db`。每一击按速度轨定位；WAV 写进工程 Audio 文件夹，结果里列出用了哪些采样。约 15 秒 |

**混音快照**（Windows，Cubase 15）

| 工具 | 作用 |
|---|---|
| `cubase_snapshot_save` | 把当前混音存成命名快照 `<工程>\.ai_snapshots\<名字>.json`：混音器对象树里的**所有**通道（不受 64 条限制）的音量、静音、独奏、声像、前置滤波、通道条模块、发送（目标、开关、电平、推子前）、每个插槽和乐器插件的名字、UID 和全部参数（值 + 显示）。同名快照要 `overwrite=true` 才替换 |
| `cubase_snapshot_list` | 列出本工程的快照 |
| `cubase_snapshot_diff` | 比较两个快照，或快照和当前混音（不给 `b`）：改了哪些参数（通道、位置、参数名、从、到），以及增删或换掉的通道 / 插件 |
| `cubase_snapshot_restore` | 按参数 tag 把快照里的原始值写回去，只写不同的。不改路由、名字、选中状态，不打开编辑器，也不加载或替换插件（插件 UID 不同的插槽列在 `skipped`）。不带 `confirm=true` 只列出会改什么 |

**导入、导出与分析**（Windows）

| 工具 | 作用 |
|---|---|
| `cubase_import_audio` | 把音频文件导入到指定轨道的指定位置（`position` 写小节号，或照 `cubase_get_transport` 的格式写时间）；自动回答文件选择框、导入选项、"素材池里已有此文件"（选"重新使用"）。结果里的 `event_end` 是从导入点往后的第一个事件边界，用来证明事件确实落在那里 |
| `cubase_import_midi` | 导入 MIDI 文件到当前工程（"创建新工程？"自动选"否"），文件里的轨道变成新 MIDI 轨，按文件自身时间放（文件开头 = 第 1 小节）；`name` 给唯一的新轨改名（放到指定轨的指定小节用 `cubase_write_midi midi_file=...`） |
| `cubase_export_midi` | 导出 MIDI 文件：用 Cubase 自己的 MIDI 导出（发声的音符、控制器、速度轨——渐变变成阶梯——和拍号），再按 `tracks`（默认所有 MIDI / 乐器轨）和 `start`–`end` 小节裁剪、移到从 0 开始（开始之前设定的控制器、速度、拍号值带到开头），写完逐个音符读回核对。约 3 秒 |
| `cubase_deliver` | 一次生成交付文件夹（默认 `<工程>\Deliver\<时间>`）：`master_lufs`（可选）先把总输出做到这个响度（真峰值不超过 `ceiling_dbtp`），然后导出混音 WAV、`stems=true` 分轨（`stems\`，导出时旁通总输出上的插件，之后还原）、`midi=true` MIDI 文件，都按 `start`–`end`（默认整首），再写 `summary.json` 和中文 `说明.md`：速度、拍号、调性、每小节和弦、时长、响度 / 真峰值 / LRA、曲式和段落、文件清单。逐个检查文件在不在。一两分钟 |
| `cubase_export_mixdown` | 导出总混：`start`/`end` 设定左右定位器（不给就用现有定位器），`name` 文件名，文件在 `<工程>\Mixdown`，给 `folder` 就移过去；同名文件默认"创建唯一文件名称"，`overwrite=true` 才覆盖；`analyze=true` 顺带分析。格式用导出窗口里现有的设置 |
| `cubase_mix_check` | 混音体检：把 `start`–`end`（小节号或时间，默认用循环定位器）导出到 `<工程>\.ai_mixchecks\audio` 并测量（LUFS、真峰值、PLR、LRA、峰均比、短期响度分布、各频段宽度、1/3 倍频程平衡）。`reference` 给一个参考 WAV：按响度对齐后比较音色平衡、动态、宽度，列出最主要的差异（`main_differences`，频段按“相对其余频谱”计）。每次体检存一份 JSON，下一次自动报告变化（`vs_previous`）。`snapshot` 顺带存一个混音快照。`stems="all"` 或轨道列表：逐条独奏导出、测量，找出两条轨在同一频段“都很强、电平又接近”的掩蔽范围；独奏状态会还原，分轨文件默认删掉（`keep_stems`） |
| `cubase_energy_map` | 整首歌怎么走：把 `start`–`end`（默认整个工程）导出一次，每小节的响度（K 加权，LUFS 刻度）、亮度（频谱质心）、宽度（侧比中，dB）、低频占比（120 Hz 以下）、在发声的轨数和起音数；每段（循环标记，比如 `cubase_song_form` 加的；没有就用标记，再没有就每 8 小节；也可 `sections={名字: [起, 止]}` / `bars_per_section`）取平均，和上一段比较，标出耳朵会停下的地方：“没起来”（不到 1 LU 且轨数、亮度没增加）、掉 4 LU 以上、跳 6 LU 以上；另给最响 / 最轻的段和动态跨度。约 15 秒 + 导出 |
| `cubase_analyze_song` | 分析一首歌（WAV，不需要 Cubase）——拿来照着编的参考曲：速度（或给 `bpm`）、小节网格（拍子相位、第一拍、第 1 小节前的弱起）、段落（音乐变化处，至少 4 小节；回来的段落用同一个字母——同字母 = 和声、音色、电平都一样，A' = A 的和声换了编制或电平）、每段的长度、响度（及相对全曲）、能量排名、亮度、低频、每小节起音数；调性；一行曲式（`A A' B A' B A`）。主歌 / 副歌这类名字留给你判断（反复出现的最响字母通常是副歌）。`project=true` 改为分析本工程的混音（`start`–`end` 导出一次，按工程自己的网格，段落用工程小节号）。`chords=true` 再给每小节的和弦和每段的和弦进行（`Am F C G`；只用频谱的谐波部分——中值滤波分离出鼓——所以鼓不会加进杂音） |
| `cubase_compare_song` | 本曲对参考曲（WAV）：两边都按 `cubase_analyze_song` 分析（本工程导出一次），然后逐项比：曲式和段长、各段响度跨度、主段（反复出现的最响字母）比前一段抬多少、亮度变化、主段第一次出现的时间、整体响度、速度、调性，写出值得动手的差异。`reference_bpm` 给参考曲速度 |
| `cubase_export_stems` | 分轨导出：每条轨（`tracks="all"` 为音频 / 乐器 / 编组轨，或列表）独奏后导出同一段（`start`–`end`，默认循环定位器）到一个文件夹（`<工程>\Stems\<时间>` 或 `folder`），文件按轨名命名；`mix=true` 加一份总混；`analyze=true` 测每条的响度和真峰值。独奏时发往 FX 的效果声跟着（湿分轨）。独奏状态会还原 |
| `cubase_master_loudness` | 按响度目标做母带：总输出上的限制器（已有的，或把 Brickwall Limiter 装进空槽；门限 = 上限 - 0.3 dB，打开真峰值检测），导出 - 测量 - 按实测斜率调总输出前级增益，直到综合响度在 `tolerance` 内（默认 -14 LUFS）且真峰值不超过 `ceiling_dbtp`（默认 -1）。报告每一轮和限制量（超过 6 dB 提醒），最后一次导出就是母带文件 |
| `cubase_list_sounds` | 列出插件以参数形式提供的音色选择（名字像 Kit / Style / Preset / Program / Patch / Bank 的离散参数）和全部选项、当前值，例如 UJAM Beatmakers 的 Kit（10 种）和 Style（20 种）。用 `cubase_set_plugin_param(param=..., display=<选项>)` 设置，选项名写一部分也行。只在自己窗口里提供预设的插件（Surge XT、EZkeys、XO、FabFilter……）会报告"没有"：桥接从不打开插件窗口（.vstpreset 文件用下面的预设工具） |
| `cubase_list_presets` | 列出某个插槽（插入槽号 / 名字，或 `"instrument"`）里那个插件的 .vstpreset：在 文档 / AppData / ProgramData 的 `VST3 Presets` 里按文件头的插件类 ID 匹配，`words` 按名字筛选。插件自己格式的预设和 Steinberg 的 .vstsound 内容包列不出来 |
| `cubase_save_preset` | 把插槽里插件的当前状态存成 .vstpreset（取自 DAWproject 导出，不保存工程），放在 `文档\VST3 Presets\<厂商>\<插件>`，Cubase 的预设浏览器也能找到 |
| `cubase_load_preset` | 把 .vstpreset（路径，或 `cubase_list_presets` 里的名字）加载进插槽里的插件：必须是同一个插件（类 ID），而且状态长度和插件当前状态相同（参数固定的插件，如 FabFilter Twin 3 都是 5176 字节；长度会变的插件直接拒绝，什么都不改）。保存、关闭、改工程文件、重开（有备份，失败放回），再逐字节核对插件状态。需 `confirm=true`；约 10 秒 + 工程加载时间｜Cubase 15 |
| `cubase_index_samples` | 分析文件夹里的 WAV / AIFF（不需要 Cubase）：速度（整拍剪好的 loop 会对齐到精确值）、调性（或单音的音高，例如 808 的根音）、loop / 单发 / 持续音、时长、响度 LUFS、明暗（频谱质心）、低频占比。结果存在 `%LOCALAPPDATA%\CubaseAIBridge\samples.json`，没变的文件不再分析；`max_seconds` 限制一次的时间（再调一次接着做） |
| `cubase_find_samples` | 在采样索引里找：`bpm`（± `bpm_tolerance`，默认也算半速 / 倍速）、`key`（`"A minor"`、`"Am"`、`"F#"`，默认也算关系大小调）、`kind`、`min_s`/`max_s`、`brightness`（dark / bright，相对整个索引）、`words`（路径里都要有）、`folder`。按匹配程度排序；用 `cubase_import_audio` 导入。`like=<WAV / AIFF 路径>`：找听起来最像它的（50 Hz–10 kHz 的频段电平加起音 / 衰减包络；其他条件先缩小范围；每个文件第一次比较时测一次音色，存进索引） |
| `cubase_analyze_audio` | 分析 WAV（不需要 Cubase）：综合响度 LUFS（ITU-R BS.1770-4 / EBU R128）、瞬时/短期最大值、响度范围 LRA、采样峰值、真峰值 dBTP（4 倍过采样，±0.1 dB）、RMS、峰均比、直流偏移、削波采样数、立体声相关性和侧/中比、各频段能量占比、到常见目标（-14/-16/-23 LUFS）需要的增益；`musical=true`（默认）再给速度（附半速 / 倍速备选、`pulse` 节拍强度，太弱就不给）、文件正好是整小节时的 loop 长度和精确速度、调性（`tonal` 和声强度，太弱就不给） |

**混音与插件**

| 工具 | 作用 |
|---|---|
| `cubase_bridge_status` | 连接状态、脚本版本 |
| `cubase_list_channels` | 通道（最多 64 条）+ 输出通道：完整轨名、类型（Cubase 15）、音量、声像、静音、独奏、录音待命、监听、选中。64 个位置都用满时，`beyond_bank` 列出其余通道的名字和类型（来自混音器对象树）。Cubase 不发名字的通道（MIDI 导入新建的轨）也能列出名字 |
| `cubase_set_channel` | 按轨名（中文也行）、位置或 `master` 设置音量（dB 精确到约 0.05）、声像、静音、独奏、录音待命、监听、选中 |
| `cubase_get_meters` | 电平表快照（播放时有意义） |
| `cubase_list_plugins` | 搜索已安装插件（名字、厂商、分类；本机约 420 个效果器）｜Cubase 15 |
| `cubase_load_plugin` | 把插件装进插槽（默认第一个空槽），或用 `slot="instrument"` 给乐器轨装乐器；替换已有插件需 `replace=true`｜Cubase 15 |
| `cubase_remove_plugin` | 删除插槽里的插件或乐器，需 `confirm=true`；不会弹"放弃/保持"框｜Cubase 15 |
| `cubase_list_inserts` | 16 个插槽里的插件、厂商、开关、旁通，以及乐器轨的乐器 |
| `cubase_get_plugin_params` | 插件参数名、当前值、显示文字；`query` 按名字筛选（乐器常有几千个参数） |
| `cubase_set_plugin_param` | 按参数名或序号设置：0–1 原值、显示数值（如 -4.5 dB、800 Hz、25 %）或文字（如 Peak） |
| `cubase_set_insert_state` | 插件开关、旁通 |
| `cubase_get_channel_strip` | 一条通道的通道条：前置滤波（低切/高切的开关、频率、斜率，前级增益，反相）、通道 EQ 4 段（开关、类型、增益、频率、Q）、通道条模块（6 个槽里装了什么、开关、旁通）、发送（目标、开关、电平、推子前）和输出路由｜Cubase 15 |
| `cubase_set_channel_filter` | 前置滤波：`low_cut`=高通（切低频，"低切/高通"），`high_cut`=低通（切高频，"高切/低通"）；`*_hz` 频率、`*_slope` 6/12/24/36/48 dB/oct。给了频率或斜率就自动打开该滤波器｜Cubase 15；`pre_gain_db` 设前级增益（插件之前：增益分级）。`phase_invert` 翻转极性 |
| `cubase_set_channel_eq` | 通道 EQ 某一段（1–4）：`gain_db`、`freq_hz`、`q`、`type`（如 Parametric II、Low Shelf II；写错会列出可选值）、`on`。改了参数自动打开该段｜Cubase 15 |
| `cubase_match_eq` | 按参考曲匹配 EQ：把总输出（`channel="master"`，默认）或某条独奏轨的 `start`–`end` 和参考 WAV 按响度对齐，在 1/3 倍频程上比较，平滑后取差值的 `amount`（默认 0.7，部分匹配保留自己的特点；增益不超过 `max_gain_db`），用通道 EQ 的四段（低架、峰值、高架）拟合，写入，再导出一次，按 EQ 实际起的作用修正增益（`passes=2`）。报告前后的音色误差（各频段差值的加权 RMS，dB）和各频区差值，以及原来的 EQ 设置。EQ 已在用时要 `replace=true`；`dry_run=true` 只测量和拟合。导出两三次 |
| `cubase_unmask` | 给互相掩蔽的轨让位置：每条轨（默认所有音频 / 乐器 / 编组轨）独奏导出 `start`–`end`，按 1/3 倍频程测；每对掩蔽的轨里让一条让开——`priority` 里靠后的，没有就人声 / lead 不让，再没有就这段对它不那么要紧的那条——在空闲的通道 EQ 频段上切这一段（按宽度 2–4.5 dB，最多 `max_cut_db`；相接的切口合并，每轨最多两个；用着的频段不动）。`pan=true` 再把两条都在中间、又都不是中置声部（底鼓、贝斯、军鼓、人声、lead、主要在 160 Hz 以下）的掩蔽对分开（±`spread`）。切过的轨再导出一次：每段实测降了多少、EQ 模型预测降多少，还剩哪些掩蔽。`dry_run=true` 只测和规划 |
| `cubase_tame_resonances` | 找出并压掉轨上固定的共振（人声 3 kHz 的尖、吉他的啸）：独奏导出，看频谱包络——音符泛音之间的“地板”，共振会抬高它、泛音不会——上比周围 1.5 个倍频程的中位数高 `min_excess_db` 以上、至少 0.08 倍频程宽、在 500 Hz–10 kHz、在至少 3/4 的响段里都在的峰。每轨最多 `max_bands` 个，每个切掉超出量的 1.5 倍（最多 `max_cut_db`），Parametric II、Q 按峰宽，放在空闲 EQ 频段；再导出一次，在每个频率上重测超出量（降 2 dB 以上算通过）。干净的合成器音（没有地板）和低中频（基频太密）不判断。`dry_run=true` 只找 |
| `cubase_compress` | 按测量设压缩器：独奏导出这条轨，量 10 ms 电平里响的时刻（95 分位），在空闲插入槽（或已有的那个）放 Steinberg Compressor，阈值放在让这些时刻按比率压下 `target_gr_db` 的位置；`style` 给比率 / 起音 / 释放 / 检测方式（vocal 3:1 5/80 ms、drums 4:1 10/60 ms 峰值、bass 4:1 15/120 ms、bus 2:1 30/150 ms、gentle 2:1），也可单独覆盖。再导出量实际压了多少，差的按差值挪阈值再导一次（最多三次），最后把压掉的响度用 MakeUp 补回来。`dry_run=true` 只测和规划 |
| `cubase_align_phase` | 收同一个声源的几条轨（底鼓里外、军鼓上下、DI 和箱头、吉他两支话筒）对齐到 `reference`：各自独奏导出，在 ±`max_ms` 内找互相关最大的位置和正负号——晚了多少采样、极性是否反了；把范围内的音频事件挪回来（处理音频，长度不变），极性反了就在前置滤波上翻转。再导出：剩下的延迟、相关系数、两轨相加的低频（250 Hz 以下）前后。相关低于 0.3 的不动（不是同一个声源）。`dry_run=true` 只测 |
| `cubase_follow_tempo` | 让工程跟着不按节拍器录的演奏走：跟踪这条轨音频事件（第一个，或 `at` 处）的拍子（估计不准时给 `bpm`；估计值折到 70–140），按底鼓定第一拍（或 `downbeat` = 第一小节的第几拍，从 0 数），写速度轨让每条小节线（`resolution='beat'`：每拍）落在演奏的小节线上；再把事件挪到它的第一个强拍正好落在小节线上（之前的小节用第一小节的速度）。读回：每拍到网格的距离（平均 / 最大 ms）。之后写的 MIDI 就跟演奏对齐。速度轨整条替换（Edit/Undo）。`dry_run=true` 只分析。也可以是 MIDI / 乐器轨：不按节拍器弹进来的演奏，从音符起点跟踪拍子（低音、力度定第一拍），写速度轨后每个音按弹的时间（秒）挪到新网格上，用 edit_midi 的替换写回；控制器事件（踏板、弯音）留在原来的小节位置 |
| `cubase_drum_replace` | 用采样替换或加厚录好的鼓：找出音频鼓轨（第一个事件，或 `at` 处）的底鼓 / 军鼓 / 踩镲，每种鼓用一个单发采样重新打一遍，放到新轨（“<轨> Kick” …）：`kit={kick: 文件, …}`，或者从采样库里挑——`match='similar'`（默认：在名字带这种鼓的文件里，找和录音里最响那一下最像的）或 `'name'`。每一下的力度跟着原来的强弱；每一下在 ±6 ms 内挪到采样起音和录音在这种鼓的频段里最吻合的位置，叠在一起时互相加强而不是抵消。压低原轨就是替换，保留就是加厚。`dry_run=true` 只找打击和采样 |
| `cubase_comp_takes` | 拼接多遍录音：几条音频轨各有同一段的一遍（各自第一个事件，按时间对齐），按任何一遍有声音的地方切成乐句（切点在空隙中间），每句在每一遍里打分——偏离 `scale`（不给就是最近的半音）的平均音分、削波每 1 % 加 100、比最响那遍低 15 dB 以上算缺唱——每句取最好的一遍，在空隙处 20 ms 交叉淡化拼成一条新轨（“<第一遍> Comp”，或 `name`）。返回每句的小节位置、选了哪遍、各遍得分，以及拼接结果和每一遍的平均分。`mute_takes=true` 静音原来的几条。`dry_run=true` 只打分 |
| `cubase_mono_check` | 单声道兼容：导出 `start`–`end` 的混音，按 1/3 倍频程比较单声道叠加（(L+R)/2）和两个声道的平均——0 dB 没损失，−3 dB 是宽的不相关声音（混响，正常），再低就是在抵消。损失超过 4.5 dB 的频段列出来，加整体损失和相关系数。`stems=true`（或轨名）再逐轨独奏导出，找出是哪条轨，并给出修法（低频用 `mono_bass`，太宽的高频用 `width`，整条抵消查极性 / `cubase_align_phase`）。除了导出不改工程 |
| `cubase_export_loop` | 把第 `start`–`end`-1 小节导出成无缝 loop：混音（或独奏 `track`）多导 `tail_bars` 小节，把尾巴（越过结尾的混响、延时）叠回开头，播放循环时没有咔哒、没有空，和这几小节重复时一样；24 位 WAV 带循环点（smpl 块，采样器直接按它循环），文件名带速度和小节数，放在 <工程>/Loops 或 `folder`。量接缝；尾巴里变响了（歌在 loop 之后还在继续）会提示——这时用 `tail_bars=0`，或挑歌曲结尾的小节 |
| `cubase_check_harmony` | 检查写好的声部有没有和声问题，在乐器 / MIDI 轨上逐拍看（名字像鼓的轨不算，除非点名）：碰撞——两个声部差半音（小二度 / 大七度 / 小九度），其中一个这一拍刚起、两个都至少八分音符长，第 1 拍和小节中间算“强”；低音声部的音不在上面声部组成的和弦里；调外音（`key`，或按音符估计的调）；`parallels=true` 再查低音和最高声部之间的平行五度 / 八度。位置按小节+拍。另外报告低音区的音程限制（`low_intervals`）：相邻两个音太近又太低（大三度的下面那个音低于 B♭2、小三度低于 C3、五度低于 B♭1……编曲的音程下限表）——低频发浑；只是提醒，不影响 clean |
| `cubase_chords_from_audio` | 把录音的和弦写进和弦轨：一条音频轨（吉他、钢琴、整首混音）独奏导出 `from_bar`–`to_bar`（默认它的事件范围），每小节按频谱的谐波部分认和弦（鼓滤掉），认不出的小节沿用前一个，和弦轨不认的名字简化（Fadd9 → F），再写进和弦轨。返回每小节的和弦和进行。`write=false` / `dry_run=true` 只认不写 |
| `cubase_sync_delay` | 让延时（或混响的预延迟）跟歌曲速度对上：`note` = `'1/8.'`（附点）、`'1/4'`、`'1/8T'`（三连音）……设在这条轨的延时 / 混响插入上（第一个，或按槽位 / 名字指定 `insert`）——插件自己有速度同步的就用它（Steinberg StereoDelay / PingPongDelay / MonoDelay、ValhallaDelay），没有就按工程速度换成毫秒写到延时时间 / 预延迟参数上；`right_note` 给第二路（右）延时；`feedback_pct` / `mix_pct` 一起设。每个值读回 |
| `cubase_clean_lows` | 清理低频：每条不是低频声部的轨（按名字跳过 kick / bass / sub / 808；最低音低于 70 Hz 的也算低频声部）单独导出，前置滤波的低切设到这条轨演奏的最低音（最低的突出频谱峰，50 / 60 Hz 交流声不算）× 0.8；没有明显音高的轨（镲、噪声）按 `keep_pct`（0.5 %）能量分位，40–400 Hz、24 dB/oct。再导出一次核对：切点以下的能量、两倍切点以上的电平前后对比。`dry_run=true` 只测不改 |
| `cubase_gain_match` | 插件电平匹配：这条轨单独导出，`insert` 旁通一次、打开一次，量响度差（LUFS），把插件自己的输出 / 增益参数（Output、Gain、MakeUp、Level、Volume、Trim… 单位 dB）反向挪这么多，再导出核对（0.5 dB 以内）——开关插件对比的是音色而不是响度。`apply=false` 只测；没有输出参数的插件只报差值 |
| `cubase_master_qc` | 母带交付质检：导出 start..end（或检查 `file` 给的 WAV），逐项 pass / warn / fail：格式（44.1 kHz 以上、24-bit 或浮点）、削波和真峰值（−1 dBTP）、直流偏移、掉音（音乐中间 30 ms 以上的数字静音）、咔哒声、单声道兼容、各平台响度（Spotify / YouTube / Amazon / Tidal −14、Apple Music −16：各会调低多少）、动态（PLR 低于 6 dB 是压扁了），最后给总评。只读（除了导出） |
| `cubase_project_report` | 把工程写成一份 Markdown 说明（默认放工程文件夹，或 `path`）：速度和拍号（及变化）、段落（循环标记）、和弦轨（`chords=true`，约 10 秒）、每条轨（类型、事件数和所在小节、推子、声像、静音 / 独奏、插入效果器及关闭 / 旁通、发送、用到的通道 EQ 段、低切 / 高切）、输出通道；`mix=true` 再加上 start..end 的响度、真峰值和频段分布。交给混音师、合作者，或者下次接着做的时候看。只写这个文件 |
| `cubase_export_chops` | 把一个音频事件（`track` 上第一个，或 `at` 位置的那个）按静音切成一句句 / 一下下，每段写成单独的 WAV，放到工程的 Chops 文件夹（或 `folder`）：从起音前 5 ms 到声音结束后 20 ms，5 ms 淡变，文件名带编号和主音（Cubase 的叫法，C3 = 中央 C）：`Vox_chop_03_A2.wav`。给采样器用：人声切片、从鼓录音里取单发。`min_silence_s`（0.25）是分段的静音长度，`threshold_db` 是静音电平（默认取在底噪和素材之间），`min_len_s`（0.12）以下的碎片不要。返回每段在歌里的小节位置、长度和音名。工程不改 |
| `cubase_spread_pan` | 自动声像布局：每条轨单独导出一次；底鼓、军鼓、贝斯、808、主唱（按名字）和能量偏低的轨、本来就是立体声的轨（相关小于 0.9，偏声像会把它变窄）留在中间；成对的轨（Gtr L / R、Keys 1 / 2、BV + BV Dbl）左右对称放到 width × 100；其余的按响度从大到小，放到当前能量少的一边，越亮越往外（踩镲、沙锤、打击乐最外）。默认只动还在中间的轨（`overwrite=true` 全部重放），编组通道不动。读回声像，报告左右能量平衡前后对比；`dry_run=true` 只给方案 |
| `cubase_modulate` | 转调：从 `from_bar`（到 `to_bar`，或到结尾）整体移 `semitones`（−12…12）——最后一遍副歌升一个全音。MIDI / 乐器轨的音移调（鼓轨按名字或 10 通道跳过）；音频事件保留共振峰变调，跨进 from_bar（或超过 to_bar）的事件先在那里切开（`audio=false` 只动 MIDI；名字像鼓的音频轨跳过）；和弦轨上从 from_bar 开始的和弦改名后写回。`tracks` 限定范围；每一块各自核对，一条轨失败不影响其他轨；`dry_run=true` 只列出会动什么。每个音频事件约 20 秒 |
| `cubase_timing_check` | 节奏有多紧：每条轨在 start..end 里的起音（音频的起音、MIDI 的音符开头）对网格——带符号的平均（+ 是晚：坐在拍子后面的演奏）、中位距离、10 ms 以内的比例、离散程度，正拍和反拍分开算（反拍整齐地晚、正拍准时就是摇摆，报告摇摆百分比，不算毛病）；对参考轨（默认按名字找底鼓，或 `reference`）——一起落下的那些起音的平均偏移（贝斯比底鼓晚 18 ms、两把吉他打架）。每条轨给结论（紧 / 松 / 偏前 / 偏后 / 摇摆）和修正用的编辑（对网格或对参考轨量化）。只读 |
| `cubase_name_tracks` | 按内容给轨道起名：还叫 “Audio 01”“音频 02”“MIDI 03” 这类默认名字的轨（或 `tracks` 指定，`overwrite=true` 全部）——音频按声音：打下去很快衰减的是鼓（有低有高 Drums、低频 Kick、高频 Hats、无音高的中频 Snare、其余 Perc），噪声 FX，能量落在一个音高的泛音上的单声部（低 Bass、有颤音 Vocal、其余 Lead），和弦（起音慢或少 Pad、其余 Keys）；MIDI 按音符（10 通道 Drums、低单线 Bass、长音和弦 Pad、和弦 Chords、单线 Melody）。重名的加编号；每行说明理由；`dry_run=true` 只给方案 |
| `cubase_reverb_depth` | 用一个混响排出前后层次：每条音频 / 乐器轨（或 `tracks`）按所在的层发送——干（底鼓、贝斯、sub、808：不发）、前（主唱、军鼓、踩镲：−24 dB）、中（其余：−16 dB）、后（Pad、弦乐、合唱、氛围、音效：−9 dB）；`layers` {轨: dry / front / middle / back}、`levels` {层: dB} 可改。混响用已经挂着混响插件的 FX 通道（或 `reverb` 指定），没有就新建 “Reverb”（`plugin`，或 Cubase 默认的）。已有的发送改电平，没有的一次接好（改工程文件、保存重开）。混响的预延迟按歌曲速度设成 `predelay`（默认 1/64）。每个发送读回；`dry_run=true` 只给方案 |
| `cubase_find_loop` | 找最适合循环的那几小节：整首混音（或一条轨单独）在 start..end（默认整首）里按小节切开，每个起点和长度（`bars`，默认 1、2、4、8 小节）打分——重复（和后面同样长的几小节像：是律动不是过渡）、接缝（结尾像起点前面那一拍，或者后面那小节像起点）、稳定（中间没有推进或回落）、存在感（和最响的小节比），从乐句开头起的稍微优先。给出最好的 `top`（3）个、彼此是不同的音乐；`export=true` 用 `cubase_export_loop` 把最好的导出 |
| `cubase_click_track` | 按工程的速度轨和拍号（变速、渐变、跟随演奏写出的速度轨都算）渲染一条节拍器音轨：每小节第一拍 1500 Hz、其余 1000 Hz（`accent_db`），`from_bar`–`to_bar`（默认到最后一个事件），放到新音轨（默认 “Click”）。给别人跟着录的分轨，或者听跟随出来的速度对不对 |
| `cubase_batch` | 一次按顺序执行多个 cubase_* 调用：`steps=[{tool, args}]`。默认遇到第一个失败就停（`stop_on_error=false` 全部执行）；返回每一步的 ok / verified / 错误和结果（`brief=true` 不带结果）。适合不需要读前一步结果的一串操作（设几条通道、写几个声部）。不能嵌套 |
| `cubase_gain_stage` | 增益分级：每条轨独奏导出（推子 0 dB、插件旁通、发送和自动化读取关掉，之后都还原），测进入插件的电平，把输入增益调到 `target`（`measure="rms"` 默认 -18 dBFS，只算在演奏的段落；或 `"peak"`、`"lufs"`）。`keep_balance`（默认）把推子反向移动保持混音不变；开着自动化读取的轨不动推子，结果里给出音量自动化要移多少。`dry_run=true` 只测量。每条轨导出一次 |
| `cubase_balance` | 按响度目标推推子：`targets={轨: LUFS}`（比如 `{"Kick": -14, "Bass": -16, "Pad": -24}`——按 LU 规划平衡，工具负责做到）。每条轨独奏导出（总输出的插件旁通，避免限制器让测量变成非线性），测综合响度，推子按差值移动，再测一次（`passes=2`：修正一次）。开着音量自动化读取的轨不动，给出自动化要移多少；推子要超过 +6 dB 时提示改输入增益。`dry_run=true` 只测量 |
| `cubase_ride_volume` | 像工程师推推子那样跟电平（人声 rider）：这条轨在 `start`–`end` 独奏导出（插件保留，发送和自动化读取关掉），每 `step` 小节测一次响度（400 ms 窗），按 `target_lufs`（默认：在演奏段落的中位数）在当前推子上写音量自动化——±`max_db` 以内、休止处保持、平滑；再带着自动化导出一次，报告电平离散度缩小了多少。实时写入（范围多长就播多久）；`dry_run=true` 只测量和规划 |
| `cubase_fx_chain` | 效果器链：`action="save"`（把一条通道的插入效果器连同所有参数值存成模板，`instrument=true` 连乐器、`strip=true` 连前置滤波和通道条）、`"apply"`（按模板装到另一条通道的空槽，逐个写参数并读回；`replace=true` 先清空插入槽）、`"copy"`（`from_channel` 直接复制到 `channel`）、`"list"`。模板在 `%LOCALAPPDATA%\CubaseAIBridge\chains`。插件自己保存在参数之外的内容（采样器载入的文件、内部程序）不在模板里 |
| `cubase_set_strip_module` | 通道条里**已加载**的模块（gate/compressor/eq/tools/saturation/limiter，或 门/压缩/均衡/饱和/限制，或槽号 1–6）：开关、旁通、参数（`params={"Threshold": -20}`）｜Cubase 15 |
| `cubase_set_send` | 已有发送（槽号 1–8 或目标名）：`level_db`（≤ -120 为 -∞，给电平会自动打开发送）、`on`、`pre_fader`；改发送目标用 `cubase_set_routing`｜Cubase 15 |
| `cubase_direct_access` | 底层对象树访问（专用工具没覆盖的部分）；不要写路由参数（通道输出、发送目标的值是总线 UID，只读；用 `cubase_set_routing`）｜Cubase 15 |
| `cubase_get_transport` / `cubase_set_transport` | 播放/停止/循环/节拍器/速度/位置；录音需要显式确认 |
| `cubase_search_commands` / `cubase_run_command` | 按名字执行 Cubase 快捷键命令（1592 条）；关闭、删除、保存类命令需要确认 |

## 重要：同一时间只开一个工程

Cubase 把**快捷键命令**（加轨、删轨、保存……）发给**前台窗口**的工程，把**桥接**（轨道列表、选中、调参）连到**激活**的工程。
同时开着几个工程时两者可能不同，命令会落到另一个工程上。所以：

- 打开、新建工程默认先关掉其他工程（`close_others`）。别的工程有未保存改动时整个操作会停下，什么都不打开，
  需要明确 `others="save"` 或 `others="discard"`（先问用户）。Cubase 有时刚打开工程就把它标成"已修改"。
- 有多个工程开着时，加轨、删轨、改名、保存、关闭和 `cubase_run_command` 会拒绝执行。
- 关掉激活的工程后，剩下的工程不会自动激活（桥接离线）；用 `cubase_open_project` 重新打开即可。

## Cubase 15 实测结果（2026-11-30）

- 加载 StudioEQ / ValhallaRoom / ValhallaDelay：0.1–2.5 秒，不弹插件窗口，保存重开后仍在。乐器（Kick 2、Surge XT、EZkeys 2）同样可以装进乐器轨。
- 参数：Steinberg 插件可直接按显示值写入（-4.5 dB、800 Hz 一步到位）；Valhalla 等不接受显示文字的插件自动改用二分查找（约 1 秒）。
- 离散参数按名字设置（Shelv I → Peak），不存在的选项会列出可选值。
- 删除改过参数的插件会让 Cubase 弹"放弃/保持"框；工具先静默换成一个全新的轻量插件再清空，避免弹框。
- 新建工程：第一次从官方模板 "Piano Page Layout" 生成（删掉模板轨道、关掉它自带的乐谱窗口），存为
  `%LOCALAPPDATA%\CubaseAIBridge\Blank.cpr`，之后都从它复制（约 25 秒）。
- 打开工程时会遇到的对话框都会自动处理：选择工程文件夹、是否激活新工程、复制来的工程用新还是旧文件夹（选新）。
  采样率与声卡不同时默认停下来问（`sample_rate="adjust"` 或 `"keep"`），新建工程自动选"调整"。
- 删除有内容的轨道会弹"是/否"确认，`confirm=true` 时自动选"是"。

## 混音工具实测（2026-12-01，测试曲01）

- 人声低切 100 Hz / 24 dB/oct、高切 12 kHz；EQ 第 2 段 -3 dB @ 400 Hz、Q 2.0，类型换成 Parametric I；发送电平 -12 dB：都按显示值一步写入，读回一致。读一条通道的通道条约 0.8 秒。
- 斜率、EQ 类型这类选项列表用扫一遍的方式选（Cubase 的文字解析会选错，"24 dB/Oct" 会变成 "48 dB/Oct"）。开关参数忽略 "On" 这类文字，工具直接写 0/1。
- 鼓 → 新 FX 通道"鼓混响"（REVerence，发送 -10 dB）约 8 秒；贝斯 → 新编组"低频编组"（贝斯输出已改到编组）约 5 秒。
- 改名写通道名参数（tag 1024）约 1 秒，发送目标显示会跟着变。
- 贝斯"压缩器开、阈值 -20 dB"：通道条压缩器无法通过 API 加载，用插槽插件 Compressor（Steinberg）代替：`cubase_load_plugin` + `cubase_set_plugin_param Threshold=-20`。

## 混音快照实测（2026-12-01，测试曲01）

- 10 条通道、4 个插件、2995 个参数：保存约 5 秒，和当前混音对比约 4 秒，两个快照文件之间对比约 1.3 秒。
- 改了人声音量 -6 dB、贝斯声像 L30、贝斯 Compressor 阈值 -30 dB、人声发送 -20 dB、人声低切 150 Hz 之后：对比准确列出这 5 处；恢复先演练（列出 5 处、什么都没改），确认后写回 5 处，再对比差异为 0。
- 速度：逐个参数读（脚本 1.3.1）一次要约 17 秒；脚本 1.4 加了批量读取 `dapack` 和列表打包（请求带 `pk=1` 时多行合并成一条消息，旧脚本忽略这个字段），参数标题按插件 UID / 对象类型只读一次并缓存，现在约 4 秒。每条 MIDI 消息约 4 ms，是主要开销。
- 换了脚本要重启 Cubase：保存测试工程 → `File/Quit`（约 5–10 秒退出）→ `cubase_open_project` 重新启动并打开（约 25 秒）。

## 导入导出实测（2026-12-01，测试曲01）

- 音频导入：贝斯第 2 小节、鼓第 6 小节、人声第 3 小节都落到了指定位置（每次约 8–11 秒）。导入后的事件不会被选中，所以验证用 "Locate Next Event" 读选中轨道上的下一个事件边界，不需要截图。
- MIDI 导入：约 10 秒，新建了 MIDI 轨。Cubase 不会把这种方式新建的通道名字发给桥接，工具从混音器对象树里补上。
- 导出：1–9 小节的 24-bit/48k 文件 4.1 MB。（这里原先写的“按实时导出、约 15 秒”不对：那是找进程用 `tasklist` 每轮要 1 秒拖慢的，见下面的混音体检实测。）同名文件出现"创建唯一文件名称 / 覆盖 / 取消"，工具默认选前者。
- 分析：EBU 测试信号 -23 / -33 dBFS 得到 -23.0 / -33.0 LUFS，Tech 3342 测试得到 LRA 10.0 LU，K 加权系数和 BS.1770 表格一致；7 秒立体声约 0.1 秒，40 秒约 0.6 秒。只支持 WAV（PCM 8/16/24/32 位和浮点）。

## 读工程内容实测（2026-12-01，测试曲02）

- 做法：`Export/DAWproject`（标准保存框，没有选项）和 `File/Export MIDI File`（保存框 + 自绘的"导出选项"窗口，点 OK 保持原选项）都导出到临时文件夹，读完删掉。DAWproject 给音频轨和乐器轨的片段与音符（单位是秒），MIDI 文件给速度表、拍号和普通 MIDI 轨的音符（单位是 tick，轨名是 GBK 编码）。
- 已知内容全部读对：1 秒音频在 Lead 第 3 小节，读回 `3. 1. 1.  0`–`3. 3. 1.112`（134 BPM 下正好 1 秒）；6 个音符的位置、时值、力度和写入时一致，乐器轨和 MIDI 轨两种情况都对；标记 1 在第 5 小节，循环标记 1 是 6–8 小节。
- 用时：DAWproject 约 2.5 秒，MIDI 约 3 秒，扫标记约 3–5 秒，合计约 9 秒。工程里没有 MIDI / 乐器内容时，Cubase 不开保存框而是弹一个只有 OK 的提示，工具点掉它，速度改从 DAWproject 读（约 5 秒）。
- 顺带修了一个全局的慢点：找 Cubase 进程原来调用 `tasklist`，每次约 1 秒，所有等对话框的地方每轮都要付；改成 Win32 API 后约 20 毫秒，导入 / 导出 / 加轨都跟着变快。
- 扫标记只用跳转命令（`Locate Next Marker`、`To Marker N`、`Recall Cycle Marker N`、`Goto End`、`Set Left/Right Locator`，每条约 15 毫秒，Cubase 约 50 毫秒后更新位置）；`cubase_set_transport` 设位置要 0.2–0.5 秒，只在开头没有空位和结尾还原时用。光标和循环定位器读完会还原。

## 写 MIDI 实测（2026-12-01，测试曲02）

- 做法：生成 MIDI 文件 → `File/Import MIDI File` 导入成一条新 MIDI 轨 → 只选中这条轨的事件（`Edit/Select None` + 选中轨道 + `Edit/Select All on Tracks`）→ 选中目标轨 → `Edit/Move to Selected Track` → 删掉已空的临时轨 → 读回核对。
- Cubase 往已打开的工程导入 MIDI 文件时**忽略文件里的速度和拍号**（实测：100 BPM、3/4 的文件导入后，工程仍是 134 BPM、4/4），音符按 tick 从第 1 小节起放；所以起始小节按工程自己的拍号表换算成前置 tick（拍号表先用一次 MIDI 导出读到，约 3 秒）。
- MIDI 导入新建的轨道 Cubase 不发名字给桥接，按名字选不中；工具改为在混音器对象树里找到它，直接写它的"选定"参数（tag 4000，排他）。删除临时轨前先确认它已空；万一 Cubase 问"轨道上有事件"，回答"否"并报错，不删任何内容。
- 结果：已知乐器轨第 6–9 小节写 Fmaj7–Em7–Dm7–Cmaj7（16 个音，约 15 秒）；已知MIDI 轨写根音 + 五音贝斯（8 个音）；新建乐器轨"AI 鼓"写两小节带摇摆的鼓（31 个音，约 18 秒）；新建乐器轨"AI 钢琴"并装上 Surge XT（不弹插件窗口），写琶音（16 个音，约 20 秒）。每次读回都一个不缺，原有片段（Lead 的音频、已知MIDI 原来的 6 个音）都没动。

## 混音体检实测（2026-12-01，测试曲02）

- 导出比实时快：10.7 秒的音频，`Perform Audio Export` 到文件写完约 4 秒（加上开窗口约 5 秒），不用改 Cubase 的导出设置。
- 修了导出的完成判断：轮询变快后，“文件大小 0.3 秒没变”会在 Cubase 还在写的时候成立，移动文件时报“另一个程序正在使用此文件”。现在要等大小 1 秒不变，**并且**文件能被独占打开（Cubase 已关闭它）；DAWproject / MIDI 导出也一样。
- 第 10–11 小节（Pad 上的 440 Hz 测试音 + Surge XT 琶音）对粉红噪声参考：约 6 秒；sub / bass 远低于参考、中频偏多，400 Hz 那一段 +13 dB（测试音），和内容一致。第二次带分轨（5 条轨，3 条无声被标成 silent）+ 快照：约 37 秒，每条分轨约 6 秒；`vs_previous` 各项变化在 ±0.1 dB 内（内容没变）；独奏状态已还原，分轨文件已删。
- 掩蔽判定用合成信号验证：底鼓和贝斯共用 63 Hz 被找出（56–71 Hz）；高频踩镲、电平低 30 dB 的重叠都不算。

## 改 MIDI 实测（2026-12-01，测试曲02）

- 先摸清了删除的办法：
  - 逻辑编辑器预设 `Delete All Data on Selected Tracks inside Cycle` **不看循环范围**，会把选中轨上的片段全删掉（循环设在没有片段的第 6–7 小节也一样）；不碰自动化，Undo 可恢复。所以不用它删一段。
  - `Edit/Split Loop` 会切开**所有轨**（Lead 的音频、另一条 MIDI 轨里跨过切点的音都被切成两段），不能用。
  - `Edit/Select None` → 只选中目标轨（对象选中）→ 光标放进片段 → `Edit/Select Events under Cursor` → `Edit/Delete`：**只删目标轨上光标下的那个片段**，别的轨不动。工具用这个，一次删一个受影响的片段。
- 写回：受影响片段里的音按一个 MIDI 文件一次导入（每个片段一条文件轨，带着它的 CC / 弯音 / 触后 / 音色切换），再像 `cubase_write_midi` 一样移到目标轨。修改过的音始终留在原来的片段范围内，替换时把重叠范围的片段合成一个——这样不会产生重叠片段（实测里人性化把一个音挪出原片段、变成单独片段，下一次编辑就选错了片段，读回核对把它查了出来，之后改成了现在的做法）。
- 结果：乐器轨移调、替换（Dm7–G7），MIDI 轨力度减半、删除一小节、人性化、量化、只移调 G3 以上、连奏 + 统一力度，每次约 18–20 秒，读回全部一致；另一条轨的 28 个音量自动化点、片段结构、Lead 的音频都没动；8 个 CC1 事件编辑后位置和数值不变。
- 通过桥接录自动化可行：打开通道的"写入自动化"（tag 4013），播放时改音量，就录下了 28 个音量点（为以后的自动化工具做的验证）。
- `cubase_read_arrangement` 现在也列出 MIDI 轨的片段：只选中这条轨，用 `Transport/Locate Next Event` 走一遍片段边界（约 0.1 秒一个边界），读完还原选中和光标。

## 编曲结构实测（2026-12-01，测试曲02）

- 各命令的作用先逐个试过（每次都撤销复原）：
  - `Edit/Insert Silence`（左右定位点 = 新小节）：所有轨从左定位点起右移，跨过的片段 / 音频事件在那里切开（音不切），标记也右移。
  - `Edit/Delete Time`：删掉这几小节，后面左移，标记也跟着；从前面伸进来的音保留。
  - `Edit/Split Loop`：所有轨在两个定位点切开，**跨过的音会被切成两个**。
  - `Edit/Select in Loop`：不先切开时，选中和范围重叠的**整个**片段（连范围之前的部分）；切开后正好是范围内。
  - `Edit/Copy`（光标在段首）+ 光标到目标 + `Edit/Paste Relative to Cursor`：按原来的相对位置贴到各自的轨上。
  - `Marker/Add and Edit Position Marker` 打开"标记"窗口，新标记的名字是一个真 Edit：`WM_SETTEXT` + 回车就命名了（保存后在工程文件里能找到这个名字），工具随后关掉窗口。
- 结果（每次约 27–34 秒，大部分是前后两次读取）：加位置标记和循环标记（带名字）、在第 3 小节插入一小节、删掉它、把第 2–3 小节叠加复制到第 13 小节、复制第 3–4 小节到第 6 小节（先腾位置）、把第 2–3 小节移到第 15 小节、只把编辑C 的第 13–14 小节音符复制到第 20 小节、把它第 4 小节的音移到第 22 小节——每次读回都和预期一致，标记的移动也对（例如 5→3、9→11→9）。往音频轨上做"只按音符"复制被拒绝。
- 扫标记时 `Locate Next Marker` 还会停在最后一个事件的结尾，那个位置不再被当成标记报出。

## 选音色 / 采样库实测（2026-12-01，测试曲02）

- 预设入口逐个试过：`Preset/Track Preset: Open Browser` 打开的是自绘窗口（"结果"），`Mixer/Load FX Chain Preset for Selected Channel` 和 `Preset/Open Browser` 通过桥接执行没有反应，MIDI Remote API 里也没有预设函数。本机 27 个乐器里，只有 UJAM Beatmakers 把音色选择做成了带名字的离散参数（Kit、Style）；Arturia Stage-73 V2 的 "Next / Previous Preset" 参数和 VST 的 ProgramChange 参数设了也不换音色；Surge XT、EZkeys 2、XO、Kick 2、FabFilter One / Twin 3、DecentSampler 都没有这类参数。
- BM-COZY：列出 Kit 10 种、Style 20 种（不到 1 秒），按名字换 Kit = Dusty、Style = "Burnt Toast"（只写一部分名字）都读回确认。
- 顺带修了两处：路由保护（不扫"索引型"参数）原来也拦住了插件参数——很多插件的 plain 值等于 0..1 值，被误判；现在只对混音器对象这样判断。用部分名字扫到选项后，按扫到的那个选项核对，不再拿请求的文字去比。
- 装载很慢或卡住的插件：装载请求 15 秒没回音时，工具会看有没有插件自己弹的窗口（Addictive Drums 2 找不到音色库时会弹一个"确定 / 取消"的警告框，把 Cubase 挡住，桥接一直没有回音），有就把内容报出来让人处理；没有就最多等 90 秒（XO 装载约 17 秒）。
- 采样分析用合成信号核对：85 / 92 / 74 / 120 BPM 的 loop 都测成精确值，A 小调、C 大调和弦测对，噪声、底鼓单发不报速度也不报调性；每个文件约 20–60 毫秒。生成的 loop 经 `cubase_find_samples(bpm=92, kind="loop")` 找到后用 `cubase_import_audio` 导到 Pad 第 5 小节，读回位置正确。
- 导入时 Cubase 复制文件会弹"正在复制文件..."（只有"中断"按钮），原来被当成需要回答的对话框而报错（其实导入成功了）；现在按进度窗口等待。

## 没有名字的通道（2026-12-01，测试曲02）

- Cubase 不给"MIDI 导入新建的轨"发名字和"选中轨名"事件，所以重新连接后这条轨在通道列表里是空名，按名字找不到、改名和删轨都失败。现在：列通道、按名字找不到时，从混音器对象树按对象 id 补上名字；选中时如果等不到"选中轨名"事件，就直接写这个通道对象的"选定"参数（tag 4000，排他）并按它确认。
- 实测：导入一个 MIDI 文件后用新的连接列通道（显示 `nameless_probe`，类型 midi）、按这个名字改名成"AI 无名轨"、再按新名字删除，都成功。
- 采样分析第 2 版：文件名里写的速度和调性（Cymatics 等采样包的"86 BPM A Min"、"170BPM"）优先于估计值（`bpm_source` / `key_source` 标明来源）；能量 85 % 以上集中在前 0.4 秒的算单发、不给调性（两秒多长尾的底鼓原来被当成持续音还带了调性）。第 3 版再加两条：只敲一下、之后只衰减不再起音的声音（909 底鼓的长尾、锣、镲）和名字或文件夹里有鼓件词（kick、snare、hat、cymbal、tom、perc……底鼓、军鼓、踩镲）的采样都算打击乐：不给调性，没有节拍就是单发。条目带版本号，分析方法变了会重新分析。

## 自动化实测（2026-12-01，测试曲02）

- 先试的几件事：
  - 播放中、打开"写入自动化"（通道 tag 4013）时，用 Direct Access 写的值**不会**被录；经脚本的宿主值绑定写的值会（和推推子一样）。所以脚本 1.5 给选中轨加了前置滤波、通道 EQ、8 个发送和 8 个快速控制的绑定；音量 / 声像 / 静音走原来的通道组，插件参数走选中轨的插入槽查看器。
  - 播放时位置大约每 16 毫秒更新一次（`snap`），每个值按"读到的位置 + 20 毫秒"取曲线，点落在应在位置的 10–20 毫秒内；Cubase 自己会精简点。
  - 停下后移动光标，Cubase 会按自动化给出参数值，所以能逐点读回核对。但刚写完的约 0.5 秒里，被推过的控件还算"按着"，保持最后一个值，不跟自动化——读回前要等它松开。
  - Cubase 停止时会重置它的 MIDI 输出：恰好那一刻发出的消息（多半是停止命令的回执）会丢，6 次丢 4 次。停止现在不等回执，按播放状态确认（必要时从脚本缓存重新拉一次走带状态）。
  - 每个 `set` 会回来三条消息（回执、值、显示），两条曲线同时写时每秒几百条，Cubase 会丢自己发出的消息；所以脚本 1.5 加了 `put`（不回执、不回报，直到 `loud`）。
  - 开始播放后约 0.2 秒脚本会卡住半秒左右，所以预卷 1.2 秒，这段卡顿落在范围之前。
  - 插入槽查看器显示的是插件的遥控页面，名字和参数名不一样（StudioEQ 的 `FreqLFL` 在查看器里叫 `1 Freq`，还出现两次）；所以先用 Direct Access 把参数临时改成一个特征值，看查看器哪个槽跟着变，就是它，再改回原值。
- 结果（134 BPM，每次约 9–12 秒，其中播放约 5 秒）：Lead 音量 -20 → 0 dB 渐变（读回差 0.03 dB 以内）；Pad 声像 sine LFO（±80，二分音符一周）+ 高切 18 kHz → 600 Hz → 18 kHz 一遍写完；EQ 第 2 段增益折线、频率 triangle LFO、静音八分音符步进；发送 1 电平从 -∞ 起的折线；StudioEQ 低频段频率按显示值 100 → 2000 Hz（ease_in）；每条读回都在容差内。未分配的快速控制会直接报出来；Edit/Undo 撤销写入。
- 范围之前的自动化不动；范围之后接着原来的点走——后面没有点时保持最后写入的值（和在 Cubase 里画线一样）。

## 速度轨、和弦轨、渲染、音频编辑、路由、预设实测（2026-12-02，测试曲02）

- **前台窗口**：Cubase 的快捷键命令只作用于它的前台窗口。保存工程时 MixConsole 开着，重开后它在最上层，`Edit/Select All on Tracks`、`Chords/Make Chords`、`File/Close` 都打到了 MixConsole 上（没有效果）。现在每个工程类操作开始时，如果最上层是 MixConsole / 编辑器这类主窗口，先把工程窗口切到前台（对话框在最上层时不动）。
- **速度轨**：`File/Export Master Track` 导出 XML（.smt）：速度事件 `BPM` + `PPQ`（tick，每拍 480）+ `Func=1`（从上一个点线性渐变到这里），拍号事件 `Bar`（0 = 第 1 小节）+ 分子分母。`Import Master Track` 用文件**整条替换**速度轨和拍号轨，最简的 XML 就行（位置 Cubase 自己从 `Bar` 算）。134 → 100 BPM 渐变 4 小节，走带在第 2/3/4 小节读到 125.5 / 117 / 108.5，播放 8.2636 秒，和按 tick 线性渐变积分的结果一致。每次导入，旧速度轨留成一个不活动的轨道版本；Edit/Undo 撤回导入。导入 MIDI 文件不会带入速度和拍号；DAWproject 导出里没有速度变化。所以读工程内容的速度改从速度轨导出（约 2 秒，比 MIDI 导出快，渐变精确）。
- **和弦轨**：`Chords/Make Chords`（选中一个 MIDI 片段）弹自绘窗口"创建和弦事件"，回车确认；没有和弦轨会新建，同一段原有的和弦被替换。`Chords/Chords to MIDI` 把和弦轨写成音符（低音 + 声部）到选中的 MIDI 轨，空轨不询问（有内容时问"覆盖/取消"）；MIDI 导出里每个音出现两次。`Fmaj7 Em7 Dm7:2 G7:2 C/E` 写入读回五个都对，`C/E` 回来是 `C`（不保留斜线低音）。注意：在某条轨自己的片段上执行过 Make Chords 后，那条轨跟随了和弦轨，之后写进去的音被映射成和弦轨的音（DAWproject 导出的是发声的音）；正式流程只用临时轨。
- **渲染**：`Render in Place/Render` 渲染选中的片段到新音频轨 `<名字> (R)`（重名加 01），原片段静音；渲染时 Cubase 卡住脚本，等进度窗口"正在渲染..."消失再查。Render Setup 是自绘窗口（读不到也改不了）。
- **音频编辑**：`Process/Gain`、`Normalize`、`Pitch Shift`、`Time Stretch` 打开"直达离线处理"自绘窗口，一打开就按默认值套上，参数改不了——所以带参数的处理在 Python 里做（numpy / scipy），写成 WAV 导回原位置。`Audio/Fade In to Cursor` / `Fade Out to Cursor`（0.48 / 0.96 秒读回一致）、`Edit/Split at Cursor` 对选中的事件生效。切开后的事件在 DAWproject 里是两层片段：外层 `playStart` + 长度，内层把整个文件放在 `time`；可见的音频 = 内层偏移 + 外层 playStart − 内层 time。实测：第 13–16 小节（偏移 2 小节）的片段处理后长度 4.32 秒正确；降速 0.8 + 低切、反转 + 降 2 半音、切片重排到新轨都核对通过。`cubase_import_audio` 的"下一个事件边界"检查在新事件刚好接上下一个事件时会误判，处理流程改为从导出里找新事件。
- **删除自动化**：`Delete All Automation Data of Selected Tracks` 有效；"inside Cycle"版本什么都不删，"beyond Cursor"版本删掉整条轨——范围条件都不起作用。
- **路由**：`Mixer/File: Save / Load Selected Channels` 快捷命令没反应；轨道存档（`File/Export Selected Tracks`，XML）里发送目标存的是目标的总线 UID，但导回（`Import Track Archive`）要在自绘的大窗口里勾选，过不去。`.cpr` 是 RIFF，里面的对象存档按"名字长度 + 名字 + 类型 + 值"写成员，整数 8 字节大端；每个通道的 `DeviceAttributes` 以 `RuntimeID`（= 保存时的 Direct Access 对象编号）开头，发送槽 `Output.Value`、`OutputBusValue.Value` 是目标的 `OwnInputBus` 总线 UID（Direct Access 读到的发送目标值也是它，写入被拒）。等长改值、重开：Lead 发送 1 → RevA（打开、-10 dB）、Keys2 输出 → RevB、Synth 发送 2 RevB → RevA，一次 10 秒，重开后全部一致。对象带字节长度，所以只能改等长的值——把插件状态加长 16 字节后工程打不开（已从备份恢复）。
- **预设**：DAWproject 导出里每个插件状态都是一个 .vstpreset（`VST3` 头 + 类 ID + `Comp` / `Cont` 块），和 `.cpr` 里插件的 `audioComponent` / `editController` 是同样的数据；插件条目末尾的 `RuntimeID` 就是插件对象编号（中间夹着快速控制自己的 `IDString`，要取紧跟状态的那个）。Twin 3 的状态不管参数怎么改都是 5176 + 1204 字节，所以等长替换：把改过三个参数的 Twin 3 加载回原来的状态，重开后三个参数回到原值，导出的状态和预设逐字节相同（11 秒）。`Mixer/Load FX Chain Preset` 打开的是自绘的预设浏览器。

## 第三轮实测（2026-12-02，测试曲02）

- **控制器**：Twin 3 片段里写按和弦换踏板、调制轮渐变、一段弯音，每个音符和控制器事件读回一致；给已有片段改成每半小节换踏板，16 个新踏板事件替换旧的，其他 166 个控制器事件和 14 个音符不动；踩镲按 1/16 + 62% 摇摆量化。
- **片段**：Hats 重复两次、Piano 移到第 9 小节、静音再取消静音，都从导出读回核对。Cubase 的 `Edit/Duplicate` 把副本选中，所以连续执行就接着往后复制。
- **音频**：渲染后对齐 2 小节（磁带变速 x2）+ 二分音符的磁带停止；100 → 134 BPM 保持音高拉伸到新轨。
- **分轨**：3 条分轨 + 总混，24 秒。
- **和声分析**：Am7 Fmaj7 C G 读作 C 大调 vi7 IVmaj7 I V，踩镲轨自动排除。
- **音频转 MIDI**：渲染的 Twin 3 旋律（7 个音，含连奏）读回完全一致（1/16 吸附）。换音处约 0.1 秒的不稳定帧会被检测成低八度的短音：这样的短段被丢掉，并入下一个音当起音。和弦：Dm7 G7 Cmaj7 Am7 → ii7 V7/B Imaj7 I6（C 在最低的 Am7 就是 C6）；调性改按识别出的和弦音算——直接用音频色度时泛音把它带到了 G 大调。
- **侧链**：发送目标可以改成插件的侧链总线（存档里的 `Sidechain Bus Id 0`，重开后显示“Bass: Ins. 1 - Compressor”）。但侧链开关在插件的总线配置里（`Patcher` 的输入连接），改它会改变数据长度；开关没开时，发送开和关导出的响度完全一样（-39.1 LUFS）。所以侧链路由要在插件窗口里激活一次，完全自动的替代是 `duck`：在 Hats 的每个四分音符处 Bass 压 12 dB、1/8 恢复；在音频鼓 loop 的底鼓（低频起音）上同样成功。
- **母带**：-20.2 LUFS → -14.2，两轮；→ -10.0，四轮（真峰值 -1.25 dBTP，限制 4.7 dB）。直接按差值加增益要 5 轮以上（限制器吃掉一部分），改成按上一轮实测的“每 dB 增益换来的响度”算下一步。
- **鼓 loop**：从 Battery 4 的采样里挑出底鼓 / 军鼓 / 闭镲 / 开镲，2 小节 58% 摇摆。最初按子串搜索挑到了“Clap RepThat”当踩镲、反转军鼓当军鼓，改成按完整词 + 别名（HiHat / ClosedHH / OpenHH）+ 文件夹名。
- **检查点**：存点后加一条轨，恢复后那条轨不在了。
- **体检**：埋下的独奏、+6 dB 推子、旁通的压缩器、两条空轨都报出来了。
- **律动**：带摇摆和重音的踩镲律动套到另一条踩镲上（重音 123 / 103 / 72 / 103）。
- **和声 / 琶音 / 扫弦**：旋律在 A 小调里加三度、柱式和弦改成渐强的上下行琶音、和弦下扫，都读回核对。
- 顺带：新建轨时 Cubase 的改名框偶尔不生效（刚导出完时），现在改用按对象写通道名补上。

## 第四轮实测（2026-12-02，测试曲02）

- **效果器链**：Bass 的 Compressor + StudioEQ 存成模板、套到另一条轨，参数逐个读回一致；Twin 3 的 `Internal` 等宿主参数（tag ≥ 0x40000000）写了会把输出音量清零，现在跳过，只写不同的参数（49 秒 → 10 秒）。
- **增益分级**：第 9–13 小节测得 -11.7 dBFS → 输入增益 -6.3 dB → 复测 -17.9。范围一宽测量就不线性，原因是 duck 的音量自动化在导出时盖过推子：测量时关掉自动化读取，RMS 只算在演奏的段落（400 ms 块，最响块以下 20 dB 以内）；第 1–33 小节 -14.7 → -9.6 dB → 复测 -18.0。
- **参考 EQ**：参考曲 = 同一段混音过一个已知的倾斜（低架 -4、1 kHz +2.5、高架 +3）。第一版把 Cubase 的 `Low Shelf I` 写成了高通——单段导出逐个测出来：Cubase 显示的类型按 floor(v×7) 取，声音按 round(v×7) 取，写显示区间的中点就落到下一档（`High Shelf I` 实际是低通，`Low Shelf II` 实际是 III）。现在离散参数写成 k/(n-1)（两种取法下都是同一档），滤波斜率等也一并修正。又按实测给各类型建模：搁架比 RBJ 平缓（显示 Q 0.7 ≈ 0.5）、Parametric II 比显示的 Q 窄（Q 1 ≈ 1.55）而且 Q 低于 1 时不起作用、Parametric I 更宽。结果：音色误差 2.3 → 0.7 → 0.5 dB，各频区都在 ±0.8 dB 内。
- **MIDI 文件**：Bass 第 9–12 小节导出（4 个音），写回第 30 小节重复两次（读回 8 个）；全曲导出里 Hats 的第 9–10 小节写到第 40 小节（8 个）。导出窗口的文件名框是窗口打开后稍晚才画出来的，现在等它。
- **曲式**：干净的测试曲02 里 Keys / Bass（MIDI）+ Pad（音频），A = 1–2、B = 3–4 小节，Intro（A 的第 1 小节）/ Verse / Chorus ×2 / Outro 排到第 5–13 小节，逐个核对通过、没有新轨。第一版每次粘贴都新建了同名轨（11 条 Hats）：Cubase 从**选中的轨**开始粘贴，保持各轨的相对距离，放不进去的（音频到乐器轨上）就新建一条。现在粘贴前选中范围里最上面有内容的轨（`copy_bars` 同样修正）。读回时同名轨的条目合并，标记扫描在循环标记上停下的位置不算普通标记。`drop`：Intro 去掉 Keys、Verse 去掉 Bass、Chorus 去掉 Pad 音频，核对通过——光标放在事件起点之后一点（放在两个片段的交界上会把两边都选中）。
- **音频分析**：合成鼓 loop（85–170 BPM）：底鼓 30/30、军鼓 20/20（多 1）、踩镲 73/80（漏掉的都和军鼓同时）；速度 97、128、140 BPM 准确，174 和 72 BPM 报成半速 / 倍速（结果里列出备选）；整小节的 loop 给出精确速度。和弦垫音没有节拍（`pulse` ≈ 0）就不给速度，鼓没有和声（`tonal` 0.35）就不给调性。真机：97 BPM 鼓 loop 放在 Lead 轨，转出 25 个音写到新 MIDI 轨，读回一致。顺带修正：正好在小节线上的事件以前找不到（DAWproject 的拍数换成 tick 后多出一点点）。
- **能量曲线**：测试曲02 第 1–18 小节，每小节 / 每个循环标记段的响度、亮度、轨数。
- **按响度推推子**：Pad -12.0 → -19.9（目标 -20）、Lead -19.4 → -24.0（目标 -24），一次到位。
- **音频律动**：`cubase_edit_midi groove_from=<音频轨>` 取鼓 loop 的起音当律动。134 BPM、反拍晚 62% 的合成踩镲 loop → 直的 16 分 MIDI 踩镲：反拍晚 26–28 tick（应为 28.8）、拍头力度 127；loop 里紧跟底鼓的很轻的几下没检测到，那几步按网格。
- 顺带：Cubase 忙（多轨粘贴之后）时定位命令的回答会超过 1 秒，现在等到 6 秒。

## 第五轮实测（2026-12-02，测试曲02）

- **歌曲结构**：合成一首已知结构的歌（110 BPM，前奏铺底 4 小节 / 主歌 Am F C G + 鼓 8 / 副歌 Dm Bb F C + 更响的鼓 8 / 主歌 / 副歌 / 尾奏 4），有无一拍弱起两种：段落 1–4 / 5–12 / 13–20 / 21–28 / 29–36 / 37–40，曲式 A A' B A' B A，副歌最响，弱起 0.52 秒（应为 0.55）。第一版每小节一个和弦就拆不出段落：和声改按前后 4 小节平均；新颖度的符号也反了。合在一起算相似度时副歌和主歌（共有 F、C）被认成同一段：改成和声、音色分开比。人声文件没有节拍，会提示给 `bpm`。
- **过门**：写好的鼓型上，第 4 小节最后一拍通鼓过门 + 第 5 小节镲片（保留前面 10 个音和下一小节 13 个，换掉 3 个），第 8 小节后两拍的推进，都读回核对。
- **音频量化**：134 BPM、±20 ms 不齐的踩镲 loop，32 个起音移了 31 个，到网格的平均距离 8.6 → 1.4 ms，峰值和 RMS 不变。
- **移调到调性**：C 大调和弦 loop → E 小调：-5 半音，处理后读成 G 大调（E 小调的关系大调）。
- **过渡音效**：第 5、9 小节前各一个 2 小节上升音（3–5、7–9 小节，正好结束在第一拍），第 5 小节一个重击。
- **对比参考曲**：本曲（压平各段响度）对合成参考：指出“各段响度跨度 0 LU，参考 16.5”；真机上导出本工程再比较。
- **叠八度 / 变稀**：Am F C G 加高八度（力度 68）；鼓型只留拍上的音。
- **音准修正**：A 小调旋律每个音偏 ±20–40 音分，7 个音全修，平均偏差 32.2 → 0.3 音分。
- **交付包**：第 1–12 小节：-14 LUFS 两轮达到，混音、3 条分轨（导出时旁通 Brickwall Limiter，之后还原）、MIDI、`summary.json`、`说明.md`。
- **电平跟随**：每半小节在 -6 和 -22 dB 之间跳的音频，离散度 4.67 → 2.0 dB，自动化读回误差 0.01 dB 以内。

## 第六轮实测（2026-12-02，测试曲02）

- **歌曲和弦**：合成歌（主歌 Am F C G、副歌 Dm Bb F C，带鼓）：主歌、前奏、尾奏都读成 Am F C G，副歌读成 Dm Gm F C（Bb 读成 Gm7，差一个根音）。直接按色度时鼓让 Am 变成 Am7、F 变成 Fadd9、副歌认不出：改为先做谐波 / 打击分离；4096 点的帧在 220 Hz 附近分不开半音，改成 16384 点。
- **贴和弦**：Am F C G 上不在和弦音的旋律：拍上的 B→C、D→C、F→E、C→B，八分音符的 D 保留。
- **贝斯跟底鼓**：Drums 轨（前两小节变稀后只剩一、三拍的底鼓）上写 Am F C G：10 个音，读回一致。
- **歌曲脚手架**：第一次真机运行时，混响发送那一步（保存 → 关闭 → 改文件 → 重开）的重开没有成功：Cubase 没有打开的工程、也没有窗口，`Cubase15.exe <路径>` 的启动进程卡在后台（工程文件已保存）。重开工程的一步因此放到最后，重开后检查工程在不在。重启 Cubase 后在干净的测试曲02 上重跑（速度 96、Vox + 带 Surge XT 的 Keys、Intro 4 / Verse 8 / Chorus 8、Vox 和 Pad 发到 Hall）：38 秒，逐项读回一致（Hall 上是 REVerence，两个发送都是 -12 dB，三个循环标记 1–5、5–13、13–21）。乐器名写错（这台机器没有 Retrologue）时这条轨记为“没加载上”，其余照做。

## 第七轮实测（2026-12-02，测试曲02）

素材是合成的：人声（A 小调 8 个音，带持续底噪、6 个咔哒声、3 kHz 的共振）、Pad 和 Keys（都在 250–900 Hz）。

- **通道 EQ 写了不响（老问题，这轮发现并修好）**：新轨道的 Strip 段落（通道 EQ 所在的那一段）默认没激活，模块开关、频段都显示正常，但声音上没有任何变化——导出和实时电平表都一样。经 API 打开“激活”也不行（切 EQ / Strip 旁通也不行），Cubase 只在工程载入时为激活的段落建立处理；重开一次以后，EQ 的改动立刻能听到（−10 dB 的切，3150 Hz 段降 9.8 dB）。现在写 EQ / Strip 模块时自动激活段落并报告 `reload_needed`；`cubase_set_channel_eq` / `cubase_set_strip_module` 的 `reload=true` 保存、关闭再打开一次（留一份备份）；`match_eq`、`unmask`、`tame_resonances` 在复测前自动重开。第四轮的参考 EQ 是在总输出上测的，那时总输出的段落恰好是激活的。
- **压共振**：在 2997 Hz 找到共振（实际 3000 Hz），切 −6 dB、Q 3.7，自动重开（5 秒）后超出量 10.3 → 5.1 dB。只按频谱包络（谐波之间的地板）判断，合成人声的泛音不再被当成共振；纯正弦（没有地板）不判断。
- **避让**：Pad / Keys 在 223–898 Hz 掩蔽，Keys 让开（宽带切 −4 dB），Pad 在 400 Hz 和 1.25 kHz 给 Lead / Keys 让开；Lead 是主声部，从不让。实测降了 4.1 / 3.0 / 3.7 dB（模型预测 3.0 / 2.1 / 2.1）。`pan=true` 把 Pad / Keys 分到 L30 / R30。按 6 dB 的掩蔽标准，切完 Pad / Keys 仍算掩蔽（判断是相对的），结果里列出剩下的。
- **录音清理**：咔哒声默认灵敏度 1.0 时补了 6 个里的 4 个（另两个只比周围高 8–9 倍，门槛是 10 倍），默认改成 1.5：6 个全中，20 组随机测试里没有误报。降噪：噪声降 11.4 dB，响的部分 0 dB。门限：9 段、26 % 的时间。
- **和声 / 双轨**：上三度 8 个音 8 个落在目标音高，放在新轨 `Lead edit`；双轨延时在 18–21.8 ms 游移、最多失谐 13.6 音分。
- **音域折叠**：MIDI 轨 30 / 50 / 80 / 90 按大提琴折成 42 / 50 / 68 / 66，读回一致。
- **按音色找采样**（不用 Cubase）：在用户的索引里拿 Battery 的 606 底鼓找，前 8 个全是底鼓（第一名是同一套的 606 2，相差 0.3 dB）；第一次比较 300 个文件约 3 秒，之后用存下的音色约 2 秒（主要是读索引）。

## 第八轮实测（2026-12-02，测试曲02）

- **相位对齐**：底鼓 Out 比 In 晚 66 个采样、过了 2 kHz 低通、极性反（合成）：测出晚 71 个采样（低通本身的群延迟也算进去），极性反；挪回并翻转后剩 0 个采样、相关 +1.0，两轨相加的低频 −18.7 → −9.7 dB。前置滤波的极性开关不在 Strip 段落里，立即生效。
- **人声**：三个乐句（响、更响、轻）各带一次换气和两个齿音：换气 3 处全找到（0.251 / 2.549 / 4.848 s，实际 0.25 / 2.55 / 4.85 s），压 10 dB；齿音压了 2 个（轻的那句的齿音本来就低于阈值），这一段最响的 1 % −18.2 → −21.9 dB。
- **压缩器**：人声目标 4 dB：只按 RMS 模型算的阈值实际压了 5.9 dB（软拐点、检测里的峰值成分、起音时间都让它压得更多），按差值挪一次阈值后 4.0 dB；6 dB 目标 7.9 → 6.0；底鼓 3 dB 目标 4.3 → 3.3。MakeUp 补回 3.1–4.7 dB。已经插着的 Compressor 测量时先旁通。

## 第九轮实测（2026-12-02，测试曲02）

- **速度跟随**：合成鼓手 64 拍，从 96 渐快到 112 BPM，每拍加 ±8 ms 抖动、前面空 0.7 秒。离线：先按两倍速度（8 分音符）跟踪，再取起音更强的一半作拍子，每拍误差 3 ms 以内（70、128 BPM 一样；150 BPM 估计折成 75 跟半拍，给 `bpm=150` 就对了）。真机：15 个小节速度 96.8 → 110.6，读回一致；事件挪到 1.3.4.59（第一个强拍落在第 2 小节）；每拍到网格平均 6.1 ms、最大 27.9 ms——剩下的就是那 ±8 ms 的抖动（平均绝对值约 6.4 ms）。第一次测试信号的底鼓在 1、3 拍一样响，没法分出哪拍是小节第一拍；真实的鼓第一拍一般更重，测试改成第一拍重音。挪动音频事件的核对原来要求终点的 tick 也对得上，速度变了以后音频事件的长度（按秒不变）在 tick 上会变：改成只核对起点。
- **音色**：Pad 宽度 x1.5（侧对中 −2.5 → +1.0 dB），120 Hz 以下合成单声道（那里的侧 −21.7 → −62.7 dB），tube 饱和（1.3 % 的能量是新加的，电平不变）。鼓：起音 +6 / 延音 −4，实测起音 −15.2 → −9.7 dB、延音 −26.5 → −29.6 dB。
- **反向混响**：放到新轨，提前 1.5 秒开始（134 BPM 下 1.1.3.72）。测出一个错：`reverse_reverb: 1.0` 按默认的 1.5 秒做了——Python 里 1.0 == True，“数字 1”被当成了“true / 用默认值”；所有这种写法都改成按身份判断。
- **保留共振峰的变调**：+4 半音时普通变调把共振峰从 492 / 1289 Hz 推到 633 / 1617 Hz，保留后还在 492 / 1242 Hz；真机 +3 半音放新轨，读回一致。

## 第十轮实测（2026-12-02，测试曲02）

- **批量**：加轨 + 两次导入一次完成（10.6 秒），每步的 ok / verified 都有。
- **鼓替换**：100 BPM 的鼓录音（底鼓在 1、3 拍、第一拍重）：底鼓 15 下、军鼓 16 下。采样从用户的 Battery 库按音色挑：和录音里自己的底鼓差 3.7 dB 的 “Kick Reggaetoni 8”、军鼓差 2.9 dB 的 “Snare Broken 2”。每一下微调对齐：平均 2.0 / 3.6 ms。离线：底鼓采样和原底鼓起点的误差从 1.8 ms 降到 0.26 ms。新轨 “Drums Kick”、“Drums Snare” 放在原事件起点，读回一致。
- **音高校准**：按 A = 432 调的和弦测成 431.8 Hz（离线 432 / 445 Hz 都在 0.3 Hz 内），整体移 +32.6 音分到 440。

## 第十一轮实测（2026-12-02，测试曲02）

- **拼接多遍录音**：三遍合成人声（A 小调，三句）：A 遍第 2 句偏高 45 音分，B 遍第 1、3 句偏 40 / 35 音分，C 遍各句偏 20 音分左右、第 3 句没唱。三句都按空隙切对（离线），选了 A / B / A，各遍得分和合成时的偏差吻合（5 / 40 / 20 …）；C 缺的那句算作缺唱。拼接结果平均 5.8 音分，三遍分别 19.5 / 26.4 / 21.1。新轨 “Take A Comp” 放在第 2 小节，三遍原轨静音。

## 第十二轮实测（2026-12-02，测试曲02）

- **单声道检查**：一条低频反相的轨（L 是 60 Hz，R 是 −60 Hz，上面再叠 440 Hz）和一条正常的 Pad：混音单声道损失 7.4 dB，问题在 50–63 Hz；逐轨点出 Wide Bass（相关 −0.8，损失 10 dB），给出“查极性”和 `mono_bass=120`；Pad 0 dB。离线：宽的噪声损失 3.0 dB 不算问题，两声道差 0.5 ms 在 1 kHz 处凹 19.6 dB。
- **按静音切开**：三句人声，3 段静音（包括开头）切开并删掉，剩下的三段读回一致。
- **MIDI 跟随速度**：在 134 BPM 的网格上写一段 92 → 106 BPM、±6 ms 的 MIDI 演奏（96 个音，低音在小节第一拍）：48 拍，速度轨 92.0 → 104.8，96 个音按弹的时间挪到新网格，读回一致；每拍到网格平均 3.9 ms。第一次没通过：替换时没找到原来的 part——MIDI 轨的 part 靠“跳到下一个事件”找边界，从工程开头起跳时，只有某个音正好在开头才把开头算成边界，而这个 part 从第 1 小节开始、第一个音在第 3 拍。现在开头总算一个边界（没有音符起点的区间本来就会丢掉）。这个错也会影响别的 `edit_midi` 在 MIDI 轨上的操作。

## 第十三轮实测（2026-12-02，测试曲02）

- **无缝 loop**：离线：四下带 1.5 秒余响的打击，叠回尾巴后的 loop 和“连续重复三遍的中间那遍”逐个采样完全一样。真机：鼓录音的第 2–3 小节：循环点 0–171939（134 BPM 两小节），接缝处的跳变是平均步长的 1.6 倍（直接截断是 64 倍）；鼓后面还在打，提示了“歌在 loop 之后还在继续”；`tail_bars=0` 的单轨版本没有提示。
- **和声检查**：写 C | C | G/B | F 的和弦、低音和一段旋律：找出第 2 小节第 1 拍和弦的 E3 和旋律 F4 的强拍碰撞、第 3 小节第 2 拍的调外音 F#4；第 3 小节那个 16 分音符的经过音不算碰撞；低音都在和弦里。

## 第十四轮实测（2026-12-03，测试曲02）

- **录音转和弦轨**：每小节一个和弦的合成吉他（Am F C G 两遍，134 BPM）：8 个小节全认对，和弦轨读回一致。第一次运行时 MIDI 导出的保存框过了 8 秒才出来，被当成没打开，晚到的对话框又挡住了删除临时轨：现在等 20 秒，超时后晚到的保存框会被取消。
- **对齐到另一条轨**：每个音比底鼓晚 25 ms 的贝斯，对齐到鼓录音的低频起音：32 个起音全挪，到底鼓的平均距离 21.7 → 1.0 ms。
- **跟随避让**：人声（三句）触发，Pad 的音量 0 → −6 dB 跟着人声的电平走：一遍写好，20 个点读回最大误差 0.006。同样的曲线写到 EQ 第 3 段的增益上，人声慢慢变化的那一段（每次只差约 0.01 dB）读回是 0——慢的变化在 EQ 增益上记不下来；音量上没有这个问题。

## 第十五轮实测（2026-12-03，测试曲02）

- **延时同步**：StereoDelay 两路都开同步，左 1/8 附点（“1 / 8 D”）、右 1/4，反馈 30 %、干湿 25 %；ValhallaDelay 1/16 三连音（Sync = Triplet、Note = 1/16，显示 “1/16T”）；ValhallaRoom 没有同步，按 134 BPM 把预延迟设成 1/64 = 28.0 ms。全部读回一致。
- **节拍器轨**：速度轨第 5 小节从 134 变到 100：第 1–8 小节 32 拍渲染到新轨 “Click”，读回位置一致；离线核对拍点按速度轨走（第 5 小节第 1 拍正好在 8 秒，之后每拍 0.6 秒，第一拍是 1500 Hz）。
- **事件响度**：人声事件 −12.0 → −18.0 LUFS。

## 第十六轮实测（2026-12-03，测试曲02）

- **低频清理**：人声（220 Hz，下面有 40–60 Hz 的隆隆声）、Pad（最低音 110 Hz）、Bass（按名字跳过）。第一版按 0.5 % 能量分位定切点，隆隆声自己就占了 0.57 %，切点落进隆隆声里（58.6 Hz）。改成按这条轨演奏的最低音 × 0.8 之后：人声 175.8 Hz、Pad 89.1 Hz；人声切点以下的能量 −28.2 → −41.9 dB，两倍切点以上只变 0.09 dB。Pad 切点以下本来就几乎没有东西（−47.6 dB），算通过。
- **插件电平匹配**：Compressor 的 MakeUp 在 +6 dB：旁通 −23.8、打开 −17.8 LUFS，MakeUp 6.0 → 0.0 dB，之后差 0.0 dB。
- **共振峰**：人声共振峰 −3 半音（× 0.841），音高不变，放到新轨。
- **母带质检**：第一次给 220 Hz 的锯齿人声报了 1183 个咔哒声，每个周期一个：咔哒声检测把锯齿波的跳变当成了咔哒声（去咔哒也会去“修”合成器的锯齿音色）。现在比较尖峰附近约 1 ms 的斜率和前后 1–25 ms：波形里重复出现的（相关 0.9 以上）是波形本身；加在锯齿波或正弦波上的真咔哒声照样都找得到。之后：48 kHz 32-bit 浮点、真峰值 −5.95 dBTP、0 个咔哒声、−13.2 LUFS（Apple Music 会调低 2.8 dB）、PLR 7.2 dB，总评 pass。
- `cubase_set_plugin_param` 的 `value` 给文字（如 `"Off"`）时按显示值处理；`cubase_batch` 里某一步出了意外的错（不是工具报的错）时记成这一步的错误，已经做完的步骤结果不丢。

## 第十七轮实测（2026-12-03，测试曲02）

- **工程说明**：三条音轨（Lead、Pad、新建的 Phrases）写成 `测试曲02_report_<时间>.md`：每条轨的事件数和所在小节（“1 (bar 5-6)”）、推子、插入、低切都和工程一致；`mix=true` 第 5–7 小节 −20.1 LUFS、真峰值 −12.0 dBTP；第 1–4 小节没有声音时写“Silent over …”（第一版写成了 None LUFS）。约 25 秒（含一次导出和读和弦轨）。
- **切片导出**：四个音（220、261.6、329.6、196 Hz，中间隔 0.35 秒静音，开头 0.2 秒静音）切成 `Phrases_chop_01_A2.wav` … `04_G2.wav`，音名全对；第一版第一段把开头 0.2 秒的静音也带上了，现在每段从起音前 5 ms 开始（第一段从 5.1.2.89 开始，长 0.465 秒）。

## 第十八轮实测（2026-12-03，测试曲02）

- **去交流声**：人声下面有 59.9 Hz 的交流声（基频和 2、3、5 次谐波）：四条线都找到（59.89、119.79、179.68、299.5 Hz），处理后的文件里再找不到。原型阶段发现：只用整段平均频谱时，人声的展宽会盖住弱的谐波，干净的人声还会被误报成 50 Hz 嗡声——现在用“每个频点在时间上的第 20 百分位”（交流声每帧都在，音符时有时无），基频不明显时从谐波推出实际频率（50.2 Hz 的无基频嗡声也能找到），并要求是局部峰（49 Hz 的 G1 贝斯不会被当成 50 Hz）。
- **磁带抖动 + 自动声像**：Rhodes 音色 wow 20 音分 + 1/2 音符（134 BPM 下 0.8955 秒）一个周期的自动声像，放到新轨：读回的文件里四分之一周期处左比右响 12.3 dB，四分之三周期处反过来。
- **节奏门**：`x-x- xx-x`、1/16：63 格里 39 格放出来，文件里逐格是 0 / −60 / 0 / −60 / 0 / 0 / −60 / 0 dB。

## 第十九轮实测（2026-12-03，测试曲02）

- **副旋律**：第 9 小节起写一条 8 小节的旋律（E4 D4 C4 E4 | F4 长音 | 一小节八分音符 | D4 两拍），再在 `Am F C G` 上对着它写副旋律：C4（Am 的三音）→ 旋律休止的第 4 拍经过 B3 → A3（F 的三音）→ 旋律长音结束后从下方 F3 接进 → G3 → B3（G 的三音），全在旋律下面，读回 6 个音一致。离线还试了 `Dm7 G7 Cmaj7 A7`：引导音线是 C（Dm7 的七音）→ B（G7 的三音）→ B（Cmaj7 的七音）→ G（A7 的七音）。

## 第二十轮实测（2026-12-03，测试曲02）

- **去喷麦**：一段人声里三个 p / b 的低频冲击（60 ms，45 Hz + 100 Hz 以下噪声）：三个全找到（0.305、2.0、3.7 秒），它们的低频降了 35.6 / 31.2 / 36.8 dB；人声本身（300 Hz–4 kHz）不变（离线核对 0.0 dB），干净人声和男低音的基频不会被当成喷麦。
- **自动声像布局**：12 条轨：Vox（按名字）居中，Gtr L / R 对称到 L80 / R80，Hats 到 R70，Keys 15，Hum / Rhodes 各 21 分到两边，已经自动声像过的 Rhodes 副本（相关 0.771）当立体声留在中间；读回全对，左右平衡 0.0 → −0.006。第一次跑时发现两个问题：这一段没有声音的轨（−181.7 dB 的近乎数字静音）被放到了 L70——现在低于 −80 dB 的轨不动并单独列出；Gtr L 的独奏导出有一次没找到文件（Cubase 忙）——独奏导出现在失败时重试一次（所有逐轨导出的工具都受益）。

## 第二十一轮实测（2026-12-03，测试曲02）

- **和弦重新排位**：`C Am F G` 原位柱式和弦加根音贝斯（第 13–16 小节）：`revoice='smooth'` → E3 G3 C4 / E3 A3 C4 / F3 A3 C4 / G3 B3 D4，贝斯不动，读回一致（离线同一进行声部移动总量 144 → 58 半音）。`drop2`（dry run）→ C3 G3 E4 / C3 A3 E4 / C3 A3 F4 / B2 G3 D4 的开放三和弦。实测发现：drop2 原来只对四个音以上的和弦起作用、三和弦原样不动，默认音域也按原来的紧凑排法算、放不下开放排法——现在三和弦的 drop2 就是开放三和弦，展开类排法默认往下多给 9 个半音。
- **MIDI 清理**：故意写乱的一小节（同一个 C3 隔 5 tick 触发两次、D3 叠在下一个 D3 上、0.01 拍的 E3）：重复触发留下更长更响的那个（第一版留的是先出来的、力度 40 的那个）、D3 截到下一个之前（1.5 → 0.998 拍）、碎音去掉；再 `velocity_compress=50`：力度 40 / 120 / 60 / 100 → 60 / 100 / 70 / 90（往平均 80 拉一半），读回一致。

## 第二十二轮实测（2026-12-03，测试曲02）

- **转调**：和弦轨第 13–16 小节写 `C Am F G`；dry run 列出 4 条 MIDI 轨会动、Hats（按名字是鼓）不动、这一段没有音频事件。第 13–16 小节升 2 个半音（Melody、Chords、和弦轨）：旋律 E4 → F#4，和弦 C → D，和弦轨 C Am F G → D Bm G A，全部读回一致；Keys 的音频事件（第 1–4 小节）只转第 3 小节：在第 3、4 小节切开，中间一段保留共振峰升 2 个半音。
- **实测发现的 Cubase 行为**：工程里有和弦轨时，File/Export MIDI File 会把和弦轨的音写进**当前选中的轨**——读回的 MIDI 轨平白多出整套和弦（选中 Played 时 Played 多 16 个音，选中 Melody 时 Melody 多 16 个音），edit_midi 的核对因此报“多出来的音”（工程本身没有被改）。现在导出 MIDI 前先把选择停在一条没有音符的轨（音频，其次编组 / FX），导出后再选回原来的轨；读工程、改 MIDI、速度图、导出 MIDI 文件都用这个。

## 第二十三轮实测（2026-12-03，测试曲02）

- **节奏检查**：4 小节 134 BPM：底鼓在拍上、贝斯每个音比底鼓晚 18 ms（±3 ms）、十六分踩镲。第一次跑底鼓 16 下测出 46 个起音、贝斯 16 个音测出 81 个——共用的起音检测用 5 ms 的能量包络，55 Hz 的贝斯和扫频的底鼓每个周期都会“起”一次。现在起音检测分两步：20 ms 居中包络上找（要比 20 ms 前的电平高 50 %），再在 15 ms 内用 2 ms 包络定到最陡的上升处，带通滤波改成零相位（不把起音推后）。之后：底鼓 16 个、紧（0.0 ms）；贝斯 16 个、整齐地晚 20 ms，建议对底鼓量化；踩镲加了 62 % 的摇摆后报告“反拍晚 27.7 ms、正拍准时，约 62 % 摇摆”（第一版把摇摆说成了“整体偏后 14.3 ms”）。
- **对底鼓量化**：照建议把贝斯量化到底鼓：旧的起音检测下 100 个“起音”里挪了 43 个，切在持续音中间、接缝处又多出 6 个起音；新的检测 16 个全挪，到底鼓的距离 20.0 → 0.1 ms，再检查是“紧”。这个修正对所有用起音的功能都有效（音频量化、量化到另一条轨、贝斯跟底鼓、鼓替换、鼓 loop 转 MIDI）。
- **音频量化摇摆**：踩镲 `quantize {grid: "1/16", swing: 62}`：64 个起音挪了 60 个，到摇摆网格的距离 15.2 → 1.5 ms。

## 第二十四轮实测（2026-12-03，测试曲02）

- **按内容起名**：8 条默认名字的轨（Audio 01–07、音频 06、MIDI 01）：底鼓 → Kick、十六分踩镲 → Hats、55 Hz 贝斯 → Bass、带 20 音分颤音的人声 → Vocal、和弦短音 → Keys、军鼓 → Snare、噪声上扬 → FX、MIDI 柱式和弦 → Pad 2（已有 Pad），全部改名并读回。原型阶段的失败和改法：频谱平坦度只量到 8 kHz（踩镲全在 7 kHz 以上，被当成音调乐器）→ 量到 20 kHz；底鼓的扫频被音高检测当成音 → 先看“打下去 150 ms 内衰减 9 dB 以上”判断是不是鼓；人声的共振峰让三、五次泛音很响，按色度数“同时几个音”会把人声当和弦 → 改看能量有多少落在所测音高的泛音上（单声部 0.7–1.0，和弦 0–0.56）；颤音估计被音高检测的八度跳变破坏 → 每段去掉直线后按过零次数要求 3–9 Hz。

## 第二十五轮实测（2026-12-03，测试曲02）

- **混响前后层次**：9 条轨（Lead、Pad、Kick、Hats、Bass、Vocal、Keys、Snare、FX），工程里还没有混响：新建 FX 通道 “Reverb”（REVerence），Lead 由新建时的发送接上，其余 6 条一次接好（改工程文件、保存重开）；读回：Lead / Vocal / Snare / Hats −24 dB，Keys −16 dB，Pad / FX −9 dB，Kick / Bass 不发。再跑一次（`layers: {Keys: back}`）：认出已有的 Reverb，不用再接线，Keys 改到 −9 dB。预延迟：第一次没设上——`cubase_sync_delay` 按名字找混响插件，“REVerence” 里既没有 verb 也没有 room（现在也认 rever）；之后 1/64 音符 = 28.0 ms（134 BPM），读回一致。插件名的匹配里 “hall” 会命中 “Valhalla”（ValhallaDelay 被当成混响）——现在只认独立的 hall 和 Valhalla 的混响型号。

## 第二十六轮实测（2026-12-03，测试曲02）

- **找循环**：一条 16 小节的录音（134 BPM）：4 小节安静的 Pad 和弦、8 小节律动（鼓 + 两小节一型的贝斯）、2 小节军鼓渐强、2 小节律动。结果：第 5–8 小节（4 小节）和第 5–6 小节（2 小节），都从律动开头算；然后才是前奏的和弦（存在感 0.27）。原型阶段发现：两小节一型的律动从第二小节开始也一样能无缝循环（一开始建议过第 6 小节、第 8 小节起）——现在按段落起点（和前一小节不像的小节）对齐的稍微优先；前三个建议里同一段律动只出现一次（转一圈对齐后也算同一段）；安静的前奏和弦完全重复、本来会排第一——加了“存在感”。
- **导出**：第一次按原样用 `cubase_export_loop`（尾巴 1 小节折回开头）：尾巴其实是下一遍的强拍（底鼓、贝斯又来一次），而且接缝检查（跳变 < 20 倍中位步长）对从底鼓开始的 loop 必然不过。现在律动会重复时导出它的下一遍（第 7–8 小节）、不折尾巴也不淡入——它的开头本来就带着前面那两小节的余音，和 loop 自己的结尾一样；接缝也和 loop 里自己的起音比（跳变只有它们的 0.2），验证通过。

## 第二十七轮实测（2026-12-03，测试曲02）

- **律动手感**：两小节 GM 鼓（底鼓 1、3 拍，军鼓 2、4 拍，八分踩镲）：只选音高 38 `nudge_ms=20` → 四个军鼓都晚 21 tick（134 BPM 下 20 ms）；再 `ghosts {density: 0.6, seed: 7}` → 军鼓前一个十六分、后一个十六分、后一个八分出现力度 24–32 的鬼音（跟着已经往后坐的军鼓），读回一致。第一版加的鬼音是新建的音，缺少改 MIDI 用来找回所在片段的编号，改写时出错——现在每个鬼音从它的主击复制。
- **低音区音程**：C1–E1–G1（Cubase 叫法）的和弦报出大三度、小三度低于下限（最低清楚的分别是 A#1 和 C2）；同样的和弦在 C3 不报；这条只是提醒，clean 仍是 true。

## 第二十八轮实测（2026-12-03，测试曲02）

- **碎核剪 break**：4 小节类 amen 的 break（底鼓 1、3、11、12 个十六分，军鼓 2、4 拍，鬼音，八分踩镲），`break_edit {intensity: 0.7, seed: 3}`：65 片里换了 13 片、反转 6 片、变调 4 片、留空 4 格、第 2 小节结尾一组越来越密的军鼓滚奏（2 / 3 / 4 / 8 下），每小节强拍保留，长度不变，生成的图案原样报告；放到新轨，读回一致。
- **滚奏和变调切片**：`chop {grid: "1/16", pattern: "1 2 3 4 5*2 … 13*4 13*4 13*8 r16^-12"}`：一小节，第 13 片连打 4、4、8 下，最后一片反转降八度。离线核对滚奏的每一下都在（第一版测试用的是单个采样点的咔哒，被每片 2 ms 的防爆音淡入吃掉了；真实的起音比这长）。

## 已知限制

- **自动化**：
  - 实时播放写入：范围多长就要播多久（一次最多 300 秒），默认静音主输出（`quiet=false` 可以听着写）。按 Cubase 默认的 Touch 模式设计（Auto-Latch、Cross-Over 也一样）；Trim 模式写的是修剪量，读回会对不上并提示。
  - 起点和拐角可能差 10–40 毫秒；Cubase 会精简点，极快的变化（比 1/32 音符还快的 LFO）会被抹平。精简后的点之间是直线，弯曲的曲线（ease_in / ease_out / s_curve 渐变、sine / triangle LFO）读回会偏离最多约 3%（在参数 0..1 范围里），所以核对容差是 0.035，直线 / 折线 / 步进是 0.02（实测：之前没有自动化的轨上写 ease_in 高切扫频，偏差 0.0234）。
  - 乐器参数只能通过分配好的快速控制写（插入槽查看器只看插入效果器）；一次只写一个插件参数；插件参数必须在插件的遥控页面上（Cubase 只录经控件推动的值）。
  - 只能整条轨清空（`cubase_clear_automation`，所有参数一起）；按范围、按单个参数删做不到（逻辑编辑器的范围条件不起作用）：要清掉一段就写一条平线，或者 Edit/Undo。

- **速度轨**：每次写入整条替换速度轨和拍号轨（合并模式也是读出来合并后整条写回）；旧的留成不活动的轨道版本，越写越多（在速度轨的版本菜单里能看到和删掉）。拍号只能从小节开头变。线性时间轨上的音频在速度变化后保持秒数，和小节错开。
- **和弦轨**：和弦名由 Cubase 按音符识别，斜线低音不保留；和弦的声部（voicing）和"跟随和弦轨"的设置在 Cubase 自绘界面里，改不了。
- **渲染**：渲染方式（干声 / 通道设置 / 完整信号链）、尾音长度按 Cubase 的 Render Setup，改不了。
- **音频处理**：只处理 WAV 源；被拉伸（音频弯曲 / 音乐模式）的事件不处理。变调（时长不变）和拉伸用相位声码器，适合中等幅度，大幅度会有相位感；磁带变速（`speed`）没有这个问题。每次处理生成一个新文件（工程 Audio 文件夹），原文件不动。有速度渐变的工程里，Cubase 的 DAWproject 导出给的片段长度可能不对，所以长度以音频本身为准。
- **路由 / 预设加载**：要保存、关闭、重开工程（大工程重开要等加载）；未保存过的新工程先保存一次。预设只能加载到同一个插件，而且状态长度要一致（参数固定的插件）；长度会变的插件（很多 JUCE 插件）只能在 Cubase 的预设浏览器里加载。

- **侧链**：只能接好路由，激活要在插件窗口里点一次；完全自动用 `duck`（自动化抽吸）。
- **音频转 MIDI**：旋律只适合单声部（复音时最多给出最强的那个声部）；和弦按色度估计，转位和同音异名（Am7/C = C6）按最低音判断。
- **鼓 loop**：采样按文件名挑，听感要自己判断；结果里列出了用到的文件，可以用 `kit` 换。
- **母带**：只用总输出的前级增益和一个限制器；音色、动态处理不在范围内。
- **参考 EQ**：用通道 EQ 的四段（低架用 Low Shelf II、高架用 High Shelf I、峰值用 Parametric I / II），曲线按实测建模、再按导出结果修正一次；通道 EQ 在插入效果器之后，总输出上有限制器时，EQ 改变的响度要再跑一次 `cubase_master_loudness`。
- **低频清理**：最低音按整段的频谱估计，只出现一次的低音也算；没有明显音高的轨按能量分位，最高切到 400 Hz。
- **插件电平匹配**：只认名字像输出 / 增益、单位是 dB 的参数；插件内部的自动增益（Auto MakeUp）开着时先关掉。
- **切片导出**：主音按每段里最长的那个音（单声部）；复音或打击乐不标音名。
- **碎核剪 break**：按网格切（先用 `fit_bpm` / `fit_bars` 把 break 对到工程速度）；滚奏的每一下都是那一片的开头，带 2 ms 淡入；变调是磁带式（音高和长度一起变，再截到 / 补满一格）。
- **找循环**：按小节比较（和声、音色、十六分节奏、电平），不懂歌词和旋律的“句子”；段落起点按“和前一小节不像”找；歌曲的速度轨要对（拍子不对，小节就切歪了）。
- **混响前后层次**：按轨名分层（先用 `cubase_name_tracks` 把 “Audio 01” 起好名）；一个混响；接新的发送要保存并重开工程；没有空的发送槽的轨跳过。
- **按内容起名**：只分到大类（吉他、钢琴、合成器的和弦都是 Keys / Pad，没有颤音的人声是 Lead）；只看最长那个事件的前 30 秒；被拉伸过的事件跳过。
- **转调**：MIDI 按轨移调，鼓轨按名字或 10 通道认；音频按名字认鼓；每个音频事件约 20–30 秒（切开 + 变调）；和弦轨只在从 from_bar 正好开始时改写。
- **和弦轨和 MIDI 导出**：工程里只有 MIDI / 乐器轨（没有音频、编组、FX 轨）时，导出 MIDI 选不开，和弦轨的音会混进选中的那条轨。
- **和弦重新排位**：3 个以上同时开始（相差不到一个 32 分音符）的音才算和弦；琶音、扫弦后的和弦不算。重复的音级按“低声部往上加八度”补。
- **自动声像布局**：按名字和频谱重心放，不听编曲（比如两件同音区的乐器会被分到两边，但不会看它们是不是一问一答）；成对的轨要名字只差 L / R、1 / 2、A / B，或者带 Dbl / Double。
- **去喷麦**：近讲人声用；鼓轨上的底鼓也会被当成喷麦。
- **副旋律**：旋律要是 MIDI（音频先用 `cubase_audio_to_midi`）；和弦按给的进行（`repeat` 次）算，进行的最后一个和弦不往下一遍接；经过音按旋律和和弦估出的调。
- **去交流声**：交流声要在整段里一直都在（按时间上的低百分位找）；只在一部分时间里出现的嗡声找不到。
- **节奏门 / 自动声像**：网格从事件开头算，事件不在拍子上开始时先挪到拍子上；整段用事件开头的速度。
- **母带质检**：导出用 Cubase 当前的导出设置（采样率、位深），格式检查查的就是这个设置。
- **增益分级 / 按响度推推子**：靠逐条独奏导出，时间约等于轨数 × 单次导出；开着音量自动化读取的轨不改推子（自动化会盖过它），结果里给出自动化要移多少。
- **曲式**：段落名字写进循环标记，但读不回来（同标记）；`drop` 是把副本静音而不是删除。
- **MIDI 导出**：按 Cubase 自己 MIDI 导出的设置（如果在导出选项里勾了只导出定位器范围，裁剪会对不上）。
- **速度 / 调性**：半速 / 倍速分不出来（结果里列出备选）；无明显节拍、无和声的素材不给。鼓转 MIDI 只分底鼓 / 军鼓 / 踩镲三类，和军鼓同时的踩镲通常归到军鼓。
- **能量曲线**：“在发声的轨”按有音符或音频事件算，没装乐器的 MIDI 轨也算在内。
- **歌曲结构**：按 4/4 和检测到的速度划小节，速度有变化的歌后面会对不上；字母只说明“像不像”，叫主歌还是副歌要自己判断。
- **过门 / 过渡音效**：GM 鼓号默认（别的鼓机用 `drum_notes`）；音效是合成的，听感朴素，需要更好的可以换成采样（`cubase_find_samples`）。
- **音频量化 / 音准修正**：量化是切片移动，不拉伸，适合鼓和打击乐；音准修正只对单声部，用相位声码器，大幅度会有痕迹。
- **电平跟随**：变化很陡的地方会滞后约一个测量窗（400 ms）；开着别的音量自动化时会被覆盖。
- **歌曲和弦**：模板只认常见和弦，相近的和弦会混（Bb 和 Gm7）；只看每小节一个和弦。
- **歌曲脚手架**：混响发送要重开工程；Cubase 没有打开的工程时，靠启动 `Cubase15.exe <路径>` 把工程交给正在运行的 Cubase，偶尔会卡住（要关掉 Cubase 再开）。
- **Strip 段落**：经 API 激活的段落要工程重新载入才有声音；`reload` 会保存工程（留备份）。
- **录音清理**：降噪要有停顿学噪声样本，信噪比很低时会有轻微的“水声”；去咔哒声只补 2 ms 以内的孤立尖峰（长的爆音不算）。
- **和声 / 双轨**：只适合单声部；变调带着共振峰一起移，音程越大越不自然。
- **压共振**：500 Hz 以下（基频太密）和干净的合成器音不判断；只做静态 EQ，随时间变化的刺耳要用动态处理。
- **避让**：掩蔽是相对的判断，切几 dB 不一定让一对轨“不再掩蔽”；声像只动在中间、又不是中置声部的轨。
- **标记**：没有位置标记 N 时，Cubase 的 To Marker N 会停到循环标记 N 的起点；扫描把这种停靠算作循环标记。位置标记 N 恰好和循环标记 N 的起点重合时会被漏掉。
- **混音体检**：分轨靠逐条独奏导出，时间约等于轨数 × 单次导出；独奏时发往 FX 通道的效果声按 Cubase 自己的独奏规则处理。参考曲只读 WAV（MP3 等先转成 WAV）。掩蔽是按整段频谱能量的粗判（不分时间先后），提示“可能打架”的范围，最后要靠耳朵确认。
- **选音色**：插件以参数形式提供的音色（`cubase_list_sounds`）和 .vstpreset 文件（`cubase_list_presets` / `cubase_load_preset`）；插件自己窗口里、自己格式的预设和 Cubase 的预设浏览器碰不到。列出选项时会把选项过一遍（插件可能短暂加载每一个），之后恢复原值。
- **采样库**：只分析 WAV 和不压缩的 AIFF（MP3 / FLAC 等要先转换）；每个文件只看前 30 秒。速度和调性是估计值：没有明显节拍的素材不给速度，和声不清楚或太短（< 1 秒）的不给调性。
- **编曲结构**：插入 / 删除 / 复制 / 移动作用于所有轨（包括音频）；只对部分轨做时只能按音符（乐器 / MIDI 轨）。速度、拍号变化跟不跟着移动没有验证过（改完用 `cubase_read_tempo_map` 看）。复制时标记不跟着复制。标记名能写不能读。
- **改 MIDI**：被重写的片段变成"从第一个音到最后一个音结尾"，片段名字和颜色不保留；Note Expression 等 MIDI 文件装不下的数据会丢失。同一条轨上本来就重叠的片段无法单独选中，工具会拒绝。一次编辑在 Cubase 里是好几步撤销（删片段、导入、移动、删临时轨）。
- **写 MIDI**：新音符作为一个新片段加到目标轨，不会替换或删除那里原有的音符（重叠的片段会一起发声）。一次只写一条轨；钢琴、贝斯、鼓分几次调用。音符全部在 MIDI 通道 1。
- **读工程内容**：
  - Cubase 的 DAWproject 导出一般不含普通 MIDI 轨（有时含：那时片段取自 DAWproject、音符取自 MIDI 导出，不重复）和标记；MIDI 轨的音符改从 MIDI 导出读；MIDI 轨的片段边界靠 `Locate Next Event` 走出来（同一条轨上重叠的片段会配错对）。
  - 跟随和弦轨的乐器轨读到的是映射后实际发声的音（DAWproject 导出如此）；静音的片段不在 MIDI 导出里。
  - 标记的名字读不到（Cubase 自绘界面）。在 `文件 > 导出 > MIDI 文件` 的导出选项里勾上"导出标记"后，MIDI 文件里就带名字，工具会直接用。只扫编号 1–9 的标记和循环标记，更后面的只给位置（`other_marker_positions`）。
  - 和弦轨这里不读（用 `cubase_read_chords`）；自动化这里只报参数名和点数，具体数值用 `cubase_read_automation` 读。
  - DAWproject 导出会把工程用到的音频复制进临时包：大工程（LastRegrets 约 1 GB 音频）会慢一些，临时占用同样大的磁盘空间，读完即删。


- MIDI 导入不能指定位置：唯一的移动办法"从光标到结尾全选 + 移到光标"会选中**所有轨道**的事件（试过一次，把别的轨道也挪了，已撤销），所以没有做。
- 导出窗口的路径、格式、采样率是自绘控件，读不到也改不了；只有文件名框是真 Edit。导出到别的目录靠导出后移动文件。

- **路由在 API 里只读**：通道输出和发送目标的值是目标的总线 UID，写入无效（发送目标写 59、写"人声混响"都不变）；扫描输出参数还会把通道打到"无总线"。
  所以扫描/二分查找会拒绝这类参数。要新的发送目标或编组用 `cubase_create_bus`；接到**已有**的 FX/编组通道用 `cubase_set_routing`（改工程文件，要重开工程）。
- **通道条模块只能控制、不能加载**：Cubase 15 默认只装了 EQ 模块，其余槽显示"未加载"；`trySetSlotPlugin` 拒绝通道条槽，可选模块列表为空。手动在 MixConsole 里加载一次后就能用 `cubase_set_strip_module` 控制。
- **压缩器**：用 Steinberg 自带的 Compressor（插入槽），Strip 里的压缩模块 API 装不上；按整段的响时刻设，不分段落。
- **相位对齐**：只做整体延迟和极性（不做随频率变化的相位）；处理的是音频事件，被拉伸过的事件要先渲染。
- **去齿音 / 换气**：离线处理音频事件（不是插件），阈值相对这条轨自己的响段；很轻的句子里的齿音可能不动。
- **速度跟随**：要有清楚的节拍（鼓、扫弦、钢琴）；不分小节的自由段落（散板）跟不了；默认每小节一个速度，小节内的变化用 `resolution='beat'`；只看一个音频事件；已有的 MIDI 会跟着新速度走，别的音频事件不动（按秒）。
- **饱和 / 瞬态 / 宽度**：离线处理音频事件（不是插件），改了要重新处理；宽度对单声道素材没作用。
- **鼓替换**：只分底鼓 / 军鼓 / 踩镲（通鼓、镲片不分）；串音很重的录音会把串进来的鼓也当成打击；每种鼓一个采样（没有轮换）。
- **音高校准**：整段一个偏移；鼓、噪声或彼此不准的声部（agreement 低）不处理。
- **拼接录音**：只按音准、削波和缺唱打分（不听咬字、情绪）；按乐句选，不在一句里面换；各遍要在同一个时间位置录。
- **MIDI 跟随速度**：控制器事件（踏板、弯音、表情）不跟着挪；要有清楚的拍子（散板跟不了）。
- **和声检查**：按拍检查（拍中间的碰撞要靠起音落在拍上的那个音）；低音声部按音高中位数最低的那条轨定；只给出问题和位置，不自动改。
- **无缝 loop**：叠尾巴只适合 loop 后面没有新内容的地方；只有整个文件一个循环。
- **跟随避让**：写在音量上最可靠；写在通道 EQ 增益上时，慢的变化可能记不下来（读回会报告），把 from / to 拉开些或用音量。
- **录音转和弦轨**：每小节一个和弦（小节中间换和弦认不出）；常见和弦模板之外的叠置和弦会简化。
- **延时同步**：没有速度同步的插件写的是毫秒，速度变了要再设一次；认不出延时时间参数的插件会列出参数名让你指定。
- 通过对象树选中轨道是单选的（选一条会取消其他），`cubase_create_bus` 一次只接一条轨道。

- 不会打开插件编辑器窗口（避免复古插件卡死 Cubase）。
- MIDI 轨的插槽只能装 MIDI 插件。
- 按文字设置离散参数（含滤波斜率、EQ 类型）、按数值二分查找时，参数会在短时间内被扫过，播放中可能听得到。
- 命令执行没有完成回报；会弹对话框的命令照样会弹。
- 轨道操作每步约 2–6 秒（要等 Cubase 的对话框和回报）。
- `MIDI Remote/Scripting Tools: Reload Scripts` 命令通过桥接触发无效；换新脚本要重启 Cubase。

## 修改与重新生成

脚本模板：`cubase_ai_bridge\script_template.js`。改完后在仓库根目录运行：

```powershell
& .\.venv\Scripts\python.exe -m cubase_ai_bridge.generate --from-table --install
node tests\ai_bridge_js_harness.js
& .\.venv\Scripts\python.exe -m tests.ai_bridge_selftest
```

`--from-table` 用现有的 `cubase_commands.json` 渲染脚本，命令表哈希不变；想从 Cubase 的
`Key Commands.xml` 重建命令表，就去掉它（可用 `--key-commands` 指定文件）。

然后重启 Cubase（保存 → 退出 → 重新打开工程）让新脚本生效；Python 端改动需要在 Claude / Codex 里重连这个 MCP 服务。
