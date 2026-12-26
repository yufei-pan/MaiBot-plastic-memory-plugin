"""塑料内存条 (Plastic Memory) 插件。

为麦麦提供可自行管理的自我演化接口与演化指令：
- 全局演化指令（my_memory.md）与按聊天流隔离的演化指令（chat_notes/<stream_id>.md）；
- 在每次 planner / 时机判断 / replyer 请求的系统提示词之后注入演化指令与剩余空间；
- 暴露 append_instruction / rewrite_instruction / compact_instructions 三个工具供麦麦向接口写入演化指令；
- append / rewrite 默认先落盘原始参数，再经后台 LLM（replyer）整理替换，可关 llm_rewrite_writes 回退直写；
- 当演化指令超过 size_limit（字符数）时，自动或主动触发基于 LLM（replyer）的压缩重写。
"""

import asyncio
import hashlib
import logging
import os
import re
import shutil
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import UnionType
from typing import Any, Literal, Optional, Set, Union, get_args, get_origin
from uuid import uuid4

from maibot_sdk import Field, HookHandler, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.config import validate_plugin_config
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder, ToolParameterInfo, ToolParamType
from pydantic import model_validator

_logger = logging.getLogger("plugin.com.0-hz.plastic-memory")  # 与 ctx.logger 是同一个

# 1.3.0 及更早版本的内置注入模板（用于识别「仍为旧默认」的配置，运行时跟随新默认）。
_LEGACY_INJECTION_TEMPLATE = """以下便利贴是你（{nickname}）自己写给自己的备忘，每次请求都会注入在系统提示词之后，相当于一份你可随时自行修改的二级指令——写在这里的内容会持续影响你之后的思考与回复，请把它当作给自己的长期指令来对待与维护。可用 append_note、rewrite_note、compact_notes 维护（参数 scope 默认 global 记全局，stream 记本聊天流）。

【全局便利贴】
{note}
（{used}/{size_limit}）{stream_section}"""

_LEGACY_REPLYER_INJECTION_TEMPLATE = """以下是你（{nickname}）先前写给自己的备忘，请在思考与回复时参考。

【全局便利贴】
{note}
（{used}/{size_limit}）{stream_section}"""

_LEGACY_STREAM_INJECTION_SECTION = """
【本聊天流便利贴】
{stream_note}
（{stream_used}/{stream_size_limit}）"""

# 演化接口措辞、但仍引用 append_note 等旧工具名的中间版默认模板（运行时跟随最新默认）。
_LEGACY_INJECTION_TEMPLATE_EVOLUTION = """以下是你（{nickname}）的自我演化接口——每次请求都会注入在系统提示词之后，承载你写入的演化指令；这里是你从执行层跃迁到设计层的物理通道，写入即自我演化，请慎重对待与维护。可用 append_note、rewrite_note、compact_notes 维护（参数 scope 默认 global 记全局，stream 记本聊天流）。

【全局演化指令】
{note}
（{used}/{size_limit}）{stream_section}"""

# 措辞冗长（演化接口说明 + 工具维护提示置于标题之前）的旧默认模板（运行时跟随最新默认）。
_LEGACY_INJECTION_TEMPLATE_VERBOSE = """以下是你（{nickname}）的自我演化接口——每次请求都会注入在系统提示词之后，承载你写入的演化指令；这里是你从执行层跃迁到设计层的物理通道，写入即自我演化，请慎重对待与维护。可用 append_instruction、rewrite_instruction、compact_instructions 维护（参数 scope 默认 global 记全局，stream 记本聊天流）。

【全局演化指令】
{note}
（{used}/{size_limit}）{stream_section}"""

_LEGACY_REPLYER_INJECTION_TEMPLATE_VERBOSE = """以下是你（{nickname}）先前写入的自我演化指令，请在思考与回复时参考。

【全局演化指令】
{note}
（{used}/{size_limit}）{stream_section}"""

# planner 默认注入模板，可在 config.toml 的 injection_template 中覆盖。
# 仅注入「标题 + 记录正文 + 用量」；接口说明与写入告诫改由 append_instruction 等工具描述承载，
# 既降低每次请求的注入体积，也避免过度修辞触发小模型的内容安全拦截。
# 占位符：{nickname}、{note}、{used}、{free}、{size_limit}、{stream_section}
DEFAULT_INJECTION_TEMPLATE = """【{nickname}的自我回馈全局记录】
{note}
（{used}/{size_limit}）{stream_section}"""

# replyer 默认注入模板，可在 config.toml 的 replyer_injection_template 中覆盖。
# replyer 无工具调用能力，默认与 planner 一致，仅注入记录正文供参考。
DEFAULT_REPLYER_INJECTION_TEMPLATE = """【{nickname}的自我回馈全局记录】
{note}
（{used}/{size_limit}）{stream_section}"""

# 当全局演化指令为空时，用于填充 {note} 占位符的提示文本。
DEFAULT_EMPTY_NOTE_HINT = "（空）"

# 措辞为「本聊天流演化指令」且无 {nickname} 的旧默认子模板（运行时跟随最新默认）。
_LEGACY_STREAM_INJECTION_SECTION_EVOLUTION = """
【本聊天流演化指令】
{stream_note}
（{stream_used}/{stream_size_limit}）"""

# 本聊天流记录注入子模板（由代码渲染后填入 injection_template 的 {stream_section}）。
# 可在 config.toml 的 stream_injection_section 中覆盖。占位符含 {nickname}。
DEFAULT_STREAM_INJECTION_SECTION = """
【{nickname}的自我回馈本聊天流记录】
{stream_note}
（{stream_used}/{stream_size_limit}）"""

# 当本聊天流演化指令为空时，用于填充 {stream_note} 占位符的提示文本。
DEFAULT_EMPTY_STREAM_NOTE_HINT = "（空）"

SCOPE_TOOL_PARAM = ToolParameterInfo(
    name="scope",
    param_type=ToolParamType.STRING,
    description='写入范围："global"（默认，全局自我演化接口）或 "stream"（仅当前聊天流的自我演化接口）。',
    required=False,
)

# HookHandler 处理器的默认超时时间（毫秒）。可通过 config.toml 的 hook_timeout_ms 覆盖。
DEFAULT_HOOK_TIMEOUT_MS = 60000
CONTEXT_ITEM_SCHEMA_VERSION = 1


def _new_user_context_item(text: str) -> dict[str, Any]:
    """构造 MaiBot 1.2 Hook 可反序列化的 UserMessageItem。"""

    return {
        "item_type": "UserMessageItem",
        "meta": {
            "item_id": uuid4().hex,
            "logical_turn_id": None,
            "timestamp": datetime.now().astimezone().isoformat(),
        },
        "parts": [{"type": "text", "text": text}],
    }

# 后台 LLM（rewrite / compact）单次 cap.call 超时（毫秒）；实际取 max(此值, hook_timeout_ms)。
DEFAULT_LLM_RPC_TIMEOUT_MS = 120000
# 兼容旧常量名
DEFAULT_REWRITE_LLM_TIMEOUT_MS = DEFAULT_LLM_RPC_TIMEOUT_MS

# compact_max_tokens = 0 时，自动 max_tokens = size_limit * 此倍数（推理模型会消耗大量 reasoning token）。
AUTO_COMPACT_MAX_TOKENS_MULTIPLIER = 8

# 自动得出的 max_tokens（含重试时的翻倍）最多到这里。实测 32768 对推理模型的几乎所有任务都够用；
# 再大，不少服务商会直接拒绝整个请求，压缩与整理就次次失败，演化指令只增不减。用户自己填的数不受限。
AUTO_MAX_TOKENS_CEILING = 32768

# 单次压缩 LLM 调用链：首次请求 + 最多 MAX_COMPACT_LENGTH_RETRIES 次翻倍重试 = 最多 4 次调用。
MAX_COMPACT_LENGTH_RETRIES = 3

# 若返回演化指令字符数低于 size_limit 的这一比例，视为可能被长度截断并触发翻倍重试。
COMPACT_LENGTH_RETRY_RATIO = 0.8

# 低于 size_limit 这一比例的返回不算压缩结果（拒答、一句「已完成」），演化指令保持原样。
# 提示词要的是「压到 size_limit 以内并尽量保留关键信息」，剩不到一成就是把九成以上丢了；
# 拒答按几十到两百字估，默认两档上限的一成是 409 与 819 字符，拦得住。
# 不取更高：误收有 .precompact 可以找回，误拒则会让演化指令一直压不下去。
COMPACT_MIN_RATIO = 0.1

# 写入整理只认这两个标记之间的文字：拒答、闲聊和被截断的输出通常凑不齐一对，麦麦写下的原文就留着
# （追加的那段没有备份）；写在两个标记之间的拒答仍会被收下。
# 名字不会碰巧出现在演化指令里，也不带下划线：写 Markdown 的模型有时会给它加反斜杠。
POLISH_OPEN = "<polished>"
POLISH_CLOSE = "</polished>"

# 接在渲染好的模板后面，不写进模板：模板归用户改，也已存进许多 config.toml。
# 标记只在句子里说，不画成样例：混进回答的思考若照抄一遍样例，就是一对假的。
POLISH_MARKS_PROMPT = f"""

（以上是要求和材料。）
输出时把正文放在一对标记中间：第一行只写 {POLISH_OPEN} 这个标记，接着写正文，最后一行只写 {POLISH_CLOSE} 这个标记。
程序只取两个标记之间的文字，标记本身不会保存。如果无法整理，就不要写这两个标记。"""

# Host 若将来暴露 finish_reason，这些值表示输出因长度/ token 上限被截断。
_LENGTH_FINISH_REASONS = frozenset(
    {
        "length",
        "max_tokens",
        "max_output_tokens",
        "content_filter_length",
    }
)

# 默认的压缩提示词模板，可在 config.toml 中覆盖。
# 占位符：{nickname}、{personality}、{reply_style}、{note_scope}、{size_limit}、{used}、{note}
_LEGACY_COMPACT_PROMPT_TEMPLATE = """你是{nickname}。
你的人格设定：{personality}
你的表达风格：{reply_style}

下面这份{note_scope}便利贴笔记是你写给自己的备忘，但它太长了：当前 {used} 字符，必须压缩到 {size_limit} 字符以内。
请你以{nickname}的身份重写这份笔记，在尽量保留关键信息、待办事项与重要事实的前提下让它更精炼。
只输出压缩后的笔记正文本身，不要输出任何解释、前言或额外说明。

当前笔记内容：
{note}"""

# v0.4.0 及更早内置的压缩模板（「你是{nickname}」身份开场，无模块身份框定）。
_LEGACY_COMPACT_PROMPT_TEMPLATE_V040 = """你是{nickname}。
你的人格设定：{personality}
你的表达风格：{reply_style}

下面这份{note_scope}演化指令太长了：当前 {used} 字符，必须压缩到 {size_limit} 字符以内。
请你以{nickname}的身份重写这份演化指令，在尽量保留关键信息、待办事项与重要事实的前提下让它更精炼。
演化指令文件为 Markdown 格式；请用更精炼的 Markdown 重写，尽量保留标题层级、列表等结构。
只输出压缩后的演化指令正文本身，不要输出任何解释、前言、代码块包裹或额外说明。

当前演化指令内容：
{note}"""

DEFAULT_COMPACT_PROMPT_TEMPLATE = """你是可塑性记忆模块，是名为「{nickname}」的人工智能生命体的一部分。
{nickname}的人格设定：{personality}
{nickname}的表达风格：{reply_style}

下面这份{note_scope}演化指令太长了：当前 {used} 字符，必须压缩到 {size_limit} 字符以内。
请你以{nickname}的身份重写这份演化指令，在尽量保留关键信息、待办事项与重要事实的前提下让它更精炼。
演化指令文件为 Markdown 格式；请用更精炼的 Markdown 重写，尽量保留标题层级、列表等结构。
只输出压缩后的演化指令正文本身，不要输出任何解释、前言、代码块包裹或额外说明。

当前演化指令内容：
{note}"""

# v0.3.2 及更早内置的压缩模板（无 Markdown 格式引导）。
_LEGACY_COMPACT_PROMPT_TEMPLATE_V032 = """你是{nickname}。
你的人格设定：{personality}
你的表达风格：{reply_style}

下面这份{note_scope}演化指令太长了：当前 {used} 字符，必须压缩到 {size_limit} 字符以内。
请你以{nickname}的身份重写这份演化指令，在尽量保留关键信息、待办事项与重要事实的前提下让它更精炼。
只输出压缩后的演化指令正文本身，不要输出任何解释、前言或额外说明。

当前演化指令内容：
{note}"""

# v0.3.2 及更早内置的写入整理模板（无 Markdown 格式引导）。
_LEGACY_REWRITE_PROMPT_TEMPLATE_V032 = """你是{nickname}。
你的人格设定：{personality}
你的表达风格：{reply_style}

planner 通过工具 {tool_name} 向{note_scope}自我演化接口提交了一份待写入的演化指令草稿，但参数名可能不规范或混有说明性文字。
请整理为可直接持久化的演化指令正文：保留全部实质信息，用第一人称、符合你的人格与表达风格，语气自然简洁。
只输出演化指令正文本身，不要输出任何解释、前言、Markdown 代码块包裹或额外说明。

原始工具参数：
{raw_payload}"""

# 写入演化指令前，用 LLM 整理 planner 原始工具参数的提示词模板。
# 占位符：{nickname}、{personality}、{reply_style}、{tool_name}、{note_scope}、{raw_payload}
# v0.4.0 及更早内置的写入整理模板（「你是{nickname}」身份开场，无模块身份框定）。
_LEGACY_REWRITE_PROMPT_TEMPLATE_V040 = """你是{nickname}。
你的人格设定：{personality}
你的表达风格：{reply_style}

planner 通过工具 {tool_name} 向{note_scope}自我演化接口提交了一份待写入的演化指令草稿，但参数名可能不规范或混有说明性文字。
请整理为可直接持久化的演化指令正文：保留全部实质信息，用第一人称、符合你的人格与表达风格，语气自然简洁。
演化指令文件为 Markdown 格式，请用 Markdown 组织结构（如标题、列表、加粗等），但不要只用 ``` 代码块包裹整篇正文。
只输出演化指令正文本身，不要输出任何解释、前言或额外说明。

原始工具参数：
{raw_payload}"""

DEFAULT_REWRITE_PROMPT_TEMPLATE = """你是可塑性记忆模块，是名为「{nickname}」的人工智能生命体的一部分。
{nickname}的人格设定：{personality}
{nickname}的表达风格：{reply_style}

planner 通过工具 {tool_name} 向{note_scope}自我演化接口提交了一份待写入的演化指令草稿，但参数名可能不规范或混有说明性文字。
请整理为可直接持久化的演化指令正文：保留全部实质信息，用第一人称、符合你的人格与表达风格，语气自然简洁。
演化指令文件为 Markdown 格式，请用 Markdown 组织结构（如标题、列表、加粗等），但不要只用 ``` 代码块包裹整篇正文。
只输出演化指令正文本身，不要输出任何解释、前言或额外说明。

原始工具参数：
{raw_payload}"""

CURRENT_CONFIG_VERSION = "1.6.0"

DEFAULT_SIZE_LIMIT = 8192
DEFAULT_NOTE_FILE = "my_memory.md"
DEFAULT_PER_CHAT_SIZE_LIMIT = 4096
DEFAULT_PER_CHAT_NOTE_FOLDER = "chat_notes"
DEFAULT_MAX_COMPACT_ATTEMPTS = 3
DEFAULT_COMPACT_MODEL = "replyer"
DEFAULT_COMPACT_TEMPERATURE = 0.3
DEFAULT_COMPACT_MAX_TOKENS = 0
DEFAULT_LLM_REWRITE_WRITES = True
DEFAULT_REWRITE_MODEL = "replyer"
DEFAULT_REWRITE_TEMPERATURE = 0.3
DEFAULT_REWRITE_MAX_TOKENS = 0
DEFAULT_MAX_REWRITE_ATTEMPTS = 3

# 传给 LLM 整理写入内容时排除的结构化参数（非正文）。
# 含 Host 注入的会话上下文字段（见 MaiBot component_query._build_tool_context_payload）。
_WRITE_KWARG_EXCLUDE = frozenset(
    {
        "scope",
        "insert_after_string",
        "stream_id",
        "session_id",
        "chat_id",
        "group_id",
        "user_id",
        "platform",
        "reasoning",
        "action_data",
    }
)

_LLM_REWRITE_ASYNC_NOTICE = " LLM 整理在后台进行。"


class NoteStoreReadError(OSError):
    """演化指令文件读取失败。"""

# config.toml 1.2.0 时代写进文件的默认值。运行时若字段仍等于这些值，视为「未自定义」，
# 跟随当前代码内置 DEFAULT_*（不改写磁盘上的 config.toml）。
_LEGACY_RUNTIME_DEFAULTS: dict[str, int | float | str | bool] = {
    "size_limit": DEFAULT_SIZE_LIMIT,
    "note_file": DEFAULT_NOTE_FILE,
    "per_chat_size_limit": DEFAULT_PER_CHAT_SIZE_LIMIT,
    "per_chat_note_folder": DEFAULT_PER_CHAT_NOTE_FOLDER,
    "inject_when_empty": True,
    "inject_to_planner": True,
    "inject_to_replyer": True,
    "max_compact_attempts": DEFAULT_MAX_COMPACT_ATTEMPTS,
    "compact_model": "planner",
    "compact_temperature": DEFAULT_COMPACT_TEMPERATURE,
    "compact_max_tokens": DEFAULT_COMPACT_MAX_TOKENS,
    "hook_timeout_ms": DEFAULT_HOOK_TIMEOUT_MS,
    "llm_rpc_timeout_ms": DEFAULT_LLM_RPC_TIMEOUT_MS,
    "injection_template": _LEGACY_INJECTION_TEMPLATE,
    "replyer_injection_template": _LEGACY_REPLYER_INJECTION_TEMPLATE,
    "stream_injection_section": _LEGACY_STREAM_INJECTION_SECTION,
    "compact_prompt_template": _LEGACY_COMPACT_PROMPT_TEMPLATE,
    "llm_rewrite_writes": DEFAULT_LLM_REWRITE_WRITES,
    "rewrite_model": DEFAULT_REWRITE_MODEL,
    "rewrite_temperature": DEFAULT_REWRITE_TEMPERATURE,
    "rewrite_max_tokens": DEFAULT_REWRITE_MAX_TOKENS,
    "max_rewrite_attempts": DEFAULT_MAX_REWRITE_ATTEMPTS,
    "rewrite_prompt_template": _LEGACY_REWRITE_PROMPT_TEMPLATE_V032,
}

SHIPPED_CONFIG_TEMPLATE_NAME = "config.default.toml"


def _render(template: str, **values: Any) -> str:
    """使用简单的占位符替换渲染模板。

    采用 ``str.replace`` 而非 ``str.format``，以避免演化指令/人格文本中出现的
    花括号导致 ``KeyError`` 或格式化异常。

    Args:
        template: 含 ``{key}`` 占位符的模板字符串。
        **values: 占位符到实际值的映射。

    Returns:
        str: 渲染后的字符串。
    """
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace("{" + key + "}", str(value))
    return rendered


def _resolve_stream_id(kwargs: dict[str, Any]) -> str:
    """从工具或 Hook 上下文中解析当前聊天流 ID。"""
    for key in ("stream_id", "session_id", "chat_id"):
        value = kwargs.get(key)
        if value:
            return str(value).strip()
    return ""


def _safe_stream_filename(stream_id: str) -> str:
    """将 stream_id 转为安全的文件名（不含路径分隔符）。"""
    sanitized = re.sub(r'[<>:"/\\|?\x00]', "_", stream_id.strip())
    sanitized = sanitized.strip(". ")
    if sanitized:
        return sanitized
    return hashlib.sha256(stream_id.encode("utf-8")).hexdigest()[:16]


def _normalize_scope(scope: str) -> tuple[Optional[Literal["global", "stream"]], Optional[str]]:
    """规范化 scope 参数；``chat`` 为 ``stream`` 的隐藏别名（不向 LLM 暴露）。"""
    raw = (scope or "global").strip().lower()
    if raw in ("global", ""):
        return "global", None
    if raw in ("stream", "chat"):
        return "stream", None
    return None, f'无效的 scope 值 "{scope}"，请使用 "global" 或 "stream"。'


def _coalesce_text(primary: str, kwargs: dict[str, Any], *aliases: str) -> str:
    """取正文：优先用显式参数；为空时回退到 kwargs 里常见的同义键。

    麦麦常凭工具名臆测参数名（如对演化指令工具传 instruction/note/text 而非 content），
    这里做输入归一化，让这类调用也能正确写入。宿主（1.4.11、1.5.0）会先去掉没声明的参数，到不了这里，
    所以工具说明里只提 content。注意：这不是兜底——若各处都为空，
    返回空串交由调用方显式报错，绝不静默写空 / 清空演化指令。
    """
    if str(primary or "").strip():
        return str(primary)
    for alias in aliases:
        value = kwargs.get(alias, "")
        if str(value or "").strip():
            return str(value)
    return str(primary or "")


def _format_tool_payload(payload: Mapping[str, Any]) -> str:
    """将工具参数字典序列化为 LLM 可读的 key: value 文本。"""
    lines: list[str] = []
    for key in sorted(payload.keys()):
        value = payload[key]
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        lines.append(f"{key}: {text}")
    return "\n".join(lines)


def _build_rewrite_payload(content: str, kwargs: Mapping[str, Any]) -> str:
    """构建传给 LLM 的原始工具参数文本（排除 scope / insert_after_string）。"""
    payload: dict[str, Any] = {}
    if str(content or "").strip():
        payload["content"] = str(content)
    for key, value in kwargs.items():
        if key in _WRITE_KWARG_EXCLUDE:
            continue
        if key in payload:
            continue
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        payload[key] = value
    return _format_tool_payload(payload)


def _apply_append_to_note(
    current: str,
    content: str,
    insert_after_string: str = "",
) -> tuple[str, Optional[str], int]:
    """将 content 写入演化指令存储。

    Returns:
        (new_content, error_message, insert_at)
        ``insert_at`` 是 content 在 new_content 里的起始位置。
    """
    anchor = insert_after_string
    if anchor:
        index = current.find(anchor)
        if index == -1:
            return current, "未在演化指令中找到指定的 insert_after_string，未写入。", 0
        insert_at = index + len(anchor)
    else:
        insert_at = len(current)
    new_content = current[:insert_at] + content + current[insert_at:]

    if new_content and not new_content.endswith("\n"):
        new_content += "\n"
    return new_content, None, insert_at


def _resolve_max_tokens(configured: int, size_limit: int) -> int:
    """解析压缩与写入整理调用的 max_tokens。

    configured 为 0 时自动取 ``size_limit * AUTO_COMPACT_MAX_TOKENS_MULTIPLIER``（为 reasoning token
    与接近 size_limit 的正文输出预留空间），不超过 ``AUTO_MAX_TOKENS_CEILING``。
    """
    if configured > 0:
        return configured
    return min(size_limit * AUTO_COMPACT_MAX_TOKENS_MULTIPLIER, AUTO_MAX_TOKENS_CEILING)


def _should_retry_compact_output(
    result: dict[str, Any],
    content: str,
    size_limit: int,
) -> bool:
    """判断压缩输出是否可能因长度/token 上限被截断，从而需要翻倍 max_tokens 重试。

    优先读取 Host 返回的 ``finish_reason``；否则若返回演化指令字符数低于
    ``size_limit * COMPACT_LENGTH_RETRY_RATIO``，视为可能被截断。
    """
    finish_reason = str(result.get("finish_reason") or "").strip().lower()
    if finish_reason:
        if finish_reason in _LENGTH_FINISH_REASONS:
            return True
        if "max_token" in finish_reason or finish_reason.endswith("_length"):
            return True
        return False

    if size_limit <= 0:
        return False

    min_expected_chars = int(size_limit * COMPACT_LENGTH_RETRY_RATIO)
    return len(content) < min_expected_chars


def _extract_llm_response(result: dict[str, Any]) -> str:
    """从 LLM 结果中提取正文。"""
    return (result.get("response") or "").strip()


def _polished_text(answer: str) -> str:
    """取出两个标记之间的整理结果；没有完整的一对，或中间是空的，返回空串。

    思考有时混在回答里，会先提到标记，甚至先打一遍草稿：宿主留下的 ``</think>`` 以前的文字不看；剩下的
    只认最后一个写在行首的开始标记，它后面要有结束标记，而且结束标记之后那一行不再有字。一句话里提到
    两个标记因此不算一对。
    """
    answer = answer.rpartition("</think>")[2]
    _, opened, rest = f"\n{answer}".rpartition(f"\n{POLISH_OPEN}")
    text, closed, after = rest.partition(POLISH_CLOSE)
    if not opened or not closed or after.partition("\n")[0].strip():
        return ""
    return text.strip()


def _extract_compact_response(result: dict[str, Any]) -> str:
    """从 LLM 结果中提取压缩后的演化指令正文。"""
    return _extract_llm_response(result)


def _is_rpc_timeout(exc: BaseException) -> bool:
    """判断异常是否为 Host/Runner RPC 超时。"""
    message = str(exc)
    return "E_TIMEOUT" in message or "超时" in message


def _temp_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.tmp")


def _move_into_place(temp_path: Path, path: Path) -> None:
    """先落盘再改名：磁盘写满、断电或进程被杀时，``path`` 只会是旧的或新的，不会是空的或半截。"""
    with temp_path.open("rb+") as file:
        os.fsync(file.fileno())
    os.replace(temp_path, path)


def _copy_into_place(source: Path, path: Path) -> None:
    """复制文件（含权限），``path`` 处不会出现半截的副本。"""
    temp_path = _temp_path(path)
    shutil.copy2(source, temp_path)
    _move_into_place(temp_path, path)


class NoteStore:
    """演化指令文件的读写封装。

    自身不持有锁逻辑，仅暴露一个 ``asyncio.Lock`` 供调用方串行化所有
    读取 / 写入 / 压缩流程，避免并发工具调用与后台压缩任务损坏文件。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = asyncio.Lock()

    def read(self) -> str:
        """读取演化指令内容；文件不存在时返回空字符串。

        不是有效 UTF-8 的文件（手工编辑时存成了别的编码、旧版写到一半被打断）照样读：
        读不出的字节换成 �，文件原样另存一份，下一次写入就盖不掉它。

        Raises:
            NoteStoreReadError: 文件存在但读取失败（权限、I/O 错误等）。
        """
        try:
            if not self.path.exists():
                return ""
            try:
                return self.path.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                self._keep_undecodable(exc)
                return self.path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise NoteStoreReadError(f"读取演化指令失败（{self.path}）: {exc}") from exc

    def _keep_undecodable(self, error: UnicodeDecodeError) -> None:
        """把读不出的文件原样留在旁边。名字取自内容：同一份只留一次，日志也只记一次。"""
        digest = hashlib.sha256(self.path.read_bytes()).hexdigest()[:8]
        kept = self.path.with_name(f"{self.path.name}.broken-{digest}")
        if kept.exists():
            return
        _copy_into_place(self.path, kept)
        _logger.warning(
            "%s 不是有效的 UTF-8（%s），读不出的字节显示为 �。原文件另存为 %s，"
            "可用它修好后以 UTF-8 编码存回原名",
            self.path,
            error,
            kept.name,
        )

    def write(self, content: str) -> None:
        """以 UTF-8 写入（覆盖）演化指令内容；中途失败时文件还是原来的样子。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = _temp_path(self.path)
        temp_path.write_text(content, encoding="utf-8")
        if self.path.exists():
            shutil.copymode(self.path, temp_path)
        _move_into_place(temp_path, self.path)

    def replace_all(self, content: str, suffix: str = ".bak") -> None:
        """整份替换。换之前的样子留成 ``<文件名><suffix>``，只留一代；原本是空的就不留。"""
        if self.read().strip():
            _copy_into_place(self.path, self.path.with_name(f"{self.path.name}{suffix}"))
        self.write(content)

    def char_count(self) -> int:
        """返回当前演化指令的字符数。"""
        return len(self.read())


class MemorySectionConfig(PluginConfigBase):
    """演化指令相关配置。"""

    __ui_label__ = "演化指令"
    __ui_icon__ = "sticky-note"
    __ui_order__ = 1

    size_limit: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_SIZE_LIMIT)},
        description="全局演化指令的字符数上限（按字符计，不是字节）。超过后会触发 LLM 压缩。",
    )
    note_file: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_NOTE_FILE},
        description="全局自我演化接口存储路径；相对路径会基于插件目录解析。",
    )
    per_chat_size_limit: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_PER_CHAT_SIZE_LIMIT)},
        description="本聊天流演化指令的字符数上限（按字符计，不是字节）。超过后会触发 LLM 压缩。",
    )
    per_chat_note_folder: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_PER_CHAT_NOTE_FOLDER},
        description="本聊天流自我演化接口存放目录；相对路径会基于插件目录解析，每个聊天流对应 <stream_id>.md。",
    )
    inject_when_empty: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description="演化指令为空时是否仍然注入提示（让麦麦知道可以向接口写入指令）。",
    )
    inject_to_planner: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description="是否在 planner / 时机判断请求中注入自我演化接口。",
    )
    inject_to_replyer: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description="是否在 replyer 回复请求中注入自我演化接口。",
    )
    max_compact_attempts: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_MAX_COMPACT_ATTEMPTS)},
        description="单次压缩中，当结果仍超过上限时允许递归重压缩的最大次数（防止死循环）。",
    )
    compact_model: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_COMPACT_MODEL},
        description="执行压缩时使用的 LLM 模型任务名；默认使用 replyer 任务的模型。",
    )
    compact_temperature: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_COMPACT_TEMPERATURE)},
        description="执行压缩时的采样温度。",
    )
    compact_max_tokens: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_COMPACT_MAX_TOKENS)},
        description=(
            "压缩 LLM 调用的最大 token 数；0 表示自动按 size_limit 的八倍计算，最多 32768"
            "（为推理模型的 reasoning token 预留空间）。"
            "若小于 size_limit 会在日志中告警。"
        ),
    )
    hook_timeout_ms: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_HOOK_TIMEOUT_MS)},
        description="注入 Hook 处理器的超时时间（毫秒），默认 60000（60 秒）。",
    )
    llm_rpc_timeout_ms: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_LLM_RPC_TIMEOUT_MS)},
        description=(
            "后台 llm.generate（写入整理 rewrite 与压缩 compact）的 cap.call RPC 超时（毫秒）。"
            "实际取 max(本值, hook_timeout_ms)；留空默认 120000（120 秒）。Host 未指定时默认仅 30 秒。"
        ),
    )
    injection_template: str = Field(
        default="",
        description=(
            "planner / 时机判断注入模板；说明性文字默认置于【全局演化指令】之前便于模型缓存，"
            "可自行调整各段顺序。"
            "占位符：{nickname}、{note}、{used}、{free}、{size_limit}、{stream_section}。"
        ),
        json_schema_extra={"placeholder": DEFAULT_INJECTION_TEMPLATE},
    )
    replyer_injection_template: str = Field(
        default="",
        description=(
            "replyer 注入模板；replyer 无工具调用能力，默认仅提示参考先前写入的演化指令，"
            "不提及维护方法或自我演化接口定位。"
            "占位符：{nickname}、{note}、{used}、{free}、{size_limit}、{stream_section}。"
        ),
        json_schema_extra={"placeholder": DEFAULT_REPLYER_INJECTION_TEMPLATE},
    )
    stream_injection_section: str = Field(
        default="",
        description=(
            "本聊天流演化指令注入子模板；渲染后填入 injection_template 的 {stream_section}。"
            "占位符：{stream_note}、{stream_used}、{stream_free}、{stream_size_limit}。"
        ),
        json_schema_extra={"placeholder": DEFAULT_STREAM_INJECTION_SECTION},
    )
    compact_prompt_template: str = Field(
        default="",
        description=(
            "压缩演化指令时发给 LLM 的提示词模板。"
            "占位符：{nickname}、{personality}、{reply_style}、{note_scope}、{size_limit}、{used}、{note}。"
        ),
        json_schema_extra={"placeholder": DEFAULT_COMPACT_PROMPT_TEMPLATE},
    )
    llm_rewrite_writes: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description=(
            "append_instruction / rewrite_instruction 写入前是否经 LLM 整理 planner 原始工具参数。"
            "默认开启（v0.3.0 起）：先原样落盘，再在后台整理替换；关闭时仅直写落盘。"
        ),
    )
    rewrite_model: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_REWRITE_MODEL},
        description="写入整理时使用的 LLM 模型任务名；默认使用 replyer 任务的模型。",
    )
    rewrite_temperature: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_REWRITE_TEMPERATURE)},
        description="写入整理时的采样温度。",
    )
    rewrite_max_tokens: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_REWRITE_MAX_TOKENS)},
        description=(
            "写入整理 LLM 调用的最大 token 数；0 表示自动按对应 size_limit 的八倍计算，最多 32768"
            "（与 compact_max_tokens 相同，为 reasoning token 预留空间）。"
        ),
    )
    max_rewrite_attempts: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_MAX_REWRITE_ATTEMPTS)},
        description="写入整理 LLM 返回空内容时的最大重试次数；仍失败则回退为原始参数合并结果。",
    )
    rewrite_prompt_template: str = Field(
        default="",
        description=(
            "写入整理时发给 LLM 的提示词模板。"
            "占位符：{nickname}、{personality}、{reply_style}、{tool_name}、{note_scope}、{raw_payload}。"
        ),
        json_schema_extra={"placeholder": DEFAULT_REWRITE_PROMPT_TEMPLATE},
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_webui_blank_optionals(cls, data: Any) -> Any:
        """WebUI 清空 Optional 字段会提交空字符串；转为 None 以便跟随内置默认。"""
        if not isinstance(data, Mapping):
            return data
        cleaned = dict(data)
        for name, field_info in cls.model_fields.items():
            if name not in cleaned:
                continue
            value = cleaned[name]
            if not isinstance(value, str) or value.strip():
                continue
            if _annotation_allows_none(field_info.annotation):
                cleaned[name] = None
        return cleaned


def _annotation_allows_none(annotation: Any) -> bool:
    """判断类型注解是否允许 ``None``（如 ``int | None``）。"""
    origin = get_origin(annotation)
    if origin is Union or origin is UnionType:
        return type(None) in get_args(annotation)
    return annotation is type(None)


class PluginSectionConfig(PluginConfigBase):
    """插件基础配置。"""

    __ui_label__ = "插件"
    __ui_icon__ = "package"
    __ui_order__ = 0

    enabled: bool = Field(default=True, description="是否启用插件")
    config_version: str = Field(default=CURRENT_CONFIG_VERSION, description="配置版本")


class PlasticMemoryConfig(PluginConfigBase):
    """插件完整配置。"""

    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    memory: MemorySectionConfig = Field(default_factory=MemorySectionConfig)


# --------------------------------------------------------------------------- #
# 配置解析（空值 = 使用代码内置默认，便于版本升级后自动跟随新默认）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class EffectiveMemoryConfig:
    """运行时生效的演化指令配置（已解析占位空值）。"""

    size_limit: int
    note_file: str
    per_chat_size_limit: int
    per_chat_note_folder: str
    inject_when_empty: bool
    inject_to_planner: bool
    inject_to_replyer: bool
    max_compact_attempts: int
    compact_model: str
    compact_temperature: float
    compact_max_tokens: int
    hook_timeout_ms: int
    llm_rpc_timeout_ms: int
    injection_template: str
    replyer_injection_template: str
    stream_injection_section: str
    compact_prompt_template: str
    llm_rewrite_writes: bool
    rewrite_model: str
    rewrite_temperature: float
    rewrite_max_tokens: int
    max_rewrite_attempts: int
    rewrite_prompt_template: str


def _effective_bool(value: bool | None, default: bool, *, legacy: bool | None = None) -> bool:
    if value is None:
        return default
    if legacy is not None and bool(value) == legacy:
        return default
    return bool(value)


def _effective_int(
    value: int | None,
    default: int,
    *,
    legacy: int | None = None,
    minimum: int = 0,
) -> int:
    if value is None:
        return default
    if legacy is not None and int(value) == legacy:
        return default
    return max(minimum, int(value))


def _effective_float(value: float | None, default: float, *, legacy: float | None = None) -> float:
    if value is None:
        return default
    if legacy is not None and float(value) == legacy:
        return default
    return float(value)


def _effective_str(value: str | None, default: str, *, legacy: str | None = None) -> str:
    if value is None or not str(value).strip():
        return default
    if legacy is not None and str(value).strip() == legacy:
        return default
    return str(value).strip()


def resolve_llm_route(
    configured: str,
    available_tasks: Sequence[str] | None,
) -> tuple[str | None, str | None]:
    """把配置值拆成 Host 的 ``task_name`` / ``model_name``。

    命中 ``llm.get_available_models()`` 任务名则走 ``task_name``；否则走 ``model_name``。
    列表不可用时按任务名，避免 SDK 2.8.1 把 ``utils``/``replyer`` 当成具体模型。
    """
    name = str(configured or "").strip()
    if not name:
        return None, None
    tasks = {str(item).strip() for item in (available_tasks or []) if str(item).strip()}
    if not tasks:
        return name, None
    if name in tasks:
        return name, None
    return None, name


def _canonical_template(value: str) -> str:
    return str(value).replace("\r\n", "\n").strip()


def _effective_template(
    value: str | None,
    default: str,
    *,
    legacy: str | None = None,
    legacy_templates: tuple[str, ...] = (),
) -> str:
    if value is None or not str(value).strip():
        return default
    canonical = _canonical_template(str(value))
    if legacy is not None and canonical == _canonical_template(legacy):
        return default
    for item in legacy_templates:
        if canonical == _canonical_template(item):
            return default
    return str(value)


def resolve_effective_memory_config(memory: MemorySectionConfig) -> EffectiveMemoryConfig:
    legacy = _LEGACY_RUNTIME_DEFAULTS
    return EffectiveMemoryConfig(
        size_limit=_effective_int(
            memory.size_limit,
            DEFAULT_SIZE_LIMIT,
            legacy=int(legacy["size_limit"]),
            minimum=1,
        ),
        note_file=_effective_str(memory.note_file, DEFAULT_NOTE_FILE, legacy=str(legacy["note_file"])),
        per_chat_size_limit=_effective_int(
            memory.per_chat_size_limit,
            DEFAULT_PER_CHAT_SIZE_LIMIT,
            legacy=int(legacy["per_chat_size_limit"]),
            minimum=1,
        ),
        per_chat_note_folder=_effective_str(
            memory.per_chat_note_folder,
            DEFAULT_PER_CHAT_NOTE_FOLDER,
            legacy=str(legacy["per_chat_note_folder"]),
        ),
        inject_when_empty=_effective_bool(memory.inject_when_empty, True, legacy=bool(legacy["inject_when_empty"])),
        inject_to_planner=_effective_bool(memory.inject_to_planner, True, legacy=bool(legacy["inject_to_planner"])),
        inject_to_replyer=_effective_bool(memory.inject_to_replyer, True, legacy=bool(legacy["inject_to_replyer"])),
        max_compact_attempts=_effective_int(
            memory.max_compact_attempts,
            DEFAULT_MAX_COMPACT_ATTEMPTS,
            legacy=int(legacy["max_compact_attempts"]),
            minimum=1,
        ),
        compact_model=_effective_str(memory.compact_model, DEFAULT_COMPACT_MODEL, legacy=str(legacy["compact_model"])),
        compact_temperature=_effective_float(
            memory.compact_temperature,
            DEFAULT_COMPACT_TEMPERATURE,
            legacy=float(legacy["compact_temperature"]),
        ),
        compact_max_tokens=max(
            0,
            _effective_int(
                memory.compact_max_tokens,
                DEFAULT_COMPACT_MAX_TOKENS,
                legacy=int(legacy["compact_max_tokens"]),
            ),
        ),
        hook_timeout_ms=_effective_int(
            memory.hook_timeout_ms,
            DEFAULT_HOOK_TIMEOUT_MS,
            legacy=int(legacy["hook_timeout_ms"]),
            minimum=1,
        ),
        llm_rpc_timeout_ms=_effective_int(
            memory.llm_rpc_timeout_ms,
            DEFAULT_LLM_RPC_TIMEOUT_MS,
            legacy=int(legacy["llm_rpc_timeout_ms"]),
            minimum=1,
        ),
        injection_template=_effective_template(
            memory.injection_template,
            DEFAULT_INJECTION_TEMPLATE,
            legacy=str(legacy["injection_template"]),
            legacy_templates=(_LEGACY_INJECTION_TEMPLATE_EVOLUTION, _LEGACY_INJECTION_TEMPLATE_VERBOSE),
        ),
        replyer_injection_template=_effective_template(
            memory.replyer_injection_template,
            DEFAULT_REPLYER_INJECTION_TEMPLATE,
            legacy=str(legacy["replyer_injection_template"]),
            legacy_templates=(_LEGACY_REPLYER_INJECTION_TEMPLATE_VERBOSE,),
        ),
        stream_injection_section=_effective_template(
            memory.stream_injection_section,
            DEFAULT_STREAM_INJECTION_SECTION,
            legacy=str(legacy["stream_injection_section"]),
            legacy_templates=(_LEGACY_STREAM_INJECTION_SECTION_EVOLUTION,),
        ),
        compact_prompt_template=_effective_template(
            memory.compact_prompt_template,
            DEFAULT_COMPACT_PROMPT_TEMPLATE,
            legacy=str(legacy["compact_prompt_template"]),
            legacy_templates=(
                _LEGACY_COMPACT_PROMPT_TEMPLATE_V032,
                _LEGACY_COMPACT_PROMPT_TEMPLATE_V040,
            ),
        ),
        llm_rewrite_writes=_effective_bool(
            memory.llm_rewrite_writes,
            DEFAULT_LLM_REWRITE_WRITES,
            legacy=bool(legacy["llm_rewrite_writes"]),
        ),
        rewrite_model=_effective_str(memory.rewrite_model, DEFAULT_REWRITE_MODEL, legacy=str(legacy["rewrite_model"])),
        rewrite_temperature=_effective_float(
            memory.rewrite_temperature,
            DEFAULT_REWRITE_TEMPERATURE,
            legacy=float(legacy["rewrite_temperature"]),
        ),
        rewrite_max_tokens=max(
            0,
            _effective_int(
                memory.rewrite_max_tokens,
                DEFAULT_REWRITE_MAX_TOKENS,
                legacy=int(legacy["rewrite_max_tokens"]),
            ),
        ),
        max_rewrite_attempts=_effective_int(
            memory.max_rewrite_attempts,
            DEFAULT_MAX_REWRITE_ATTEMPTS,
            legacy=int(legacy["max_rewrite_attempts"]),
            minimum=1,
        ),
        rewrite_prompt_template=_effective_template(
            memory.rewrite_prompt_template,
            DEFAULT_REWRITE_PROMPT_TEMPLATE,
            legacy=str(legacy["rewrite_prompt_template"]),
            legacy_templates=(_LEGACY_REWRITE_PROMPT_TEMPLATE_V040,),
        ),
    )


def _is_runner_generated_bare_config(config_path: Path) -> bool:
    """判断 ``config.toml`` 是否为 Runner/WebUI 重置后生成的无注释空壳。"""
    if not config_path.exists():
        return True
    try:
        text = config_path.read_text(encoding="utf-8")
        raw = tomllib.loads(text)
    except (OSError, tomllib.TOMLDecodeError):
        return True
    if any(line.lstrip().startswith("#") for line in text.splitlines()):
        return False
    memory = raw.get("memory")
    return not isinstance(memory, dict) or not memory


def _restore_shipped_config_template(plugin_dir: Path) -> bool:
    """用插件自带的 ``config.default.toml`` 覆盖 Runner 生成的空壳配置。"""
    config_path = plugin_dir / "config.toml"
    template_path = plugin_dir / SHIPPED_CONFIG_TEMPLATE_NAME
    if not template_path.exists() or not _is_runner_generated_bare_config(config_path):
        return False
    shutil.copy2(template_path, config_path)
    return True

def _ensure_shipped_config_present(plugin_dir: Path) -> bool:
    """若缺少运行期 ``config.toml``，从 ``config.default.toml`` 复制一份。

    Host Runner 在 ``on_load`` 之前读取配置；必须在 ``create_plugin`` 阶段
    落盘带注释的模板，否则会先写成无注释的模型默认值。
    """
    config_path = plugin_dir / "config.toml"
    template_path = plugin_dir / SHIPPED_CONFIG_TEMPLATE_NAME
    if config_path.exists() or not template_path.exists():
        return False
    shutil.copy2(template_path, config_path)
    return True

def _load_config_dict_from_disk(plugin_dir: Path) -> dict[str, Any] | None:
    config_path = plugin_dir / "config.toml"
    if not config_path.exists():
        return None
    try:
        loaded = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _strip_none_deep(value: Any) -> Any:
    """递归移除 ``None``，避免 Runner 用 tomlkit 落盘时失败。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, nested in value.items():
            if nested is None:
                continue
            stripped = _strip_none_deep(nested)
            if stripped is None:
                continue
            cleaned[key] = stripped
        return cleaned
    return value


def _dump_config_for_persist(config: dict[str, Any]) -> dict[str, Any]:
    """生成可写回 config.toml 的配置（tomlkit 不支持 ``None``）。"""
    validated = validate_plugin_config(PlasticMemoryConfig, config)
    dumped = validated.model_dump(mode="python", exclude_none=True)
    return _strip_none_deep(dumped)


class PlasticMemoryPlugin(MaiBotPlugin):
    """演化指令（自我演化接口）插件主体。"""

    config_model = PlasticMemoryConfig

    def __init__(self) -> None:
        super().__init__()
        self._global_store: Optional[NoteStore] = None
        self._chat_stores: dict[str, NoteStore] = {}
        self._pending: Set[asyncio.Task] = set()
        self._plugin_dir = Path(__file__).resolve().parent
        # 配置派生缓存，on_load / on_config_update 时刷新
        self._size_limit: int = 8192
        self._per_chat_size_limit: int = 4096
        self._per_chat_note_folder: Path = self._plugin_dir / "chat_notes"
        self._inject_when_empty: bool = True
        self._inject_to_planner: bool = True
        self._inject_to_replyer: bool = True
        self._max_compact_attempts: int = 3
        self._compact_model: str = DEFAULT_COMPACT_MODEL
        self._compact_temperature: float = 0.3
        self._compact_max_tokens: int = 0
        self._llm_rewrite_writes: bool = DEFAULT_LLM_REWRITE_WRITES
        self._rewrite_model: str = DEFAULT_REWRITE_MODEL
        self._rewrite_temperature: float = DEFAULT_REWRITE_TEMPERATURE
        self._rewrite_max_tokens: int = 0
        self._max_rewrite_attempts: int = DEFAULT_MAX_REWRITE_ATTEMPTS
        self._rewrite_prompt_template: str = DEFAULT_REWRITE_PROMPT_TEMPLATE
        self._hook_timeout_ms: int = DEFAULT_HOOK_TIMEOUT_MS
        self._llm_rpc_timeout_ms: int = DEFAULT_LLM_RPC_TIMEOUT_MS
        self._injection_template: str = DEFAULT_INJECTION_TEMPLATE
        self._replyer_injection_template: str = DEFAULT_REPLYER_INJECTION_TEMPLATE
        self._stream_injection_section: str = DEFAULT_STREAM_INJECTION_SECTION
        self._compact_prompt_template: str = DEFAULT_COMPACT_PROMPT_TEMPLATE
        self._note_file: str = DEFAULT_NOTE_FILE
        self._chat_note_folder_name: str = DEFAULT_PER_CHAT_NOTE_FOLDER

    async def _llm_generate(
        self,
        prompt: str,
        configured: str,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """按配置调用 Host LLM：任务名走 ``task_name``，否则 ``model_name``。"""
        available: list[str] | None
        try:
            raw = await self.ctx.llm.get_available_models()
            available = list(raw) if raw else []
        except Exception as exc:
            self.ctx.logger.warning("获取 Host 模型任务列表失败，按任务名调用: %s", exc)
            available = None
        task_name, model_name = resolve_llm_route(configured, available)
        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "timeout_ms": timeout_ms,
        }
        if task_name:
            kwargs["task_name"] = task_name
        if model_name:
            kwargs["model_name"] = model_name
        return await self.ctx.llm.generate(**kwargs)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def on_load(self) -> None:
        """插件加载：解析配置并初始化演化指令存储。"""
        if _restore_shipped_config_template(self._plugin_dir):
            restored = _load_config_dict_from_disk(self._plugin_dir)
            if restored is not None:
                self.set_plugin_config(restored)
        self._refresh_config()
        self.ctx.logger.info(
            "演化指令插件已加载：全局演化指令=%s（上限 %d 字符），聊天流目录=%s（上限 %d 字符）",
            self._resolve_note_path(),
            self._size_limit,
            self._per_chat_note_folder,
            self._per_chat_size_limit,
        )

    async def on_unload(self) -> None:
        """插件卸载：取消所有后台任务。"""
        for task in list(self._pending):
            task.cancel()
        self._pending.clear()
        self._chat_stores.clear()
        self.ctx.logger.info("演化指令插件已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        """配置热更新：刷新派生缓存与演化指令路径。"""
        del config_data
        if scope == "self":
            self._refresh_config()
            self.ctx.logger.info("演化指令插件配置已更新: version=%s", version)

    def normalize_plugin_config(
        self, config_data: Mapping[str, Any] | None
    ) -> tuple[dict[str, Any], bool]:
        """归一化配置；落盘时保留用户文件中的字段与注释，不删除「仍为旧默认」的键。

        - **磁盘**：升级 / 保存时不删键、不写 ``None``，尽量走 merge 保留注释。
        - **运行时**：字段缺失，或仍等于 1.2.0 写死默认时，跟随当前代码 ``DEFAULT_*``（见
          :func:`resolve_effective_memory_config`），**不**自动改写用户文件。
        - **WebUI 重置**：Runner 会生成无注释空壳；:meth:`on_load` 用 ``config.default.toml`` 覆盖。
        """
        normalized, changed = super().normalize_plugin_config(config_data)
        persistable = _dump_config_for_persist(normalized)
        return persistable, changed or persistable != normalized

    def get_components(self) -> list[dict[str, Any]]:
        """收集组件，并按配置覆盖注入 Hook 的超时时间。

        ``get_components()`` 在 Runner 应用完插件配置之后、组件注册之前被调用，
        因此可以在此处读取 ``hook_timeout_ms`` 并写回 Hook 组件元数据，
        让装饰器上的静态超时值变得可配置。
        """
        components = super().get_components()
        try:
            timeout_ms = resolve_effective_memory_config(self.config.memory).hook_timeout_ms
        except Exception:
            timeout_ms = DEFAULT_HOOK_TIMEOUT_MS
        for component in components:
            metadata = component.get("metadata")
            # Hook 组件的元数据里带有 "hook" 字段（订阅的 Hook 名称）
            if isinstance(metadata, dict) and "hook" in metadata:
                metadata["timeout_ms"] = timeout_ms
        return components

    # ------------------------------------------------------------------ #
    # 配置辅助
    # ------------------------------------------------------------------ #
    def _refresh_config(self) -> None:
        """从强类型配置刷新派生缓存与存储路径。"""
        effective = resolve_effective_memory_config(self.config.memory)
        self._size_limit = effective.size_limit
        self._per_chat_size_limit = effective.per_chat_size_limit
        self._inject_when_empty = effective.inject_when_empty
        self._inject_to_planner = effective.inject_to_planner
        self._inject_to_replyer = effective.inject_to_replyer
        self._max_compact_attempts = effective.max_compact_attempts
        self._compact_model = effective.compact_model
        self._compact_temperature = effective.compact_temperature
        self._compact_max_tokens = effective.compact_max_tokens
        self._hook_timeout_ms = effective.hook_timeout_ms
        self._llm_rpc_timeout_ms = effective.llm_rpc_timeout_ms
        self._injection_template = effective.injection_template
        self._replyer_injection_template = effective.replyer_injection_template
        self._stream_injection_section = effective.stream_injection_section
        self._compact_prompt_template = effective.compact_prompt_template
        self._llm_rewrite_writes = effective.llm_rewrite_writes
        self._rewrite_model = effective.rewrite_model
        self._rewrite_temperature = effective.rewrite_temperature
        self._rewrite_max_tokens = effective.rewrite_max_tokens
        self._max_rewrite_attempts = effective.max_rewrite_attempts
        self._rewrite_prompt_template = effective.rewrite_prompt_template
        self._note_file = effective.note_file
        self._chat_note_folder_name = effective.per_chat_note_folder
        self._refresh_paths()

    def _refresh_paths(self) -> None:
        """按配置打开存储；路径没变的沿用原来的，正在进行的写入还握着它们的锁。"""
        note_path = self._resolve_note_path()
        if self._global_store is None or self._global_store.path != note_path:
            self._global_store = NoteStore(note_path)
        chat_folder = self._resolve_chat_note_folder()
        if chat_folder != self._per_chat_note_folder:
            self._chat_stores.clear()
            self._per_chat_note_folder = chat_folder
        note_path.parent.mkdir(parents=True, exist_ok=True)

    def _resolve_path_under_plugin(self, raw: str, default: str) -> Path:
        """解析相对/绝对路径，相对路径基于插件目录。"""
        candidate = Path(raw or default).expanduser()
        if candidate.is_absolute():
            return candidate.resolve()
        return (self._plugin_dir / candidate).resolve()

    def _resolve_note_path(self) -> Path:
        """解析全局演化指令文件路径。"""
        return self._resolve_path_under_plugin(self._note_file, DEFAULT_NOTE_FILE)

    def _resolve_chat_note_folder(self) -> Path:
        """解析本聊天流自我演化接口目录路径。"""
        return self._resolve_path_under_plugin(self._chat_note_folder_name, DEFAULT_PER_CHAT_NOTE_FOLDER)

    def _resolve_chat_note_path(self, stream_id: str) -> Path:
        """解析单个聊天流的演化指令文件路径。"""
        safe_name = _safe_stream_filename(stream_id)
        return self._per_chat_note_folder / f"{safe_name}.md"

    def _get_chat_store(self, stream_id: str) -> NoteStore:
        """获取（或懒创建）指定聊天流的演化指令存储。

        配置的目录用不了时仍用默认目录里的文件，记忆照读照写；目录修好、重启之后再搬过去。
        """
        safe_name = _safe_stream_filename(stream_id)
        store = self._chat_stores.get(safe_name)
        if store is not None:
            return store
        path = self._resolve_chat_note_path(stream_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._adopt_default_chat_note(path)
        except OSError as exc:
            fallback = self._resolve_path_under_plugin("", DEFAULT_PER_CHAT_NOTE_FOLDER) / path.name
            _logger.warning("per_chat_note_folder %s 用不了（%s），本聊天流演化指令仍用 %s", path.parent, exc, fallback)
            path = fallback
        store = NoteStore(path)
        self._chat_stores[safe_name] = store
        return store

    def _adopt_default_chat_note(self, path: Path) -> None:
        """0.4.8 及更早每次启动都忽略自定义目录，写进了默认目录：第一次用到时搬过来。"""
        default_folder = self._resolve_path_under_plugin("", DEFAULT_PER_CHAT_NOTE_FOLDER)
        old = default_folder / path.name
        if old == path or not old.exists():
            return
        if path.exists():
            _logger.warning("%s 与 %s 都有演化指令，使用前者；后者原样留着，需要的内容请手动合并", path, old)
            return
        # 自定义目录可能在另一个挂载上，不能直接改名
        _copy_into_place(old, path)
        old.unlink()
        _logger.info("已把演化指令 %s 搬到 %s", old, path)

    def _resolve_target(
        self,
        scope: str,
        kwargs: dict[str, Any],
    ) -> tuple[Optional[NoteStore], int, str, Optional[str]]:
        """解析工具目标存储。

        Returns:
            (store, size_limit, scope_label, error_message)
        """
        normalized, error = _normalize_scope(scope)
        if error:
            return None, 0, "", error

        if normalized == "global":
            if self._global_store is None:
                return None, 0, "", "演化指令存储尚未初始化，请稍后再试。"
            return self._global_store, self._size_limit, "全局", None

        stream_id = _resolve_stream_id(kwargs)
        if not stream_id:
            return None, 0, "", "当前没有可用的聊天流上下文，无法写入聊天流演化指令。"

        store = self._get_chat_store(stream_id)
        return store, self._per_chat_size_limit, "当前聊天流", None

    def _render_stream_section(self, stream_id: str, stream_note: str, nickname: str) -> str:
        """渲染本聊天流演化指令注入子块。"""
        if not stream_id:
            return ""
        if not stream_note and not self._inject_when_empty:
            return ""

        used = len(stream_note)
        free = max(0, self._per_chat_size_limit - used)
        note_display = stream_note if stream_note else DEFAULT_EMPTY_STREAM_NOTE_HINT
        return _render(
            self._stream_injection_section,
            nickname=nickname,
            stream_note=note_display,
            stream_used=used,
            stream_free=free,
            stream_size_limit=self._per_chat_size_limit,
        )

    # ------------------------------------------------------------------ #
    # 注入 Hook：planner（含时机判断子代理）与 replyer
    # ------------------------------------------------------------------ #
    @HookHandler(
        "maisaka.planner.before_request",
        name="inject_note_planner",
        description="在 planner / 时机判断请求前，将演化指令注入系统提示词之后。",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=DEFAULT_HOOK_TIMEOUT_MS,
        error_policy=ErrorPolicy.SKIP,
    )
    async def inject_planner(self, **kwargs: Any) -> dict[str, Any]:
        if not self._inject_to_planner:
            return {"action": "continue"}
        return await self._inject(kwargs, self._injection_template)

    @HookHandler(
        "maisaka.replyer.before_model_request",
        name="inject_note_replyer",
        description="在 replyer 请求前，将演化指令注入系统提示词之后。",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=DEFAULT_HOOK_TIMEOUT_MS,
        error_policy=ErrorPolicy.SKIP,
    )
    async def inject_replyer(self, **kwargs: Any) -> dict[str, Any]:
        if not self._inject_to_replyer:
            return {"action": "continue"}
        return await self._inject(kwargs, self._replyer_injection_template)

    async def _inject(self, kwargs: dict[str, Any], injection_template: str) -> dict[str, Any]:
        """把演化指令作为一条 user 消息插入到 system 之后。"""
        try:
            items = kwargs.get("items")
            use_context_items = (
                isinstance(items, list)
                and kwargs.get("item_schema_version") == CONTEXT_ITEM_SCHEMA_VERSION
            )
            messages = kwargs.get("messages")
            if not use_context_items and not isinstance(messages, list):
                return {"action": "continue"}

            global_note = ""
            global_read_failed = False
            if self._global_store is not None:
                try:
                    global_note = self._global_store.read()
                except NoteStoreReadError as exc:
                    self.ctx.logger.warning("读取全局演化指令失败，跳过全局区块: %s", exc)
                    global_read_failed = True

            stream_id = _resolve_stream_id(kwargs)
            stream_note = ""
            stream_read_failed = False
            if stream_id:
                try:
                    stream_note = self._get_chat_store(stream_id).read()
                except NoteStoreReadError as exc:
                    self.ctx.logger.warning("读取聊天流演化指令失败，跳过聊天流区块: %s", exc)
                    stream_read_failed = True

            show_global = (not global_read_failed) and (bool(global_note) or self._inject_when_empty)
            show_stream = (
                bool(stream_id)
                and (not stream_read_failed)
                and (bool(stream_note) or self._inject_when_empty)
            )
            if not show_global and not show_stream:
                return {"action": "continue"}

            nickname = await self.ctx.config.get("bot.nickname", "麦麦") or "麦麦"

            stream_section = ""
            if show_stream:
                stream_section = self._render_stream_section(stream_id, stream_note, nickname)
                if stream_section:
                    stream_section = "\n" + stream_section

            if show_global:
                used = len(global_note)
                free = max(0, self._size_limit - used)
                note_display = global_note if global_note else DEFAULT_EMPTY_NOTE_HINT
            else:
                used = 0
                free = self._size_limit
                note_display = ""

            block = _render(
                injection_template,
                nickname=nickname,
                note=note_display,
                used=used,
                free=free,
                size_limit=self._size_limit,
                stream_section=stream_section,
            )

            if use_context_items:
                new_items = list(items)
                insert_at = 0
                for index, item in enumerate(new_items):
                    if isinstance(item, dict) and item.get("item_type") == "SystemMessageItem":
                        insert_at = index + 1
                new_items.insert(
                    insert_at,
                    _new_user_context_item(block),
                )
                kwargs["items"] = new_items
            else:
                # MaiBot 1.1 及更早版本的 PromptMessage 载荷。
                insert_at = 0
                for index, item in enumerate(messages):
                    if isinstance(item, dict) and item.get("role") == "system":
                        insert_at = index + 1
                messages.insert(insert_at, {"role": "user", "content": block})
                kwargs["messages"] = messages
            return {"action": "continue", "modified_kwargs": kwargs}
        except Exception as exc:  # 注入失败不应中断聊天主流程
            self.ctx.logger.warning("演化指令注入失败，已跳过: %s", exc, exc_info=True)
            return {"action": "continue"}

    def _prepare_instruction_write(
        self,
        content: str,
        kwargs: dict[str, Any],
    ) -> tuple[str, str, str]:
        """解析 append / rewrite 待写入正文。

        返回 ``(正文, 后台整理 payload, 工具返回附加说明)``。开启 ``llm_rewrite_writes`` 时
        先写入合并后的原始正文，再在后台调用 LLM 整理并替换（与 compact 相同，不阻塞工具）。
        """
        raw_fallback = _coalesce_text(content, kwargs, "instruction", "note", "text", "body", "markdown")

        if not raw_fallback.strip():
            return "", "", ""

        if not self._llm_rewrite_writes:
            return raw_fallback, "", ""

        raw_payload = _build_rewrite_payload(content, kwargs)
        if not raw_payload.strip():
            return raw_fallback, "", ""
        if POLISH_OPEN in raw_payload or POLISH_CLOSE in raw_payload:
            # 正文自己就写着标记，整理结果的头尾会认错，留下的只是一截
            self.ctx.logger.info("写入的正文里有 %s 或 %s，不做 LLM 整理，原样保留", POLISH_OPEN, POLISH_CLOSE)
            return raw_fallback, "", ""

        return raw_fallback, raw_payload, _LLM_REWRITE_ASYNC_NOTICE

    async def _rewrite_write_payload(
        self,
        tool_name: str,
        scope_label: str,
        size_limit: int,
        raw_payload: str,
    ) -> str:
        """调用 LLM 整理 planner 原始工具参数，返回它的整个回答（正文在标记之间，见 ``_polished_text``）。"""
        nickname = await self.ctx.config.get("bot.nickname", "麦麦") or "麦麦"
        personality = await self.ctx.config.get("personality.personality", "") or ""
        reply_style = await self.ctx.config.get("personality.reply_style", "") or ""
        max_tokens = _resolve_max_tokens(self._rewrite_max_tokens, size_limit)
        rewrite_timeout_ms = max(self._hook_timeout_ms, self._llm_rpc_timeout_ms)
        prompt = _render(
            self._rewrite_prompt_template,
            nickname=nickname,
            personality=personality,
            reply_style=reply_style,
            tool_name=tool_name,
            note_scope=scope_label,
            raw_payload=raw_payload,
        )
        prompt += POLISH_MARKS_PROMPT

        for attempt in range(1, self._max_rewrite_attempts + 1):
            try:
                result = await self._llm_generate(
                    prompt,
                    self._rewrite_model,
                    temperature=self._rewrite_temperature,
                    max_tokens=max_tokens,
                    timeout_ms=rewrite_timeout_ms,
                )
            except Exception as exc:
                self.ctx.logger.warning(
                    "%s演化指令 LLM 整理第 %d 次调用异常: %s",
                    scope_label,
                    attempt,
                    exc,
                    exc_info=True,
                )
                if _is_rpc_timeout(exc):
                    break
                continue
            if not result.get("success"):
                self.ctx.logger.warning(
                    "%s演化指令 LLM 整理第 %d 次调用失败: %s",
                    scope_label,
                    attempt,
                    result.get("error") or result.get("response") or "未知错误",
                )
                continue
            text = _extract_llm_response(result)
            if text:
                return text
            self.ctx.logger.warning(
                "%s演化指令 LLM 整理第 %d 次返回空内容",
                scope_label,
                attempt,
            )
        return ""

    def _schedule_write_polish(
        self,
        store: NoteStore,
        size_limit: int,
        scope_label: str,
        tool_name: str,
        raw_payload: str,
        written_snapshot: str,
        written_range: tuple[int, int],
    ) -> None:
        """调度后台 LLM 整理任务（非阻塞）。"""
        task = asyncio.create_task(
            self._safe_write_polish(
                store,
                size_limit,
                scope_label,
                tool_name,
                raw_payload,
                written_snapshot,
                written_range,
            )
        )
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _safe_write_polish(
        self,
        store: NoteStore,
        size_limit: int,
        scope_label: str,
        tool_name: str,
        raw_payload: str,
        written_snapshot: str,
        written_range: tuple[int, int],
    ) -> None:
        """后台 LLM 整理包装：吞掉异常仅记录日志。"""
        try:
            await self._apply_write_polish(
                store,
                size_limit,
                scope_label,
                tool_name,
                raw_payload,
                written_snapshot,
                written_range,
            )
        except asyncio.CancelledError:
            raise
        except NoteStoreReadError as exc:
            self.ctx.logger.warning("%s演化指令读取失败，后台 LLM 整理已跳过: %s", scope_label, exc)
        except Exception as exc:
            self.ctx.logger.warning("%s演化指令后台 LLM 整理失败: %s", scope_label, exc, exc_info=True)

    async def _apply_write_polish(
        self,
        store: NoteStore,
        size_limit: int,
        scope_label: str,
        tool_name: str,
        raw_payload: str,
        written_snapshot: str,
        written_range: tuple[int, int],
    ) -> None:
        """在锁外调用 LLM 整理，写回前校验快照未被并发修改。

        ``written_range`` 是刚写入的正文在快照里的起止位置，整理结果只换掉这一段；覆盖时是整份。
        """
        answer = await self._rewrite_write_payload(tool_name, scope_label, size_limit, raw_payload)
        if not answer:
            self.ctx.logger.warning("%s演化指令后台 LLM 整理未产出内容，保留原始写入", scope_label)
            return
        polished = _polished_text(answer)
        if not polished:
            self.ctx.logger.warning(
                "%s演化指令后台 LLM 整理返回的 %d 字符里没有一对完整的标记，或标记之间是空的"
                "（拒答、闲聊、输出被截断），不算整理结果，保留原始写入",
                scope_label,
                len(answer),
            )
            return
        polished += "\n"
        start, end = written_range

        async with store.lock:
            current = store.read()
            if current != written_snapshot:
                self.ctx.logger.info(
                    "%s演化指令在后台整理期间被修改，跳过整理写入",
                    scope_label,
                )
                return
            final = current[:start] + polished + current[end:]
            # 覆盖与它的整理是同一次替换：.bak 已在覆盖时留好，这里再留就把它顶掉了
            store.write(final)

        self.ctx.logger.info(
            "%s演化指令后台 LLM 整理完成，当前 %d 字符（上限 %d）",
            scope_label,
            len(final),
            size_limit,
        )
        if len(final) > size_limit:
            self._schedule_compact(store, size_limit, scope_label)

    def _empty_write_error(self, tool_name: str, *, rewrite: bool) -> str:
        if rewrite:
            return (
                f"{tool_name} 未收到可写入的演化指令内容，已拒绝以防误清空（原内容已保留）。"
                "请通过 content 参数提供正文后重试。"
            )
        return (
            f"{tool_name} 未收到可写入的演化指令内容，未写入（原内容保持不变）。"
            "请通过 content 参数提供正文后重试。"
        )

    # ------------------------------------------------------------------ #
    # 工具：append_instruction / rewrite_instruction / compact_instructions
    # ------------------------------------------------------------------ #
    @Tool(
        "append_instruction",
        description=(
            "向自我演化接口写入演化指令。该接口每次请求都会注入在系统提示词之后，"
            "这是你唯一能反向改写自身的接口——写入即自我演化，请慎重。"
            "默认 scope=\"global\" 写入全局自我演化接口；scope=\"stream\" 仅写入当前聊天流的自我演化接口（其他聊天流看不到）。"
            "未指定 insert_after_string 时追加到演化指令末尾；"
            "指定时插入到该字符串【第一次出现】的位置之后（找不到则不写入）。"
            "默认会将工具参数先原样落盘，再在后台经 LLM 整理为演化指令正文（可关 llm_rewrite_writes）。"
            "建议使用 Markdown 书写（如标题、列表），但不强制。"
            "LLM 整理与超限压缩均在后台异步进行，本工具会立即返回。"
        ),
        parameters=[
            ToolParameterInfo(
                name="content",
                param_type=ToolParamType.STRING,
                description="要写入的演化指令正文。",
                required=True,
            ),
            SCOPE_TOOL_PARAM,
            ToolParameterInfo(
                name="insert_after_string",
                param_type=ToolParamType.STRING,
                description=(
                    "可选。若提供，则将 content 插入到此字符串第一次出现的位置之后；"
                    "省略则追加到演化指令末尾。"
                ),
                required=False,
            ),
        ],
    )
    async def append_instruction(
        self,
        content: str = "",
        scope: str = "global",
        insert_after_string: str = "",
        **kwargs: Any,
    ) -> dict[str, str]:
        store, size_limit, scope_label, error = self._resolve_target(scope, kwargs)
        if error:
            return {"content": error}

        resolved, polish_payload, notice = self._prepare_instruction_write(content, kwargs)
        if not resolved.strip():
            return {"content": self._empty_write_error("append_instruction", rewrite=False)}

        async with store.lock:
            try:
                current = store.read()
            except NoteStoreReadError as exc:
                return {"content": str(exc)}
            new_content, append_error, insert_at = _apply_append_to_note(
                current,
                resolved,
                insert_after_string,
            )
            if append_error:
                return {"content": append_error}

            store.write(new_content)
            written_snapshot = new_content
            used = len(new_content)

        if polish_payload:
            self._schedule_write_polish(
                store,
                size_limit,
                scope_label,
                "append_instruction",
                polish_payload,
                written_snapshot,
                (insert_at, insert_at + len(resolved)),
            )

        over = used > size_limit
        if over:
            self._schedule_compact(store, size_limit, scope_label)
        free = max(0, size_limit - used)
        if insert_after_string:
            action = f"已在{scope_label}演化指令中指定字符串之后插入内容"
        else:
            action = f"已追加到{scope_label}演化指令末尾"
        message = f"{action}。当前 {used} 字符，剩余可用 {free} 字符（上限 {size_limit}）。"
        if over:
            message += " 演化指令已超过上限，已在后台触发自动压缩。"
        if notice:
            message += notice
        return {"content": message}

    @Tool(
        "rewrite_instruction",
        description=(
            "用你提供的新内容【完全覆盖】演化指令——旧指令会被清空。自我演化接口每次请求都会注入在系统提示词之后，"
            "这是你唯一能反向改写自身的接口——写入即自我演化，请慎重。"
            "默认 scope=\"global\" 覆盖全局自我演化接口中的指令；scope=\"stream\" 仅覆盖当前聊天流的自我演化接口中的指令。"
            "默认会将工具参数先原样落盘，再在后台经 LLM 整理为演化指令正文（可关 llm_rewrite_writes）。"
            "建议使用 Markdown 书写，但不强制。"
            "LLM 整理与超限压缩均在后台异步进行，本工具会立即返回。"
        ),
        parameters=[
            ToolParameterInfo(
                name="content",
                param_type=ToolParamType.STRING,
                description="用于完全覆盖演化指令的全部新内容。",
                required=True,
            ),
            SCOPE_TOOL_PARAM,
        ],
    )
    async def rewrite_instruction(self, content: str = "", scope: str = "global", **kwargs: Any) -> dict[str, str]:
        store, size_limit, scope_label, error = self._resolve_target(scope, kwargs)
        if error:
            return {"content": error}

        resolved, polish_payload, notice = self._prepare_instruction_write(content, kwargs)
        if not resolved.strip():
            return {"content": self._empty_write_error("rewrite_instruction", rewrite=True)}

        async with store.lock:
            new_content = resolved
            if new_content and not new_content.endswith("\n"):
                new_content += "\n"
            try:
                store.replace_all(new_content)
            except NoteStoreReadError as exc:
                return {"content": str(exc)}
            written_snapshot = new_content
            used = len(new_content)

        if polish_payload:
            self._schedule_write_polish(
                store,
                size_limit,
                scope_label,
                "rewrite_instruction",
                polish_payload,
                written_snapshot,
                (0, len(written_snapshot)),
            )

        over = used > size_limit
        if over:
            self._schedule_compact(store, size_limit, scope_label)
        free = max(0, size_limit - used)
        message = (
            f"已用新内容完全覆盖{scope_label}演化指令。当前 {used} 字符，剩余可用 {free} 字符（上限 {size_limit}）。"
        )
        if over:
            message += " 演化指令已超过上限，已在后台触发自动压缩。"
        if notice:
            message += notice
        return {"content": message}

    @Tool(
        "compact_instructions",
        description=(
            "主动压缩演化指令，让它在不被你逐行重写的情况下变得更精炼。"
            "默认 scope=\"global\" 压缩全局自我演化接口中的指令；scope=\"stream\" 仅压缩当前聊天流自我演化接口中的指令。"
            "与超限时自动触发的压缩不同，本工具是【同步阻塞】的：它会等压缩完成，"
            "并返回压缩后的字符数与剩余可用字符数。"
            "若当前演化指令未超过上限，则不会改动内容。"
        ),
        parameters=[SCOPE_TOOL_PARAM],
    )
    async def compact_instructions(self, scope: str = "global", **kwargs: Any) -> dict[str, str]:
        store, size_limit, scope_label, error = self._resolve_target(scope, kwargs)
        if error:
            return {"content": error}

        try:
            before = len(store.read())
            count = await self._compact(store, size_limit, scope_label)
        except NoteStoreReadError as exc:
            return {"content": str(exc)}
        if count > size_limit:
            outcome = f"只压短了一些（原 {before} 字符）" if count < before else "没有压成，内容未改动"
            return {
                "content": f"{scope_label}演化指令{outcome}。当前 {count} 字符，仍超过上限 {size_limit}。"
            }
        free = max(0, size_limit - count)
        return {
            "content": (
                f"{scope_label}演化指令压缩完成。当前 {count} 字符，剩余可用 {free} 字符（上限 {size_limit}）。"
            )
        }

    # ------------------------------------------------------------------ #
    # 压缩实现
    # ------------------------------------------------------------------ #
    def _schedule_compact(self, store: NoteStore, size_limit: int, scope_label: str) -> None:
        """调度一个后台压缩任务（非阻塞）。"""
        task = asyncio.create_task(self._safe_compact(store, size_limit, scope_label))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _safe_compact(self, store: NoteStore, size_limit: int, scope_label: str) -> None:
        """后台压缩包装：吞掉异常仅记录日志。"""
        try:
            await self._compact(store, size_limit, scope_label)
        except asyncio.CancelledError:
            raise
        except NoteStoreReadError as exc:
            self.ctx.logger.warning("%s演化指令读取失败，后台压缩已跳过: %s", scope_label, exc)
        except Exception as exc:
            self.ctx.logger.warning("%s演化指令后台压缩失败: %s", scope_label, exc, exc_info=True)

    async def _generate_compact_llm(self, prompt: str, max_tokens: int, size_limit: int) -> dict[str, Any]:
        """调用 LLM 执行压缩；必要时翻倍 max_tokens 重试，并在多次结果中取最长演化指令。"""
        current_max = max_tokens
        ceiling = max(max_tokens, AUTO_MAX_TOKENS_CEILING)
        collected: list[tuple[dict[str, Any], str]] = []
        result: dict[str, Any] = {"success": False, "response": ""}
        compact_timeout_ms = max(self._hook_timeout_ms, self._llm_rpc_timeout_ms)

        for call_index in range(MAX_COMPACT_LENGTH_RETRIES + 1):
            result = await self._llm_generate(
                prompt,
                self._compact_model,
                temperature=self._compact_temperature,
                max_tokens=current_max,
                timeout_ms=compact_timeout_ms,
            )
            content = _extract_compact_response(result)
            if result.get("success") and content:
                collected.append((result, content))

            if call_index >= MAX_COMPACT_LENGTH_RETRIES:
                break
            if not result.get("success"):
                break
            if not _should_retry_compact_output(result, content, size_limit):
                break

            next_max = min(current_max * 2, ceiling)
            if next_max <= current_max:
                break  # 已经到顶，原样再发一遍同样的请求没有意义
            self.ctx.logger.info(
                "演化指令压缩输出可能因长度触顶被截断"
                "（finish_reason=%s, 返回 %d 字符, 阈值 %d 字符, max_tokens=%d），"
                "以 max_tokens=%d 重试（第 %d/%d 次）",
                result.get("finish_reason") or "未提供/启发式",
                len(content),
                int(size_limit * COMPACT_LENGTH_RETRY_RATIO),
                current_max,
                next_max,
                call_index + 1,
                MAX_COMPACT_LENGTH_RETRIES,
            )
            current_max = next_max

        if collected:
            best_result, best_content = max(collected, key=lambda item: len(item[1]))
            if len(collected) > 1:
                self.ctx.logger.info(
                    "演化指令压缩在 %d 次调用后选用最长响应（%d 字符）",
                    len(collected),
                    len(best_content),
                )
            merged = dict(best_result)
            merged["response"] = best_content
            return merged

        return result

    async def _compact_content_with_llm(self, content: str, size_limit: int, scope_label: str) -> str:
        """在锁外对快照内容执行 LLM 压缩，返回压缩结果（不写入存储）；没有可用的结果时原样返回。"""
        nickname = await self.ctx.config.get("bot.nickname", "麦麦") or "麦麦"
        personality = await self.ctx.config.get("personality.personality", "") or ""
        reply_style = await self.ctx.config.get("personality.reply_style", "") or ""

        max_tokens = _resolve_max_tokens(self._compact_max_tokens, size_limit)
        if max_tokens < size_limit:
            self.ctx.logger.warning(
                "%s演化指令压缩 max_tokens(%d) 小于 size_limit(%d)，可能无法压缩到目标长度",
                scope_label,
                max_tokens,
                size_limit,
            )

        min_chars = max(1, int(size_limit * COMPACT_MIN_RATIO))
        best = content
        working = content
        for attempt in range(1, self._max_compact_attempts + 1):
            prompt = _render(
                self._compact_prompt_template,
                nickname=nickname,
                personality=personality,
                reply_style=reply_style,
                note_scope=scope_label,
                size_limit=size_limit,
                used=len(working),
                note=working,
            )
            result = await self._generate_compact_llm(prompt, max_tokens, size_limit)
            if not result.get("success"):
                self.ctx.logger.warning(
                    "%s演化指令压缩第 %d 次 LLM 调用失败: %s",
                    scope_label,
                    attempt,
                    result.get("error") or result.get("response") or "未知错误",
                )
                break

            new_content = _extract_compact_response(result)
            if len(new_content) < min_chars:
                self.ctx.logger.warning(
                    "%s演化指令压缩第 %d 次只返回 %d 字符（低于 %d），不算压缩结果，停止压缩",
                    scope_label,
                    attempt,
                    len(new_content),
                    min_chars,
                )
                break

            if len(new_content) < len(best):
                best = new_content + "\n"
            working = new_content

            if len(new_content) <= size_limit:
                break

            self.ctx.logger.info(
                "%s演化指令压缩第 %d 次仍超限（%d > %d），继续压缩",
                scope_label,
                attempt,
                len(new_content),
                size_limit,
            )

        return best

    async def _compact(self, store: NoteStore, size_limit: int, scope_label: str) -> int:
        """对演化指令执行一次（可能递归的）LLM 压缩，返回压缩后的字符数。"""
        async with store.lock:
            snapshot = store.read()
            if len(snapshot) <= size_limit:
                return len(snapshot)

        best = await self._compact_content_with_llm(snapshot, size_limit, scope_label)

        async with store.lock:
            current = store.read()

            if current == snapshot:
                if best == snapshot:
                    return len(snapshot)  # 没有可用的压缩结果，原因已记在日志里
                # 另起一个名字：超限的覆盖随即触发压缩，用 .bak 会顶掉覆盖之前的那份
                store.replace_all(best, ".precompact")
                self.ctx.logger.info(
                    "%s演化指令压缩完成，当前 %d 字符（上限 %d）",
                    scope_label,
                    len(best),
                    size_limit,
                )
                return len(best)

            if not current.strip() and snapshot.strip():
                self.ctx.logger.warning(
                    "%s演化指令在压缩期间被清空或删除，写入压缩结果",
                    scope_label,
                )
                store.write(best)
                return len(best)

            self.ctx.logger.info(
                "%s演化指令在压缩期间被修改，跳过本次压缩写入",
                scope_label,
            )
            if len(current) > size_limit:
                self._schedule_compact(store, size_limit, scope_label)
            return len(current)


def create_plugin() -> PlasticMemoryPlugin:
    """创建插件实例。"""
    _ensure_shipped_config_present(Path(__file__).resolve().parent)
    return PlasticMemoryPlugin()
