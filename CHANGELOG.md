# Changelog

本文件记录 MaiBot-plastic-memory-plugin（可塑性记忆）的版本变更。

格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/)，
版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

## [Unreleased]

## [0.4.10] - 2026-12-25

### 修复

- 模型的拒答通常不再顶掉麦麦刚写下的短内容。写入整理现在要求模型把结果放在 `<polished>` 与 `</polished>` 之间，只取这中间的文字：拒答、闲聊、被截断的输出通常没有完整的一对标记，原样写入的正文留着，日志里记一行；写在两个标记之间的拒答仍会被收下。此前只看长度（不到原文的一半才不算），原文较短时拒答就成了演化指令，而追加的内容没有备份
- 标记外面的话（「好的，整理如下」、混进回答的思考、代码块围栏）不再写进演化指令

### 变更

- 标记的要求由插件接在 `rewrite_prompt_template` 后面，自定义的模板不用改
- 整理结果比原文短很多时也算数，不再按长度丢弃
- 正文自己写着这两个标记时不做整理，原样保留
- 新增 `docs/limitations.md`，列出已知问题

## [0.4.9] - 2026-12-25

### 修复

- 写入中途失败（磁盘写满、断电、进程被杀、文字无法编码）不再把演化指令变成空的或半截：先写在旁边、落盘后再换上去，文件权限不变
- 不是有效 UTF-8 的演化指令文件不再让注入和三个工具一直停摆：读不出的字节显示为 `�`，原文件另存为 `<文件名>.broken-<编号>`，日志里记一行
- `rewrite_instruction` 覆盖之前，原来的那份留成 `<文件名>.bak`；覆盖与随后的整理算同一次替换，`.bak` 是覆盖之前的内容。压缩换掉整份演化指令之前，原来的那份另外留成 `<文件名>.precompact`，超限覆盖触发的压缩顶不掉 `.bak`。两份都只留一代
- 压缩返回不到 `size_limit` 的 10%（拒答、一句「已完成」）时不算压缩结果：演化指令保持原样，日志里记一行。此前任何更短的回答都会成为新的演化指令
- 写入整理返回不到被换掉那段的一半时不算整理结果：原样写入的正文留着，日志里记一行。此前再长的内容也会被一句拒答顶掉
- 自定义的 `per_chat_note_folder` 从启动起就生效。此前每次启动都仍写进默认的 `chat_notes`；这些文件会在对应聊天流第一次用到时搬到你配置的目录。两边都有时使用你配置的目录，默认目录里的那份原样留着，日志里会写明
- `per_chat_note_folder` 用不了时插件照常加载，全局演化指令照常注入；目录建不出来，或只读、写满而搬不进去的聊天流，仍用默认目录里的那份
- `compact_instructions` 压完仍超限时不再只说「压缩完成」，会写明是没压成还是只压短了一些
- 整理 `append_instruction` 写入的内容时，换掉的是刚写入的那一段，不再误换前面碰巧相同的文字

### 变更

- `compact_max_tokens` / `rewrite_max_tokens` 为 `0` 时自动得出的值最多 `32768`（此前全局为 65536，重试时翻倍到 524288），重试的翻倍也到此为止，到顶后不再用同一个数重试；你自己填的数不受限。不少服务商会拒绝过大的 `max_tokens`，压缩与整理因此次次失败
- 工具说明与报错只提 `content`，并把它声明为必填：宿主会去掉没声明的参数，用 `instruction`、`note`、`text` 传的正文到不了插件
- manifest 兼容上限：宿主 `max_version` 1.3.99 → **1.5.99**，SDK `max_version` 2.14.99 → **2.24.99**。插件测试在 SDK 2.24.0 上通过；宿主 1.4.11 与 1.5.0 的接口按源码核对，本版尚未实机运行

## [0.4.8] - 2026-10-16

### 变更

- manifest 兼容上限改为实际验证过的范围：宿主 `max_version` 1.99.99 → **1.3.99**，SDK `max_version` 2.99.99 → **2.14.99**（宿主 1.3.8 + SDK 2.12.0 上实际运行，SDK 2.14.0 上测试通过）。插件仓库审核不再接受「永远兼容」式的上限（Mai-with-u/plugin-repo#808）

## [0.4.7] - 2026-10-14

### 变更

- 宿主最低版本升至 **1.2.5**：compact / rewrite 的 LLM 调用按 `task_name` / `model_name` 路由，宿主 1.2.5 才在公开 LLM 能力中区分二者；更早的宿主会忽略 `task_name`、把 `model_name` 当任务名解析，导致调用落到错误的任务。SDK 仍为 **≥2.8.1**

## [0.4.6] - 2026-09-20

### 修复

- compact / rewrite 的 LLM 调用改为按 Host 任务名走 `task_name`，具体模型走 `model_name`。SDK 2.8.1 会默认附带 `task_name="utils"`，若再把 `replyer`/`planner` 放进 `model`，Host 会当成具体模型名并报「未找到名为 … 的模型」

## [0.4.5] - 2026-08-19

### 修复

- 兼容 MaiBot 1.2.0 的 Item-first planner / replyer Hook 载荷，同时保留旧版 `messages` 载荷支持

## [0.4.4] - 2026-08-01

### 变更

- 将带注释的配置模板改为 `config.default.toml`，运行期 `config.toml` 不再入库
- 在 `create_plugin` / `on_load` 中从模板补齐或恢复 Runner 生成的空壳配置

## [0.4.3] - 2026-07-20

### 新增

- `[memory] llm_rpc_timeout_ms`：后台 `llm.generate`（rewrite / compact）的 cap.call RPC 超时（毫秒），默认 120000；实际取 `max(本值, hook_timeout_ms)`；compact 此前未传超时会命中 Host 30s 默认；`config_version` 升至 1.6.0

## [0.4.2] - 2026-07-11

### 修复

- WebUI 清空可选数值 / 布尔字段时按默认值处理，避免空字符串触发 pydantic 校验错误

## [0.4.1] - 2026-07-10

### 变更

- 默认 compact / rewrite prompt 以具名 AI 生命体的「可塑性记忆」模块自居；旧身份表述保留为 legacy，已有默认配置自动跟随

## [0.4.0] - 2026-07-03

### 变更

- 注入块去掉冗长自我演化前言，仅保留【自我回馈全局/本聊天流记录】标题、正文与用量计数
- 接口指引与写入注意仅保留在 append / rewrite / compact 工具描述中，缩小每次请求体积
- 旧冗长默认模板保留为 legacy；`config_version` 升至 1.5.0

## [0.3.3] - 2026-06-27

### 变更

- rewrite / compact 默认模板引导结构化 Markdown（面向 `.md` 记忆文件），同时禁止围栏代码块包裹

## [0.3.2] - 2026-06-27

### 变更

- append / rewrite 先立即落盘原始内容，再由 replyer 异步润色，避免同步 `cap.call` 重试触发 `plugin.invoke_tool` 60s 超时

## [0.3.1] - 2026-06-27

### 修复

- 阻止 Host 上下文泄漏进 LLM rewrite prompt
- 空写入护栏、非阻塞 compact 与安全回写、读取错误时部分注入
- 明确 LLM 回退提示；`NoteStore` I/O 错误完整上浮

## [0.3.0] - 2026-06-27

### 变更

- 默认通过 replyer 归一化 append / rewrite 写入（`llm_rewrite_writes`），带重试与合并回退
- compact / rewrite 模型改为 replyer；`content` 可选
- 运行时代码中剩余「便利贴」用语替换为「演化指令」

## [0.2.0] - 2026-06-27

### 变更

- 提示与文档改以「自我演化接口 / 演化指令」表述，替代便利贴语义
- `append_note` / `rewrite_note` / `compact_notes` 重命名为 `append_instruction` / `rewrite_instruction` / `compact_instructions`，运行时迁移旧模板

## [0.1.9] - 2026-06-13

### 修复

- 升级时不再剥离配置键，避免 Runner 清空 `config.toml`
- 1.2.0 烘焙值仅在运行时解析；WebUI 重置后恢复带注释的 `config.default.toml`

## [0.1.8] - 2026-06-13

### 修复

- 持久化配置时省略 `None`，兼容 tomlkit

## [0.1.7] - 2026-06-13

### 变更

- 未设置的配置字段跟随代码默认值，便于升级改内置值而无需用户改 `config.toml`
- 从 1.2.0 迁移时保留用户自定义项

## [0.1.6] - 2026-06-11

### 变更

- 拆分 replyer 注入模板（相对 planner）：去掉工具维护与次级指令表述（replyer 不能调工具或改笔记）

## [0.1.5] - 2026-06-11

### 变更

- 明确笔记为可自修改的次级指令；更新注入模板与 append / rewrite 工具描述

## [0.1.4] - 2026-06-11

### 新增

- `append_note` 支持 `insert_after_string`，在全局或流作用域笔记中按首次匹配锚定插入（默认仍追加到末尾）

## [0.1.3] - 2026-06-10

### 新增

- 按聊天流作用域的笔记（`chat_notes/`）、作用域感知工具、合并注入与 nickname 占位符

### 文档

- 精简默认 prompt 并刷新 README

## [0.1.2] - 2026-06-07

### 新增

- 添加 MIT LICENSE

## [0.1.1] - 2026-06-07

### 变更

- 更新 manifest `id` 与仓库 URL

## [0.1.0] - 2026-06-07

### 新增

- 首次发布：可自管理的粘性笔记（可塑性记忆），含 compact 鉴权与推理模型长度重试改进
