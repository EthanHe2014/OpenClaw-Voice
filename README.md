# ⚡ Spark — OpenClaw 的本地语音助手

用你的声音和 OpenClaw 智能体对话。全程本地，除了 TTS 和网关的模型调用。

```
USB 麦克风 ─► openWakeWord 唤醒词 ─► 录音至静音 ─► 语音转文字
           ─► 本地技能路由器（qwen2.5:3b）─┬─► 命中技能 ─► 直接执行（快路径）
                                            └─► 未命中   ─► OpenClaw 智能体
                                                        ─► 文字转语音
```

仪表盘实时显示麦克风电平、唤醒分数、识别文本、路由结果和回复：
`http://127.0.0.1:8770`

---

## 现在它有什么

**语音主干**
- openWakeWord 唤醒词（`hey_spark.onnx`，阈值 0.75）
- 常驻 whisper-server 转写（`ggml-base.bin`，`:8791/inference`，英文锁定约 0.5s）
- edge-tts 朗读，英文/中文/多语三种音色可选
- USB 麦克风热插拔：每 3s 重扫设备列表，重建 `PyAudio()`，掉线自动恢复
- 断线兜底：Apple 原生听写 → whisper 分句多语路径

**技能层（这是重点）**
18 个扩展，全部是「工具」而不是「对话」——不问问题、不占一轮对话、只返回数据：

| 扩展 | 工具 | 干什么 |
|---|---|---|
| clock | `clock()` | 报时间日期 |
| timer | `timer(duration,label)` | 倒计时，到点朗读 |
| reminder | `reminder(content,when)` | 定时提醒，走任务引擎 |
| dailybrief | `brief()` | 早间简报：时间+天气+待办 |
| weather | `weather(city)` | Open-Meteo 实时天气，免密钥 |
| music | `music(play/stop/volume)` | 网易云点歌 |
| volume | `sysvolume(set/up/down/mute)` | 系统音量 |
| appcontrol | `app(open/quit/focus)` | 开关/聚焦 App |
| screenshot | `screenshot(mode,path)` | 截屏 / 截窗口 |
| systemstats | `stats(disk/battery/mem)` | 磁盘/电池/内存 |
| clipboard | `clipboard(read/write)` | 剪贴板 |
| notes | `note(add/list/read)` | 快速笔记 |
| todo | `todo(add/list/done)` | 待办清单 |
| dice | `random(dice/coin/pick)` | 骰子/硬币/随机 |
| calculator | `calc(expr)` | 算数 |
| unitconv | `convert(value,from,to)` | 单位换算 |
| translation | `translate(text,to)` | 离线短语翻译 |
| spelling | `spell(word)` | 拼写 / 查词义 |

**为什么这样分**：语音延迟的敌人是"多走一趟模型"。技能命中时走**快路径**，
跳过对话模型，一轮从约 4s 降到约 2s；只有技能说不清的事才交给智能体。

细节见 [`EXTENSIONS.md`](EXTENSIONS.md)（扩展契约）和
[`WATCHER.md`](WATCHER.md)（路由器 ROUTE/RESULT 协议）。

---

## 你需要自己准备

Spark **不附带**模型、令牌或个人配置：

| 东西 | 用途 |
|---|---|
| 一个 openWakeWord `.onnx` 模型 | 唤醒词（`wake_models/hey_spark.onnx`） |
| 一个 hook 令牌 | `setup.sh` 帮你生成 |
| 一段 `openclaw.json` 的 hooks 配置 | `setup.sh` 打印出来，你粘进去 |
| whisper.cpp 的 `ggml` 模型 | 转写（`models/ggml-base.bin` 够用且快） |
| （可选）一个麦克风 | 任意 PyAudio 输入设备 |

---

## 快速开始

```bash
git clone https://github.com/EthanHe2014/OpenClaw-Voice.git spark-voice
cd spark-voice
./setup.sh
```

`setup.sh` 会交互式地：检查依赖 → 建 `.venv` 装包 → 选麦克风 →
指定唤醒模型 → 选转写引擎 → 填网关地址/agent id/session key →
生成 `.hook_token` → 打印 hooks 配置块 → 可选安装 LaunchAgent。

启动：

```bash
./.venv/bin/python spark_web.py      # 仪表盘 + 完整流水线
```

单元测试（不需要麦克风，也不需要模型）：

```bash
./.venv/bin/python -m pytest tests/ -q
```

---

## 配置

全部在 `spark_config.json`，键和默认值见 `spark_config.example.json`，
也可以用 `SPARK_*` 环境变量覆盖（如 `SPARK_PORT`）。打印解析后的配置：

```bash
./.venv/bin/python spark_config.py
```

值得注意的几项：

| 键 | 默认 | 说明 |
|---|---|---|
| `force_mic_index` | 2 | 硬绑定设备序号，防热插拔抢麦 |
| `mic_name_substr` | `USB PnP` | 序号变了也按名字找回来 |
| `stt_engine` | `server` | `server`=常驻 whisper-server（最快） |
| `stt_language` | `en` | `en` / `zh` / `auto`（auto 走分句多语路径，慢） |
| `whisper_server` | `http://127.0.0.1:8791/inference` | 常驻转写服务 |
| `watcher_model` | `qwen2.5:3b` | 本地技能路由器 |
| `extensions_enabled` | `true` | 关掉就退回纯智能体模式 |
| `voice` / `voice_zh` / `voice_multilingual` | Ava / Xiaoxiao / AvaMultilingual | 三种音色 |

---

## 仪表盘

`http://127.0.0.1:8770` 是单页，另有几个 JSON 端点：

| 端点 | 内容 |
|---|---|
| `/state` | 麦克风电平、唤醒分数、转写、回复、当前阶段 |
| `/skills` | 18 个扩展 + 工具名 + scopes + 健康状态 |
| `/routes` | `voice_routes.jsonl` 路由日志，逐条通过/失败 |
| `/mics` | 可用输入设备列表 |

---

## 文件说明

| 文件 | 作用 |
|---|---|
| `spark_web.py` | 主程序：仪表盘 + 完整流水线 |
| `sparkext/` | 扩展框架：`registry`（加载/校验）、`watcher`（路由）、`bridge`（执行） |
| `extensions/` | 18 个技能，一个文件夹一个 |
| `sparktasks/` | 任务引擎：inbox 轮询 + 定时朗读提醒 |
| `spark_listener.py` | 无界面版本 |
| `voice_bridge.py` | 旧的文件队列路径（已被 hook 取代） |
| `wake_dash.py` | 唤醒模型训练监控界面 |
| `setup.sh` / `spark_config.py` | 安装脚本 / 配置加载器 |
| `ROADMAP.md` | 待建技能与框架改进清单 |
| `TASKS_INBOX.md` | 智能体 → 任务引擎的文件夹协议 |
| `models/`、`wake_models/` | 你自己提供（已 gitignore） |

---

## 加一个新技能

建 `extensions/<name>/`，两个文件：`extension.json`（清单）+ `extension.py`
（一个 `setup(ctx)`）。不碰核心代码，丢进去就热加载。契约见 `EXTENSIONS.md`，
建单流程见 `BUILD_AGENT.md`。核心规矩：**只返回数据，不说话，不占一轮对话。**

---

## 坑

- **macOS 桌面/文稿受保护。** launchd **不能执行**放在 `~/Desktop` 的二进制。
  让 LaunchAgent 指向受保护目录之外的 Python（本项目用
  `/opt/homebrew/opt/python@3.14`，`PYTHONPATH` 指向 venv 的 site-packages），
  日志放 `~/Library/Logs/spark-voice/`。
- **首次运行**会弹麦克风权限；拒绝过就永远没声音，去系统设置重开。
- **语音是不可信输入。** 麦克风分不清谁在说话，网关会把它包成外部内容。
  别给语音原始的危险操作权限。
- **同时只能一个进程占麦。** 要么仪表盘，要么无界面监听器。
- **唤醒词模型是本地训练的**，重训会覆盖 `wake_models/hey_spark.onnx`，备份自己留。

---

## 许可证

MIT