# ~~塑料内存条~~ · ~~便利贴笔记~~ · 自我演化接口 (Plastic Memory)

MaiBot 的记忆系统没法让麦麦在运行时反向改写自身——写一段会随每次 LLM 调用注入的演化指令，并在之后每次思考、回复时一起带上。这个插件提供的就是这条**自我演化接口**：插件负责造端口，麦麦往里写入**演化指令**。

- **全局自我演化指令**（`my_memory.md`）：（全局便利贴）所有聊天流共享同一份全局演化指令
- **本聊天流自我演化指令**（`chat_notes/<stream_id>.md`）：（聊天便利贴）仅在当前聊天流注入对应的演化指令

> [!NOTE]
> 过了 81920 小时也不会自动清空。

---

## 能做什么

**自动注入**  
在 planner（规划）、时机判断、replyer（回复）请求里，插件会在系统提示词之后插入演化指令，并附带已用/上限等用量信息。

**三个维护工具**  
麦麦可以用 `append_instruction`、`rewrite_instruction`、`compact_instructions` 向自我演化接口写入或维护演化指令。三个工具都支持可选参数 `scope`：

- `global`（默认）→ 全局自我演化接口
- `stream` → 仅当前聊天流的自我演化接口（stream id 由插件从上下文解析，**不能**指定其他聊天流）

**LLM 写入整理（默认开启，后台异步）**  
`append_instruction` / `rewrite_instruction` 默认会先将 planner 传入的正文（`content`）**原样落盘**，再在后台交给 **replyer** 模型整理并替换为演化指令正文——与超限 **compact** 相同，**不会阻塞工具返回**，因此不会触发 Host 60s 的 `plugin.invoke_tool` 超时。Host 注入的 `stream_id` 等会话上下文字段**不会**进入整理 prompt。若无实质正文则拒绝写入。后台整理失败时保留已落盘的原始正文。插件要求模型把结果放在 `<polished>` 与 `</polished>` 之间，只取这中间的文字：拒答、闲聊或被截断的输出通常没有完整的一对标记，原始正文就留着，日志里会有一行；写在两个标记之间的拒答仍会被收下，见 [已知问题](docs/limitations.md)。正文自己写着这两个标记时不做整理。可通过 `llm_rewrite_writes = false` 关闭整理，仅直写落盘。

> [!NOTE]
> 从 v0.3.0 起 `llm_rewrite_writes` 默认 `true`。若你希望 planner 写入内容原样落盘（不经 LLM 整理），请在 `config.toml` 中显式设置 `llm_rewrite_writes = false`。

**自动压缩**  
演化指令超过字符上限时，会调用 **replyer** 模型按麦麦的人格与表达风格压缩重写。超限时 `append_instruction` / `rewrite_instruction` 会在后台异步触发压缩；也可以主动调用 `compact_instructions` 同步等待结果。插件只取模型写在 `<polished>` 与 `</polished>` 之间的文字：没有完整的一对标记（拒答、闲聊、输出被截断，或模型没照写标记），或中间不到上限的 10%（比如只有一句「已完成」）时，这次回答不算压缩结果，日志里会有一行；同一次压缩里已经得到较短的一份时写入那一份，否则演化指令保持原样。写在两个标记之间、够得上 10% 的拒答仍会被收下，见 [已知问题](docs/limitations.md)。

**换掉之前先留一份**  
`rewrite_instruction` 覆盖之前，原来的那份会留在旁边，名为 `<文件名>.bak`（如 `my_memory.md.bak`）；覆盖与它随后的后台整理算同一次替换，`.bak` 是覆盖之前的内容。压缩（超限自动压缩或 `compact_instructions`）换掉整份演化指令之前，原来的那份另外留成 `<文件名>.precompact`：超限的覆盖随即触发压缩时，`.bak` 仍是覆盖之前的内容。两份都只留最近一代。

> [!TIP]
> 演化指令建议用 Markdown 书写（标题、列表等），工具提示里也会这样引导，但插件不强制校验格式。

> [!WARNING]
> 压缩与写入整理默认走 `replyer` 任务模型，可在配置里改成 `planner`、`utils` 等。若 `size_limit` 设得很大，又用的是思考模型，请注意 token 消耗。

---

## 安装

1. 把本仓库放到 MaiBot 的 `plugins/` 目录，例如 `plugins/MaiBot-plastic-memory-plugin/`（MaiBot 1.4.0 起新装的，还有在 WebUI 里新建的 Bot，是 `bots/<编号>/plugins/`）
2. 启动 MaiBot，插件会自动加载
3. 也可在 WebUI → 插件管理 里启用、改配置

除 `maibot-plugin-sdk` 外无其他第三方依赖。

> [!WARNING]
> 从 0.4.11 及更早版本升级前，先把插件目录里的 `my_memory.md`（连同 `my_memory.md.bak` 等）和 `chat_notes/` 复制一份到插件目录外面（`note_file`、`per_chat_note_folder` 改过的，它们指的文件和目录也要一起复制）。上传 ZIP 或从 Git 仓库覆盖安装、先卸载再安装、自己换掉插件目录，还有在 WebUI 里更新没有 `.git` 的插件目录，都可能在新版本启动之前就把旧目录删掉或换掉，新版本来不及搬。旧目录还在原处的，新版本第一次启动时自动搬过去，复制的那份就用不上了。
>
> 更新后演化指令不见了的：停下 MaiBot；更新后新写的还想要，就先另存一份。再把复制的那份放进 `data/plugins/com.0-hz.plastic-memory/`（`note_file`、`per_chat_note_folder` 改过的，放到启动日志里写的位置，名字也照那里的），盖掉同名的，然后启动。这个目录的完整路径看启动日志「演化指令插件已加载」那一行：MaiBot 1.4.0 起新装的，还有在 WebUI 里新建的 Bot，`plugins/` 和 `data/` 在每个 Bot 自己的 `bots/<编号>/` 下面。用官方 Docker Compose 部署的，日志里的 `/MaiMBot/plugins/` 在宿主机上是 `data/MaiMBot/plugins/`，`/MaiMBot/data/plugins/` 是 `data/MaiMBot-plugin-data/`，`/MaiMBot/bots/` 是 `data/MaiMBot-bots/`。没有先复制的，看看插件目录旁边的 `.update_backups/` 里有没有旧目录；ZIP 覆盖和卸载不留旧目录。

---

## 工具说明

### 参数 `scope`

- **`scope="global"`**（默认）— 操作 `my_memory.md` 中的全局演化指令
- **`scope="stream"`** — 操作当前聊天流自我演化接口中的演化指令；stream id 由插件从上下文解析，工具不接受 stream id 参数，无法改动其他聊天流

> [!NOTE]
> 实现层还静默接受 `scope="chat"` 作为 `stream` 的别名，但 LLM 工具描述与注入提示里不会提到这一点。

### `append_instruction(content, scope="global", insert_after_string="")`

向自我演化接口写入演化指令，默认随后经 LLM 整理（见上文）。若结尾没有换行会自动补上。超过上限时后台异步压缩，工具立即返回。

- 省略 **`insert_after_string`** — 追加到演化指令**末尾**（与原先行为相同）
- 指定 **`insert_after_string`** — 插入到该字符串**第一次出现**的位置之后；找不到则不写入

### `rewrite_instruction(content, scope="global")`

用 `content` **完全覆盖**演化指令，默认随后经 LLM 整理。超过上限时同样在后台异步压缩。

### `compact_instructions(scope="global")`

主动压缩演化指令。与超限自动压缩不同，本工具**同步阻塞**，会等压缩完成并返回当前字符数与剩余空间；压完仍超限时会写明是没压成（内容未改动）还是只压短了一些。未超限时不会改动内容。

---

## 配置（`config.toml`）

配置文件位于插件目录。也可在 WebUI 插件管理里编辑。下面按区块说明各字段含义与默认值。

### `[plugin]` — 插件开关

```toml
[plugin]
enabled = true
config_version = "1.6.0"
```

**`enabled`** — 是否启用插件  
**`config_version`** — 配置版本号

### `[memory]`

`[memory]` 下所有字段见下方完整示例；下文按用途分段说明。

```toml
[memory]
# ── 存储与上限 ──
size_limit = 8192
note_file = "my_memory.md"
per_chat_size_limit = 4096
per_chat_note_folder = "chat_notes"

# ── 注入 ──
inject_when_empty = true
inject_to_planner = true
inject_to_replyer = true
hook_timeout_ms = 60000
# 占位符：{nickname} {note} {used} {free} {size_limit} {stream_section}
# injection_template = """..."""          # planner / 时机判断（默认仅标题 + 记录 + 用量）
# replyer_injection_template = """..."""  # replyer（默认与 planner 一致）
# 占位符：{nickname} {stream_note} {stream_used} {stream_free} {stream_size_limit}
# stream_injection_section = """..."""

# ── 压缩 ──
max_compact_attempts = 3
compact_model = "replyer"
compact_temperature = 0.3
compact_max_tokens = 0          # 0 = 自动，即 32768

# ── 写入整理 ──
llm_rewrite_writes = true
rewrite_model = "replyer"
rewrite_temperature = 0.3
rewrite_max_tokens = 0          # 0 = 自动，即 32768
max_rewrite_attempts = 3
# 占位符：{nickname} {personality} {reply_style} {note_scope} {size_limit} {used} {note}
# compact_prompt_template = """..."""
```

#### 存储与上限

**`size_limit`** — 全局演化指令字符上限（按字符计，非字节）。默认 `8192`  
**`note_file`** — 全局自我演化接口存储路径；相对路径从 MaiBot 的 `data/plugins/com.0-hz.plastic-memory/` 算起，绝对路径原样使用。默认 `my_memory.md`  
**`per_chat_size_limit`** — 本聊天流演化指令字符上限。默认 `4096`  
**`per_chat_note_folder`** — 本聊天流自我演化接口目录；每流一个 `<stream_id>.md`；相对路径的算法同上。默认 `chat_notes`。改成别的目录后，默认目录里已有的演化指令会一次搬过去；两边都有而内容不同时使用你配置的目录，另一份原样留着，日志里会写明。从自定义目录再改到别处（包括改回默认）时不会跟着搬，请停下 MaiBot 自己把文件移过去。配置的目录用不了时（建不出来，或只读、写满而搬不进去），仍用默认目录里的演化指令，日志里会写明；目录修好后重启插件即可

#### 注入

**`inject_when_empty`** — 演化指令为空时是否仍注入提示（让麦麦知道可以向接口写入指令）。默认 `true`  
**`inject_to_planner`** / **`inject_to_replyer`** — 是否在 planner / 时机判断 / replyer 中注入。默认均为 `true`  
**`hook_timeout_ms`** — 注入 Hook 处理器超时（毫秒）。默认 `60000`  
**`llm_rpc_timeout_ms`** — 后台 `llm.generate`（rewrite / compact）的 cap.call RPC 超时（毫秒）。实际取 `max(llm_rpc_timeout_ms, hook_timeout_ms)`；默认 `120000`（120 秒）  
**`injection_template`** — planner / 时机判断注入模板；默认仅注入「`【{nickname}的自我回馈全局记录】` + 记录正文 + 用量」。接口说明与写入告诫改由 `append_instruction` 等工具描述承载，既减小每次请求的注入体积，也避免过度修辞触发小模型的内容安全拦截  
**`replyer_injection_template`** — replyer 专用注入模板；replyer 无工具调用能力，默认与 planner 一致，仅注入记录正文供参考  
**`stream_injection_section`** — 本聊天流记录子模板，渲染后填入 `{stream_section}`；占位符含 `{nickname}`

模板字符串较长，完整默认值见仓库内 `config.default.toml`。

#### 压缩

**`max_compact_attempts`** — 一次压缩最多调用模型几次（含第一次）：结果仍超限时，拿结果接着压。默认 `3`  
**`compact_model`** — 压缩使用的 LLM 任务名。默认 `replyer`  
**`compact_temperature`** — 压缩采样温度。默认 `0.3`  
**`compact_max_tokens`** — 压缩 `max_tokens`；`0` 表示自动，即 `32768`。默认 `0`  
**`compact_prompt_template`** — 压缩时发给 LLM 的提示词模板（默认引导输出精炼 Markdown，保留标题/列表结构）。标记的要求由插件自动接在模板后面，不用写进模板

#### 写入整理

**`llm_rewrite_writes`** — `append_instruction` / `rewrite_instruction` 写入前是否经 LLM 整理。默认 `true`（v0.3.0 起；升级后行为变化，若需原样落盘请设为 `false`）  
**`rewrite_model`** — 写入整理使用的 LLM 任务名。默认 `replyer`  
**`rewrite_temperature`** — 写入整理采样温度。默认 `0.3`  
**`rewrite_max_tokens`** — 写入整理 `max_tokens`；`0` 表示自动，即 `32768`（与 compact 相同）。默认 `0`  
**`max_rewrite_attempts`** — LLM 返回空时的重试次数；仍失败则回退原始参数合并。默认 `3`  
**`rewrite_prompt_template`** — 写入整理时发给 LLM 的提示词模板（默认引导输出 Markdown 正文，勿用代码块包裹整篇）。标记的要求由插件自动接在模板后面，不用写进模板

---

## 工作原理

注入靠两个 Hook：

- `maisaka.planner.before_request` — planner 主流程与时机判断
- `maisaka.replyer.before_model_request` — replyer

插件读取全局与本聊天流的演化指令，合成一条 `user` 消息，插在最后一条 `system` 消息之后。聊天流 id 从 Hook 上下文里的 `session_id` 解析。

压缩时会读取 `bot.nickname`、`personality.personality`、`personality.reply_style`，让 LLM 以麦麦的身份重写演化指令。

### 压缩时的 `max_tokens`

- **`compact_max_tokens = 0`** — 自动，即 `32768`：给推理模型的 reasoning token 留足余量；再大，不少服务商会拒绝整个请求
- **`compact_max_tokens > 0`** — 原样使用你填的数。模型的输出上限低于 `32768` 而请求被拒时，填它的真实上限（`rewrite_max_tokens` 同理）

`max_tokens` 小于 `size_limit` 时日志会告警：压缩结果可能写不完整，请调大它或调小 `size_limit`。

输出写到一半被截断时没有结束标记，这次回答不算压缩结果。日志里反复出现「不算压缩结果」时：填过较小的 `compact_max_tokens` 的，先调大或改回 `0`；否则换一个模型（`compact_model`）；自己改过 `compact_prompt_template` 的，再看看里面有没有和标记的要求冲突的话。

---

## 常见问题

> **演化指令存在哪？**

在 MaiBot 的数据目录 `data/plugins/com.0-hz.plastic-memory/` 里（完整路径见启动日志「演化指令插件已加载」那一行），更新或重装插件不会动它：

- 全局：`my_memory.md`（可用 `note_file` 改路径）
- 本聊天流：`chat_notes/` 下，每个聊天流一个文件（可用 `per_chat_note_folder` 改目录）

可以直接用编辑器修改，存成 UTF-8，下一次请求就会用上。

0.4.11 及更早放在插件目录里，新版本第一次启动时连同 `.bak` 等一起搬过去。两边都有而内容不同时使用数据目录里的，插件目录里的那份原样留着；搬不过去时照旧用插件目录里的，下次启动再搬。两种情况日志里都会写明。

> **想换回 0.4.11 或更早的版本？**

先把插件换成旧版本，再停下 MaiBot，把 `data/plugins/com.0-hz.plastic-memory/` 里的全部文件（连同 `.bak` 等）移回插件目录，同名的覆盖掉（`note_file`、`per_chat_note_folder` 改过、设置又跟着旧目录没了的，先填回去），再启动：旧版本只在那里找。先移文件的话，新版本一启动又会搬走。

> **演化指令被改坏了，怎么找回？**

旁边最多有两份旧的：`<文件名>.bak` 是上一次 `rewrite_instruction` 覆盖之前的内容，`<文件名>.precompact` 是上一次压缩之前的内容。把需要的那份复制回原名即可，下一次请求就会用上，无需重启。各只留一代：`.bak` 在下一次覆盖时换掉，`.precompact` 在下一次压缩时换掉。

> **旁边多了一个 `.broken-…` 文件？**

演化指令文件不是有效的 UTF-8（例如用别的编码保存过）。插件照样读取，读不出的字节显示为 `�`，原文件原样留在这个 `.broken-…` 里。把它转成 UTF-8 编码存回原名即可恢复，之后可以删掉它。

> **全局和本聊天流自我演化接口有什么区别？**

全局接口在所有聊天里都会注入其演化指令；本聊天流接口只在对应聊天流里出现，适合写入与该群/私聊相关的演化指令。

> **为什么 8192 字符的文件更大？**

`size_limit` 按**字符**计。中文 UTF-8 编码下每字约 3 字节，文件字节数大于字符数是正常现象。

> **压缩会死循环吗？**

不会。有 `max_compact_attempts` 上限；多次仍超限也会写入目前最短的结果后停止。

---

## 许可证

MIT
