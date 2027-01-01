"""离线冒烟测试：不依赖 MaiBot Host，验证配置迁移与解析逻辑。

运行方式（在插件目录）：
    PYTHONPATH=../maibot-plugin-sdk python tests/smoke_test.py
"""

from __future__ import annotations

import logging
import subprocess
import sys
import shutil
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

import tomlkit  # noqa: E402

import plugin as plastic_plugin  # noqa: E402
from maibot_sdk.config import rebuild_plugin_config_data  # noqa: E402


def _flatten_values(value: object) -> list[object]:
    if isinstance(value, dict):
        items: list[object] = []
        for nested in value.values():
            items.extend(_flatten_values(nested))
        return items
    return [value]


def _legacy_1_2_0_config() -> dict:
    legacy_toml = subprocess.check_output(
        ["git", "show", "d993b51:config.toml"],
        cwd=PLUGIN_DIR,
        text=True,
    )
    return tomllib.loads(legacy_toml)


def _has_extra_config_keys(existing_config: object, latest_config: object) -> bool:
    if not isinstance(existing_config, dict) or not isinstance(latest_config, dict):
        return False
    for key, existing_value in existing_config.items():
        if key not in latest_config:
            return True
        if _has_extra_config_keys(existing_value, latest_config[key]):
            return True
    return False


@contextmanager
def _captured_log() -> Iterator[list[str]]:
    """收集插件写进日志的行。"""
    lines: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append(record.getMessage())
    logger = logging.getLogger("plugin.com.0-hz.plastic-memory")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield lines
    finally:
        logger.removeHandler(handler)
        logger.setLevel(logging.NOTSET)


def test_legacy_runtime_default_follows_code_not_file() -> None:
    """文件里仍是 1.2.0 写死默认时，运行时跟随当前代码默认（不改写磁盘）。"""
    memory = plastic_plugin.MemorySectionConfig(size_limit=8192)
    assert plastic_plugin.resolve_effective_memory_config(memory).size_limit == 8192

    assert plastic_plugin._effective_int(8192, 16384, legacy=8192, minimum=1) == 16384
    assert plastic_plugin._effective_int(12000, 16384, legacy=8192, minimum=1) == 12000
    print("ok: legacy baked runtime values follow current code default")


def test_restore_shipped_config_template() -> None:
    """Runner 生成的无注释空壳应被 config.default.toml 覆盖。"""
    import tempfile

    template_src = PLUGIN_DIR / "config.default.toml"
    assert template_src.exists()

    with tempfile.TemporaryDirectory() as tmp:
        plugin_dir = Path(tmp)
        (plugin_dir / "config.toml").write_text(
            '[plugin]\nenabled = true\nconfig_version = "1.5.0"\n',
            encoding="utf-8",
        )
        shutil.copy2(template_src, plugin_dir / plastic_plugin.SHIPPED_CONFIG_TEMPLATE_NAME)
        assert plastic_plugin._restore_shipped_config_template(plugin_dir)

        restored_text = (plugin_dir / "config.toml").read_text(encoding="utf-8")
        assert "# 塑料内存条" in restored_text
        assert "# size_limit = 8192" in restored_text
        assert plastic_plugin._is_runner_generated_bare_config(plugin_dir / "config.toml") is False
    print("ok: bare config restored from shipped template")


def test_ensure_shipped_config_present_when_missing() -> None:
    """未随仓库分发 config.toml 时，create 前应从模板落盘运行期配置。"""
    import tempfile

    template_src = PLUGIN_DIR / "config.default.toml"
    assert template_src.exists()

    with tempfile.TemporaryDirectory() as tmp:
        plugin_dir = Path(tmp)
        shutil.copy2(template_src, plugin_dir / plastic_plugin.SHIPPED_CONFIG_TEMPLATE_NAME)
        assert not (plugin_dir / "config.toml").exists()
        assert plastic_plugin._ensure_shipped_config_present(plugin_dir) is True
        assert (plugin_dir / "config.toml").is_file()
        # 已存在时不得覆盖用户配置
        (plugin_dir / "config.toml").write_text("# keep me\n[plugin]\nenabled = false\n", encoding="utf-8")
        assert plastic_plugin._ensure_shipped_config_present(plugin_dir) is False
        assert "# keep me" in (plugin_dir / "config.toml").read_text(encoding="utf-8")
    print("ok: missing config.toml seeded from config.default.toml")


def test_version_upgrade_preserves_user_fields() -> None:
    """1.2.0 -> 1.3.0 升级应保留用户显式配置，仅 bump config_version。"""
    raw = _legacy_1_2_0_config()
    default = plastic_plugin.PlasticMemoryPlugin.build_default_config()
    rebuilt = rebuild_plugin_config_data(default, raw)
    inst = plastic_plugin.create_plugin()
    normalized, _ = inst.normalize_plugin_config(rebuilt)

    assert normalized["plugin"]["config_version"] == plastic_plugin.CURRENT_CONFIG_VERSION
    assert normalized["memory"]["size_limit"] == 8192
    assert normalized["memory"]["hook_timeout_ms"] == 60000
    effective = plastic_plugin.resolve_effective_memory_config(
        plastic_plugin.MemorySectionConfig(**normalized["memory"])
    )
    assert effective.injection_template == plastic_plugin.DEFAULT_INJECTION_TEMPLATE
    assert effective.replyer_injection_template == plastic_plugin.DEFAULT_REPLYER_INJECTION_TEMPLATE
    assert effective.stream_injection_section == plastic_plugin.DEFAULT_STREAM_INJECTION_SECTION
    assert all(value is not None for value in _flatten_values(normalized))
    print("ok: version upgrade keeps explicit user fields")


def test_runner_save_path_preserves_content() -> None:
    """模拟 Runner 落盘：升级后配置可 tomlkit 序列化，且不删光 memory 字段。"""
    raw = _legacy_1_2_0_config()
    default = plastic_plugin.PlasticMemoryPlugin.build_default_config()
    rebuilt = rebuild_plugin_config_data(default, raw)
    inst = plastic_plugin.create_plugin()
    normalized, _ = inst.normalize_plugin_config(rebuilt)

    assert normalized["memory"]["size_limit"] == 8192
    tomlkit.dumps(normalized)

    legacy_toml = subprocess.check_output(
        ["git", "show", "d993b51:config.toml"],
        cwd=PLUGIN_DIR,
        text=True,
    )
    existing_document = tomlkit.loads(legacy_toml)
    existing_config = existing_document.unwrap()

    # 键未大量删除时不应触发「删键整文件重写」路径
    assert not _has_extra_config_keys(existing_config, normalized)

    for key, value in normalized.items():
        if isinstance(value, dict) and key in existing_document:
            for field, field_value in value.items():
                existing_document[key][field] = tomlkit.item(field_value)
        else:
            existing_document[key] = tomlkit.item(value)
    dumped = tomlkit.dumps(existing_document)
    assert "size_limit = 8192" in dumped
    assert 'config_version = "1.6.0"' in dumped
    print("ok: runner merge path keeps memory fields and comments")


def test_none_values_never_persisted() -> None:
    """模型默认 None 不得出现在落盘字典中（tomlkit 无法序列化）。"""
    inst = plastic_plugin.create_plugin()
    normalized, _ = inst.normalize_plugin_config({})
    assert all(value is not None for value in _flatten_values(normalized))
    tomlkit.dumps(normalized)
    print("ok: empty input normalizes without None for persist")


def test_webui_blank_optional_scalars_normalize() -> None:
    """WebUI 清空 Optional 数值字段会提交空字符串，应视为留空跟随内置默认。"""
    inst = plastic_plugin.create_plugin()
    normalized, _ = inst.normalize_plugin_config(
        {
            "plugin": {"enabled": True, "config_version": "1.5.0"},
            "memory": {
                "per_chat_size_limit": "",
                "size_limit": "  ",
                "compact_temperature": "",
                "inject_when_empty": "",
            },
        }
    )
    memory = normalized["memory"]
    assert "per_chat_size_limit" not in memory
    assert "size_limit" not in memory
    assert "compact_temperature" not in memory
    assert "inject_when_empty" not in memory
    assert all(value is not None for value in _flatten_values(normalized))
    tomlkit.dumps(normalized)

    # 数字字符串仍应正确解析
    filled, _ = inst.normalize_plugin_config(
        {
            "plugin": {"enabled": True, "config_version": "1.5.0"},
            "memory": {"per_chat_size_limit": "2048"},
        }
    )
    assert filled["memory"]["per_chat_size_limit"] == 2048
    print("ok: webui blank optional scalars normalize to defaults")


def test_resolve_effective_defaults() -> None:
    cfg = plastic_plugin.PlasticMemoryConfig()
    eff = plastic_plugin.resolve_effective_memory_config(cfg.memory)
    assert eff.size_limit == 8192
    assert eff.note_file == "my_memory.md"
    assert eff.hook_timeout_ms == 60000
    assert eff.llm_rpc_timeout_ms == 120000
    assert eff.compact_model == "replyer"
    assert eff.rewrite_model == "replyer"
    assert eff.llm_rewrite_writes is True
    assert eff.max_rewrite_attempts == 3
    assert eff.injection_template == plastic_plugin.DEFAULT_INJECTION_TEMPLATE
    print("ok: resolve effective defaults")


def test_legacy_compact_model_follows_replyer() -> None:
    memory = plastic_plugin.MemorySectionConfig(compact_model="planner")
    eff = plastic_plugin.resolve_effective_memory_config(memory)
    assert eff.compact_model == "replyer"
    print("ok: legacy compact_model planner follows replyer")


def test_max_tokens_is_the_configured_number_or_32768() -> None:
    """压缩与整理：没填就是 32768，填了就原样用；结果不能用时不换个数再问。"""
    import asyncio

    for configured, asked in ((0, 32768), (12000, 12000), (65536, 65536)):
        p, requests = _plugin_with_llm("记" * 2000, ["没有标记的回答"])
        p._size_limit = 1000
        p._compact_max_tokens = p._rewrite_max_tokens = configured
        asyncio.run(p.compact_instructions())
        assert [request["max_tokens"] for request in requests] == [asked]
        requests.clear()
        p._size_limit = 3000
        asyncio.run(_call_and_wait(p, p.append_instruction(content="喜欢猫")))
        assert [request["max_tokens"] for request in requests] == [asked]
    print("ok: max_tokens is the configured number or 32768")


def test_build_rewrite_payload_excludes_host_context() -> None:
    payload = plastic_plugin._build_rewrite_payload(
        "正文",
        {
            "scope": "global",
            "insert_after_string": "锚点",
            "stream_id": "stream-1",
            "chat_id": "stream-1",
            "group_id": "g1",
            "user_id": "u1",
            "platform": "qq",
            "reasoning": "思考过程",
            "action_data": {"k": "v"},
        },
    )
    assert "scope:" not in payload
    assert "insert_after_string:" not in payload
    assert "stream_id:" not in payload
    assert "chat_id:" not in payload
    assert "group_id:" not in payload
    assert "content: 正文" in payload
    print("ok: rewrite payload excludes host context")


def test_empty_content_with_host_context_skips_llm() -> None:
    """无实质正文时，即使 Host 注入 stream_id 等 kwargs 也不得触发后台整理。"""
    p = plastic_plugin.PlasticMemoryPlugin()
    p._llm_rewrite_writes = True

    content, payload, notice = p._prepare_instruction_write(
        "",
        {"stream_id": "test-stream", "chat_id": "test-stream"},
    )
    assert content == ""
    assert payload == ""
    assert notice == ""
    print("ok: empty content with host context skips llm")


def test_prepare_instruction_write_schedules_async_notice() -> None:
    p = plastic_plugin.PlasticMemoryPlugin()
    p._llm_rewrite_writes = True
    content, payload, notice = p._prepare_instruction_write("原始正文", {"scope": "global"})
    assert content == "原始正文"
    assert "原始正文" in payload
    assert "后台" in notice
    print("ok: prepare instruction write returns async notice")


def test_default_prompt_templates_recommend_markdown() -> None:
    assert "Markdown" in plastic_plugin.DEFAULT_REWRITE_PROMPT_TEMPLATE
    assert "Markdown" in plastic_plugin.DEFAULT_COMPACT_PROMPT_TEMPLATE
    assert "Markdown 代码块包裹" not in plastic_plugin.DEFAULT_REWRITE_PROMPT_TEMPLATE
    print("ok: default prompt templates recommend markdown")


def test_verbose_injection_templates_follow_new_default() -> None:
    """旧的冗长演化接口默认模板应自动跟随新的简洁自我回馈记录默认。"""
    memory = plastic_plugin.MemorySectionConfig(
        injection_template=plastic_plugin._LEGACY_INJECTION_TEMPLATE_VERBOSE,
        replyer_injection_template=plastic_plugin._LEGACY_REPLYER_INJECTION_TEMPLATE_VERBOSE,
        stream_injection_section=plastic_plugin._LEGACY_STREAM_INJECTION_SECTION_EVOLUTION,
    )
    eff = plastic_plugin.resolve_effective_memory_config(memory)
    assert eff.injection_template == plastic_plugin.DEFAULT_INJECTION_TEMPLATE
    assert eff.replyer_injection_template == plastic_plugin.DEFAULT_REPLYER_INJECTION_TEMPLATE
    assert eff.stream_injection_section == plastic_plugin.DEFAULT_STREAM_INJECTION_SECTION
    assert "自我回馈全局记录" in eff.injection_template
    assert "从执行层跃迁" not in eff.injection_template
    print("ok: verbose injection templates follow new concise default")


def test_build_rewrite_payload_excludes_scope_and_anchor() -> None:
    payload = plastic_plugin._build_rewrite_payload(
        "",
        {
            "scope": "global",
            "insert_after_string": "锚点",
            "text": "正文",
            "note": "忽略",
        },
    )
    assert "scope:" not in payload
    assert "insert_after_string:" not in payload
    assert "text: 正文" in payload
    print("ok: rewrite payload excludes structural args")


def test_plugin_importable() -> None:
    instance = plastic_plugin.create_plugin()
    assert instance is not None
    default_config = type(instance).build_default_config()
    assert default_config["plugin"]["config_version"] == plastic_plugin.CURRENT_CONFIG_VERSION
    assert default_config["memory"]["size_limit"] is None
    assert default_config["memory"]["injection_template"] == ""

    shipped = PLUGIN_DIR / "config.default.toml"
    assert shipped.is_file(), "缺少随仓库分发的 config.default.toml"
    config_data = tomllib.loads(shipped.read_text(encoding="utf-8"))
    for section, fields in config_data.items():
        assert section in default_config, f"config.default.toml 中存在未知配置节：{section}"
        for field in fields:
            assert field in default_config[section], f"config.default.toml 中存在未知字段：{section}.{field}"
    print("ok: plugin importable, config model consistent")


def test_custom_size_limit_preserved_on_upgrade() -> None:
    raw = _legacy_1_2_0_config()
    raw["memory"]["size_limit"] = 12000
    default = plastic_plugin.PlasticMemoryPlugin.build_default_config()
    rebuilt = rebuild_plugin_config_data(default, raw)
    inst = plastic_plugin.create_plugin()
    normalized, _ = inst.normalize_plugin_config(rebuilt)
    assert normalized["memory"]["size_limit"] == 12000
    print("ok: customized size_limit preserved on upgrade")


def test_inject_continues_when_one_scope_read_fails() -> None:
    """某一作用域读取失败时，仍注入另一作用域已成功读取的内容。"""
    import asyncio
    import tempfile
    from unittest.mock import AsyncMock, MagicMock

    p = plastic_plugin.PlasticMemoryPlugin()
    tmp = Path(tempfile.mkdtemp(prefix="pm-smoke-"))
    stream_store = plastic_plugin.NoteStore(tmp / "chat_notes" / "stream-1.md")
    stream_store.write("聊天流演化指令\n")
    p._inject_when_empty = False
    p._size_limit = 8192
    p._global_store = plastic_plugin.NoteStore(tmp / "global.md")

    class FailingGlobalStore:
        def read(self) -> str:
            raise plastic_plugin.NoteStoreReadError("全局读取失败")

    p._global_store = FailingGlobalStore()
    p._get_chat_store = lambda _stream_id: stream_store
    p._set_context(
        MagicMock(
            config=MagicMock(get=AsyncMock(side_effect=lambda key, default=None: "麦麦")),
            logger=MagicMock(),
        )
    )

    kwargs: dict = {
        "messages": [{"role": "system", "content": "system prompt"}],
        "stream_id": "stream-1",
    }
    result = asyncio.run(p._inject(kwargs, p._injection_template))
    assert "modified_kwargs" in result
    injected = result["modified_kwargs"]["messages"][1]["content"]
    assert "聊天流演化指令" in injected
    assert "自我回馈本聊天流记录" in injected
    print("ok: inject continues with partial read success")


def test_inject_supports_maibot_1_2_context_items() -> None:
    """1.2 的 Item 载荷应实际插入记录，不能静默 continue。"""
    import asyncio
    import tempfile
    from unittest.mock import AsyncMock, MagicMock

    p = plastic_plugin.PlasticMemoryPlugin()
    tmp = Path(tempfile.mkdtemp(prefix="pm-items-"))
    global_store = plastic_plugin.NoteStore(tmp / "global.md")
    global_store.write("全局自我回馈\n")
    stream_store = plastic_plugin.NoteStore(tmp / "stream.md")
    p._inject_when_empty = False
    p._size_limit = 8192
    p._per_chat_size_limit = 4096
    p._global_store = global_store
    p._get_chat_store = lambda _stream_id: stream_store
    p._set_context(
        MagicMock(
            config=MagicMock(get=AsyncMock(return_value="麦麦")),
            logger=MagicMock(),
        )
    )

    system_item = {
        "item_type": "SystemMessageItem",
        "meta": {
            "item_id": "system-1",
            "logical_turn_id": None,
            "timestamp": "2026-08-19T12:00:00-07:00",
        },
        "parts": [{"type": "text", "text": "system prompt"}],
    }
    result = asyncio.run(
        p._inject(
            {
                "items": [system_item],
                "item_schema_version": 1,
                "session_id": "stream-1",
            },
            p._injection_template,
        )
    )

    items = result["modified_kwargs"]["items"]
    assert items[0] == system_item
    assert items[1]["item_type"] == "UserMessageItem"
    assert items[1]["meta"]["item_id"]
    assert items[1]["meta"]["item_id"] != "system-1"
    assert items[1]["meta"]["logical_turn_id"] is None
    assert "全局自我回馈" in items[1]["parts"][0]["text"]
    assert result["modified_kwargs"]["item_schema_version"] == 1
    print("ok: inject supports MaiBot 1.2 context items")


def test_compact_restores_when_file_cleared_during_llm() -> None:
    """压缩期间文件被清空时，应写入 LLM 压缩结果而非静默丢弃。"""
    import asyncio
    import tempfile
    from unittest.mock import MagicMock

    p = plastic_plugin.PlasticMemoryPlugin()
    tmp = Path(tempfile.mkdtemp(prefix="pm-smoke-"))
    store = plastic_plugin.NoteStore(tmp / "note.md")
    store.write("x" * 100)
    p._set_context(MagicMock(logger=MagicMock()))

    async def fake_compact_and_clear(_content: str, _size_limit: int, _scope_label: str) -> str:
        store.path.unlink(missing_ok=True)
        return "compressed\n"

    p._compact_content_with_llm = fake_compact_and_clear

    result_len = asyncio.run(p._compact(store, 50, "全局"))
    assert store.read() == "compressed\n"
    assert result_len == len("compressed\n")
    print("ok: compact restores when file cleared during llm")


def test_resolve_llm_route_prefers_task_names() -> None:
    assert plastic_plugin.resolve_llm_route("utils", ["utils", "planner", "replyer"]) == ("utils", None)
    assert plastic_plugin.resolve_llm_route("planner", ["utils", "planner"]) == ("planner", None)
    assert plastic_plugin.resolve_llm_route(" replyer ", ["replyer"]) == ("replyer", None)
    print("ok: Host task names route to task_name")


def test_resolve_llm_route_uses_model_name_when_not_a_task() -> None:
    assert plastic_plugin.resolve_llm_route("step-5-preview", ["utils", "planner", "replyer"]) == (
        None,
        "step-5-preview",
    )
    print("ok: concrete model names route to model_name")


def test_resolve_llm_route_listing_unavailable_falls_back_to_task() -> None:
    assert plastic_plugin.resolve_llm_route("utils", None) == ("utils", None)
    assert plastic_plugin.resolve_llm_route("utils", []) == ("utils", None)
    assert plastic_plugin.resolve_llm_route("", ["utils"]) == (None, None)
    print("ok: missing task list falls back to task_name")


def _plastic_llm_plugin(configured: str, tasks: list[str] | None):
    from types import SimpleNamespace

    captured: list[dict[str, object]] = []

    async def generate(**kwargs: object) -> dict[str, object]:
        captured.append(dict(kwargs))
        return {"success": True, "response": "ok"}

    async def get_available_models() -> list[str]:
        if tasks is None:
            raise RuntimeError("listing failed")
        return list(tasks)

    inst = plastic_plugin.PlasticMemoryPlugin()
    inst._set_context(
        SimpleNamespace(
            logger=SimpleNamespace(warning=lambda *_a, **_k: None),
            llm=SimpleNamespace(generate=generate, get_available_models=get_available_models),
        )
    )
    return inst, captured


def test_llm_generate_uses_task_name_not_model() -> None:
    import asyncio

    inst, captured = _plastic_llm_plugin("replyer", ["utils", "planner", "replyer"])
    asyncio.run(inst._llm_generate("hi", "replyer", temperature=0.3, max_tokens=100, timeout_ms=1000))
    assert captured, "expected an llm.generate call"
    kwargs = captured[0]
    assert kwargs.get("task_name") == "replyer"
    assert "model" not in kwargs
    assert "model_name" not in kwargs
    print("ok: plastic-memory LLM uses task_name, not model")


def test_llm_generate_uses_model_name_for_concrete_model() -> None:
    import asyncio

    inst, captured = _plastic_llm_plugin("step-5-preview", ["utils", "planner", "replyer"])
    asyncio.run(inst._llm_generate("hi", "step-5-preview"))
    kwargs = captured[0]
    assert kwargs.get("model_name") == "step-5-preview"
    assert "task_name" not in kwargs
    assert "model" not in kwargs
    print("ok: plastic-memory LLM uses model_name for concrete models")


def test_llm_generate_listing_failure_keeps_task_name() -> None:
    import asyncio

    inst, captured = _plastic_llm_plugin("utils", None)
    asyncio.run(inst._llm_generate("hi", "utils"))
    assert captured[0].get("task_name") == "utils"
    assert "model_name" not in captured[0]
    print("ok: plastic-memory LLM keeps task_name when listing fails")


def test_instruction_write_feedback() -> None:
    """演化指令写入工具：空内容不得静默写入/清空，且容忍 instruction/note/text 别名。"""
    import asyncio
    import tempfile

    p = plastic_plugin.PlasticMemoryPlugin()
    p._llm_rewrite_writes = False
    tmp = Path(tempfile.mkdtemp(prefix="pm-smoke-"))
    p._global_store = plastic_plugin.NoteStore(tmp / "note.md")
    p._size_limit = 100000
    p._global_store.write("原有重要内容\n")

    # 空 rewrite 必须被拒绝且不清空
    asyncio.run(p.rewrite_instruction(content="", scope="global"))
    assert p._global_store.read().strip() == "原有重要内容", "空 rewrite 不得清空演化指令"
    # instruction 别名应正确覆盖
    asyncio.run(p.rewrite_instruction(content="", scope="global", instruction="新演化指令内容"))
    assert "新演化指令内容" in p._global_store.read()
    # 空 append 必须被拒绝
    before = p._global_store.read()
    asyncio.run(p.append_instruction(content="", scope="global"))
    assert p._global_store.read() == before, "空 append 不应改动演化指令"
    # text 别名应生效
    asyncio.run(p.append_instruction(content="", scope="global", text="追加的一段"))
    assert "追加的一段" in p._global_store.read()


def _note_file(content: bytes = "记住小猫的名字\n".encode("utf-8")) -> Path:
    import tempfile

    path = Path(tempfile.mkdtemp(prefix="pm-note-")) / "note.md"
    path.write_bytes(content)
    return path


def test_failed_write_keeps_note() -> None:
    """写到一半失败时，演化指令必须还是原来的样子；写成功时文件权限不变。"""
    import pytest

    path = _note_file()
    path.chmod(0o640)
    store = plastic_plugin.NoteStore(path)
    # 孤立代理字符编码不了：旧写法先清空文件再编码，写完是个空文件
    with pytest.raises(UnicodeEncodeError):
        store.write("半个表情 \ud83d")
    assert store.read() == "记住小猫的名字\n"

    store.write("新内容\n")
    assert store.read() == "新内容\n"
    assert path.stat().st_mode & 0o777 == 0o640
    print("ok: failed write keeps the note")


def test_undecodable_note_is_read_and_kept() -> None:
    """不是有效 UTF-8 的文件照样读得出，原样另存一份且只报一次。"""
    raw = "记住小猫的名字\n".encode("utf-8") + "尾".encode("utf-8")[:2]
    path = _note_file(raw)
    store = plastic_plugin.NoteStore(path)
    with _captured_log() as lines:
        assert store.read() == "记住小猫的名字\n\ufffd"
        assert store.read() == "记住小猫的名字\n\ufffd"
    assert path.read_bytes() == raw, "读取不得改动原文件"
    kept = list(path.parent.glob("note.md.broken-*"))
    assert [item.read_bytes() for item in kept] == [raw]
    assert len(lines) == 1 and kept[0].name in lines[0]

    store.write(store.read() + "新的一条\n")
    assert store.read() == "记住小猫的名字\n\ufffd新的一条\n"
    assert kept[0].read_bytes() == raw
    print("ok: undecodable note is read and kept")


def _plugin_with_llm(note: str, answers: list[str]):
    """带一份全局演化指令的插件；LLM 依次给出 ``answers``，用完后重复最后一个。"""
    from types import SimpleNamespace

    requests: list[dict[str, object]] = []

    async def generate(**kwargs: object) -> dict[str, object]:
        requests.append(dict(kwargs))
        return {"success": True, "response": answers[min(len(requests), len(answers)) - 1]}

    async def get_available_models() -> list[str]:
        return ["replyer"]

    async def config_get(_key: str, default: object = None) -> object:
        return default

    inst = plastic_plugin.PlasticMemoryPlugin()
    inst._set_context(
        SimpleNamespace(
            paths=SimpleNamespace(data_dir=None),
            logger=logging.getLogger("plugin.com.0-hz.plastic-memory"),
            config=SimpleNamespace(get=config_get),
            llm=SimpleNamespace(generate=generate, get_available_models=get_available_models),
        )
    )
    inst._global_store = plastic_plugin.NoteStore(_note_file(note.encode("utf-8")))
    return inst, requests


def _backup(store: plastic_plugin.NoteStore) -> Path:
    return store.path.with_name("note.md.bak")


def _precompact(store: plastic_plugin.NoteStore) -> Path:
    return store.path.with_name("note.md.precompact")


def _polish_answer(text: str) -> str:
    """守规矩的模型给出的整理结果。"""
    return f"{plastic_plugin.POLISH_OPEN}\n{text}\n{plastic_plugin.POLISH_CLOSE}"


async def _call_and_wait(plugin: plastic_plugin.PlasticMemoryPlugin, call) -> dict[str, str]:
    """调用工具，并等它留下的后台任务（整理、压缩）做完。"""
    import asyncio

    result = await call
    while plugin._pending:
        await asyncio.gather(*plugin._pending)
    return result


def test_compact_keeps_the_note_before_it() -> None:
    """压缩结果换掉整份演化指令之前，原样留成一份 .precompact，只留一代；.bak 不归压缩管。"""
    import asyncio

    p, _ = _plugin_with_llm("旧" * 200 + "\n", [_polish_answer("新" * 90), _polish_answer("更新" * 45)])
    p._size_limit = 100
    store = p._global_store
    asyncio.run(p.compact_instructions())
    assert store.read() == "新" * 90 + "\n"
    assert _precompact(store).read_text(encoding="utf-8") == "旧" * 200 + "\n"

    store.write("又长了" * 50 + "\n")
    asyncio.run(p.compact_instructions())
    assert store.read() == "更新" * 45 + "\n"
    assert _precompact(store).read_text(encoding="utf-8") == "又长了" * 50 + "\n"
    assert not _backup(store).exists()
    print("ok: compact keeps the note before it")


def test_compact_answer_that_does_not_count_changes_nothing() -> None:
    """拒答、被截断的输出、标记之间只有一句「已完成」都不是压缩结果：演化指令和上一份 .precompact 都不动。"""
    import asyncio

    note = f"{plastic_plugin.POLISH_OPEN}{plastic_plugin.POLISH_CLOSE}" + "记住小猫的名字。" * 200
    for answer in (
        "抱歉，我无法处理这个请求。",
        "抱歉，我无法处理这个请求。" * 40,
        "短" * 900,  # 长度合适，但看不出写没写完
        f"{plastic_plugin.POLISH_OPEN}\n" + "短" * 900,  # 写到一半断了
        _polish_answer("已完成。"),
        _polish_answer("抱歉，我无法处理这个请求。" * 6),  # 标记之间不到上限的一成
        "",
    ):
        p, requests = _plugin_with_llm(note, [answer])
        p._size_limit = 1000
        store = p._global_store
        _precompact(store).write_text("上一份\n", encoding="utf-8")
        with _captured_log() as lines:
            message = asyncio.run(p.compact_instructions())["content"]
        assert "没有压成，内容未改动" in message, message
        assert store.read() == note
        assert _precompact(store).read_text(encoding="utf-8") == "上一份\n"
        assert len(lines) == 1 and "不算压缩结果" in lines[0], lines
        assert len(requests) == 1
    print("ok: compact answer that does not count changes nothing")


def test_compact_takes_only_what_stands_between_the_marks() -> None:
    """标记外面的话不写进演化指令；压得很短的好结果一次就收下；自己改过的模板后面也有标记的要求。"""
    import asyncio

    p, requests = _plugin_with_llm("旧" * 2000, [f"好的，压缩如下：\n\n{_polish_answer('新' * 150)}\n\n以上就是结果。"])
    p._size_limit = 1000
    p._compact_prompt_template = "我自己的模板：{note}"
    asyncio.run(p.compact_instructions())
    assert p._global_store.read() == "新" * 150 + "\n"
    assert len(requests) == 1
    template, marks = str(requests[0]["prompt"]).split("旧" * 2000)
    assert template == "我自己的模板："
    assert plastic_plugin.POLISH_OPEN in marks and plastic_plugin.POLISH_CLOSE in marks
    assert "polished" not in plastic_plugin.DEFAULT_COMPACT_PROMPT_TEMPLATE
    print("ok: compact takes only what stands between the marks")


def test_note_that_names_the_marks_or_the_end_of_thinking_is_compacted() -> None:
    """演化指令自己写着标记或 ``</think>`` 时也压得了，写的话意思还在。"""
    import asyncio

    start, end = plastic_plugin.POLISH_OPEN, plastic_plugin.POLISH_CLOSE
    note = f"整理要用标记：\n{start}\n正文\n{end}\n回复里别再漏出 </think>。" + "记" * 1000

    async def compact() -> tuple[str, str]:
        p, _ = _plugin_with_llm(note, [])
        p._size_limit = 1000

        async def generate(**kwargs: object) -> dict[str, object]:
            shown = str(kwargs["prompt"]).split("当前演化指令内容：\n")[1]
            assert shown.count(start) == shown.count(end) == 1  # 只在标记的要求里
            return {"success": True, "response": f"先想想。\n</think>{_polish_answer(shown[:200])}"}

        p.ctx.llm.generate = generate
        await p.compact_instructions()
        return p._global_store.read(), _precompact(p._global_store).read_text(encoding="utf-8")

    compacted, before = asyncio.run(compact())
    assert compacted.startswith("整理要用标记：\n「polished」\n正文\n「/polished」\n回复里别再漏出 「/think」。记记")
    assert before == note
    print("ok: note that names the marks or the end of thinking is compacted")


def test_compact_next_attempt_works_on_the_result_and_keeps_the_shortest() -> None:
    """仍超限时拿结果接着压；下一次被截断或更长时，留下已经得到的较短的一份。"""
    import asyncio

    first = "甲" * 1500
    for later in (f"{plastic_plugin.POLISH_OPEN}\n" + "乙" * 500, _polish_answer("丙" * 1800)):
        p, requests = _plugin_with_llm("记" * 2000, [_polish_answer(first), later])
        p._size_limit = 1000
        asyncio.run(p.compact_instructions())
        second = str(requests[1]["prompt"])
        assert first in second and "记" * 2000 not in second and plastic_plugin.POLISH_OPEN in second
        assert p._global_store.read() == first + "\n"
    print("ok: compact next attempt works on the result and keeps the shortest")


def test_compact_keeps_the_first_result_when_the_next_call_raises() -> None:
    """接着压的那次调用抛异常（比如 RPC 超时）：已经得到的较短的一份照样写入，工具也有回话。"""
    import asyncio

    first = "甲" * 1500
    p, _ = _plugin_with_llm("记" * 2000, [])
    p._size_limit = 1000
    calls: list[object] = []

    async def generate(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        if len(calls) > 1:
            raise RuntimeError("[E_TIMEOUT] 请求超时")
        return {"success": True, "response": _polish_answer(first)}

    p.ctx.llm.generate = generate
    message = asyncio.run(p.compact_instructions())["content"]
    assert len(calls) == 2 and p._global_store.read() == first + "\n"
    assert "只压短了一些" in message, message
    print("ok: compact keeps the first result when the next call raises")


def test_compact_counts_the_final_newline() -> None:
    """正文正好到上限时，加上结尾的换行还超一个字：接着压，不当作压好了。"""
    import asyncio

    p, requests = _plugin_with_llm("记" * 2000, [_polish_answer("甲" * 1000), _polish_answer("乙" * 900)])
    p._size_limit = 1000
    message = asyncio.run(p.compact_instructions())["content"]
    assert len(requests) == 2 and p._global_store.read() == "乙" * 900 + "\n"
    assert "压缩完成" in message, message
    print("ok: compact counts the final newline")


def test_failed_compact_does_not_bring_back_a_deleted_note() -> None:
    """压缩期间演化指令被删掉、压缩又没成：不把旧的那份写回去。"""
    import asyncio

    p, _ = _plugin_with_llm("记" * 2000, [])
    p._size_limit = 1000

    async def generate(**_: object) -> dict[str, object]:
        p._global_store.path.unlink()
        return {"success": True, "response": "抱歉，我无法处理这个请求。"}

    p.ctx.llm.generate = generate
    message = asyncio.run(p.compact_instructions())["content"]
    assert not p._global_store.path.exists()
    assert "当前 0 字符" in message, message  # 说的是文件现在的字数
    print("ok: failed compact does not bring back a deleted note")


def test_compact_says_when_the_note_is_still_over_the_limit() -> None:
    """压完仍超限时不能只说「压缩完成」：要说清是没压动，还是只压短了一些。"""
    import asyncio

    for answer, said in (("抱歉，我无法处理这个请求。", "内容未改动"), (_polish_answer("短" * 1500), "只压短了一些")):
        p, _ = _plugin_with_llm("记" * 2000, [answer])
        p._size_limit = 1000
        message = asyncio.run(p.compact_instructions())["content"]
        assert said in message and "仍超过上限" in message and "压缩完成" not in message, message
    print("ok: compact says when the note is still over the limit")


def test_rewrite_keeps_the_note_before_it() -> None:
    """覆盖连同随后的整理算一次替换：.bak 是覆盖之前的那份，整理不会把它顶掉。"""
    import asyncio

    p, requests = _plugin_with_llm("积累了很久的记忆\n", [_polish_answer("整理后的这一句")])
    asyncio.run(_call_and_wait(p, p.rewrite_instruction(content="只剩这一句")))
    store = p._global_store
    assert len(requests) == 1 and store.read() == "整理后的这一句\n"
    assert _backup(store).read_text(encoding="utf-8") == "积累了很久的记忆\n"
    print("ok: rewrite keeps the note before it")


def test_rewrite_over_the_limit_keeps_the_note_before_it() -> None:
    """超限的覆盖：整理关着、先于压缩、晚于压缩、自己也超限，.bak 都是覆盖之前的那份。"""
    import asyncio

    old = "积累了很久的记忆\n"
    new = "新" * 150
    compacted = "紧" * 60

    async def rewrite(polish: str | None, polish_last: bool) -> plastic_plugin.NoteStore:
        p, _ = _plugin_with_llm(old, [])
        p._size_limit = 100
        p._llm_rewrite_writes = polish is not None
        store = p._global_store

        async def generate(**kwargs: object) -> dict[str, object]:
            if "原始工具参数" not in str(kwargs["prompt"]):
                return {"success": True, "response": _polish_answer(compacted)}
            for _ in range(1000):  # polish_last：等压缩先写完
                if not polish_last or store.read() != new + "\n":
                    break
                await asyncio.sleep(0)
            return {"success": True, "response": _polish_answer(str(polish))}

        p.ctx.llm.generate = generate
        await _call_and_wait(p, p.rewrite_instruction(content=new))
        return store

    # (整理的回答, 整理是否晚于压缩, 最后的演化指令, 压缩前的那份)
    for polish, polish_last, final, replaced in (
        (None, False, compacted, new),
        ("整" * 80, False, "整" * 80, None),
        ("整" * 80, True, compacted, new),
        ("整" * 200, False, compacted, "整" * 200),
    ):
        store = asyncio.run(rewrite(polish, polish_last))
        assert store.read() == final + "\n"
        assert _backup(store).read_text(encoding="utf-8") == old
        if replaced is None:
            assert not _precompact(store).exists()
        else:
            assert _precompact(store).read_text(encoding="utf-8") == replaced + "\n"
    print("ok: rewrite over the limit keeps the note before it")


def test_polish_without_a_complete_pair_does_not_count() -> None:
    """拒答、闲聊、截断的输出没有一对完整的标记：原样写入的正文留着，日志里只有一行，不再问第二次。"""
    import asyncio

    start, end = plastic_plugin.POLISH_OPEN, plastic_plugin.POLISH_CLOSE
    answers = (
        "抱歉，我无法处理这个请求。",
        "抱歉，我无法处理这个请求。" * 30,
        "已完成。",
        f"抱歉，我不能把正文放在 {start} 和 {end} 之间。",
        f"抱歉，我不会用这一对标记：{start} 和 {end}",
        f"抱歉，我不能照做：\n{start} 和 {end} 之间没有可写的内容。",
        f"{start}\n记住小猫的",
        f"要放在 {start} 和 {end} 之间。\n先打草稿：\n{start}\n草稿\n{end}\n正式的：\n{start}\n记住小猫的",
        f"{start}\n\n{end}",
        f"{start}{end}",
        f"记住小猫的名字。\n{end}",
        # 宿主留在回答里的思考打过草稿，正式回答是拒答
        f"先打草稿：\n{start}\n草稿\n{end}\n</think>\n抱歉，我无法处理这个请求。",
    )
    for answer in answers:
        # 比拒答短的、差不多长的、长得多的
        for raw in ("喜欢猫", "记住小猫的名字。" * 4, "记住小猫的名字。" * 40):
            for tool, kept in (("rewrite_instruction", raw + "\n"), ("append_instruction", "旧的记忆\n" + raw + "\n")):
                p, requests = _plugin_with_llm("旧的记忆\n", [answer])
                with _captured_log() as lines:
                    asyncio.run(_call_and_wait(p, getattr(p, tool)(content=raw)))
                assert p._global_store.read() == kept, answer
                assert len(lines) == 1 and "不算整理结果" in lines[0], lines
                assert len(requests) == 1
    print("ok: polish without a complete pair does not count")


def test_polish_takes_only_what_stands_between_the_marks() -> None:
    """标记外面的话、代码块围栏、思考里提到的标记和草稿都不会写进演化指令。"""
    import asyncio

    start, end = plastic_plugin.POLISH_OPEN, plastic_plugin.POLISH_CLOSE
    body = "## 喜好\n\n- 喜欢猫"
    for answer in (
        f"{start}\n{body}\n{end}",
        f"{start}{body}{end}",
        f"{start}\r\n\r\n  {body}  \r\n{end}\r\n",
        f"```markdown\n{start}\n{body}\n{end}\n```",
        f"好的，整理如下：\n\n{start}\n{body}\n{end}\n\n以上就是整理后的正文。",
        f"第一行写 {start}，最后一行写 {end}。\n</think>\n\n{start}\n{body}\n{end}",
        f"{start} 开头，{end} 结尾。先打草稿：\n{start}\n草稿\n{end}\n</think>\n{start}\n{body}\n{end}",
        # 正式回答紧接在 </think> 后面，同一行
        f"先打草稿：\n{start}\n草稿\n{end}\n</think>{start}\n{body}\n{end}",
        # 结束标记又写了一遍：只认第一个
        f"{start}\n{body}\n{end}\n{end}",
        # 结束标记后面带着空格和 \r
        f"{start}\n{body}\n{end} \r\n以上就是整理后的正文。",
    ):
        p, _ = _plugin_with_llm("旧的记忆\n", [answer])
        asyncio.run(_call_and_wait(p, p.append_instruction(content="喜欢猫")))
        assert p._global_store.read() == f"旧的记忆\n{body}\n\n", answer
    print("ok: polish takes only what stands between the marks")


def test_polish_prompt_names_the_marks_after_any_template() -> None:
    """标记的要求接在模板后面：用户自己改过的模板也有，模板本身不动。"""
    import asyncio

    p, requests = _plugin_with_llm("", [_polish_answer("整理后")])
    p._rewrite_prompt_template = "我自己的模板：{raw_payload}"
    asyncio.run(_call_and_wait(p, p.append_instruction(content="喜欢猫")))
    template, marks = str(requests[0]["prompt"]).split("content: 喜欢猫")
    assert template == "我自己的模板："
    assert plastic_plugin.POLISH_OPEN in marks and plastic_plugin.POLISH_CLOSE in marks
    assert "polished" not in plastic_plugin.DEFAULT_REWRITE_PROMPT_TEMPLATE
    print("ok: polish prompt names the marks after any template")


def test_text_that_holds_the_marks_is_not_polished() -> None:
    """正文自己写着标记时分不清头尾：不问模型，原样留着，也不说后台会整理。"""
    import asyncio

    start, end = plastic_plugin.POLISH_OPEN, plastic_plugin.POLISH_CLOSE
    for raw in (f"整理要用标记：\n{start}\n正文\n{end}\n别忘了", f"只有开始 {start}", f"只有结束 {end}"):
        p, requests = _plugin_with_llm("旧的记忆\n", [_polish_answer(raw)])
        with _captured_log() as lines:
            result = asyncio.run(_call_and_wait(p, p.append_instruction(content=raw)))
        assert p._global_store.read() == f"旧的记忆\n{raw}\n"
        assert not requests and "整理" not in result["content"]
        assert len(lines) == 1
    print("ok: text that holds the marks is not polished")


def _configure(plugin: plastic_plugin.PlasticMemoryPlugin, **memory: str) -> None:
    plugin.set_plugin_config(
        {"plugin": {"config_version": plastic_plugin.CURRENT_CONFIG_VERSION}, "memory": memory}
    )


def _host() -> tuple[Path, Path]:
    """临时的宿主目录，返回其中的插件目录与数据目录。"""
    import tempfile

    root = Path(tempfile.mkdtemp(prefix="pm-host-")).resolve()
    code = root / "plugins" / "plastic"
    data = root / "data" / "plugins" / "com.0-hz.plastic-memory"
    code.mkdir(parents=True)
    data.mkdir(parents=True)
    (code / "plugin.py").write_text("", encoding="utf-8")
    return code, data


def _loaded_plugin(code: Path, data: Path, **memory: str) -> plastic_plugin.PlasticMemoryPlugin:
    """插件目录与数据目录换成临时的，按 ``[memory]`` 的设置走一遍真正的加载。"""
    import asyncio

    p, _ = _plugin_with_llm("", ["整理后"])
    p.ctx.paths.data_dir = data
    p._plugin_dir = code
    p._global_store = None
    _configure(p, **memory)
    asyncio.run(p.on_load())
    return p


def _write_files(folder: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")


def _files(folder: Path) -> dict[str, str]:
    return {
        str(path.relative_to(folder)): path.read_text(encoding="utf-8", errors="replace")
        for path in folder.rglob("*")
        if path.is_file()
    }


_OLD_NOTES = {
    "my_memory.md": "全局的记忆\n",
    "my_memory.md.bak": "覆盖之前\n",
    "my_memory.md.precompact": "压缩之前\n",
    "my_memory.md.broken-0a1b2c3d": "读不出的原件\n",
    "chat_notes/chat-1.md": "一号聊天\n",
    "chat_notes/chat-1.md.bak": "一号聊天覆盖之前\n",
    "chat_notes/chat-2.md": "二号聊天\n",
    "chat_notes/chat-2.md.tmp": "写到一半",
}


def test_notes_move_into_the_data_folder_at_load() -> None:
    """第一次加载就把插件目录里的演化指令连同旁边的文件全搬进数据目录，空目录删掉；再加载一次什么也不变。"""
    code, data = _host()
    _write_files(code, {**_OLD_NOTES, "README.md": "说明"})
    for _ in range(2):
        with _captured_log() as lines:
            p = _loaded_plugin(code, data)
        assert _files(code) == {"plugin.py": "", "README.md": "说明"}
        assert not (code / "chat_notes").exists()
        assert _files(data) == _OLD_NOTES
        assert p._global_store.read() == "全局的记忆\n"
        assert p._get_chat_store("chat-1").read() == "一号聊天\n"
    assert not any("搬" in line for line in lines), lines
    print("ok: notes move into the data folder at load")


def test_custom_relative_paths_move_too() -> None:
    """自定义的相对路径也从数据目录算起；0.4.8 及更早留在默认目录里的一起归到配置的目录。"""
    code, data = _host()
    _write_files(
        code,
        {
            "data/memo.txt": "全局的记忆\n",
            "data/memo.txt.bak": "覆盖之前\n",
            "data/chats/chat-1.md": "一号聊天\n",
            "chat_notes/chat-2.md": "二号聊天\n",
        },
    )
    p = _loaded_plugin(code, data, note_file="data/memo.txt", per_chat_note_folder="data/chats")
    assert _files(data) == {
        "data/memo.txt": "全局的记忆\n",
        "data/memo.txt.bak": "覆盖之前\n",
        "data/chats/chat-1.md": "一号聊天\n",
        "data/chats/chat-2.md": "二号聊天\n",
    }
    assert sorted(path.name for path in code.iterdir()) == ["plugin.py"]
    assert p._global_store.path == data / "data" / "memo.txt"
    assert p._get_chat_store("chat-2").path == data / "data" / "chats" / "chat-2.md"
    print("ok: custom relative paths move too")


def test_absolute_paths_stay() -> None:
    """绝对路径照旧，那里的文件一个也不动；默认目录里剩下的归到配置的目录。"""
    code, data = _host()
    away = code.parent.parent / "away"
    _write_files(away, {"memo.md": "全局的记忆\n", "chats/chat-1.md": "一号聊天\n"})
    _write_files(code, {"chat_notes/chat-2.md": "二号聊天\n"})
    p = _loaded_plugin(code, data, note_file=str(away / "memo.md"), per_chat_note_folder=str(away / "chats"))
    assert p._global_store.path == away / "memo.md"
    assert _files(away) == {
        "memo.md": "全局的记忆\n",
        "chats/chat-1.md": "一号聊天\n",
        "chats/chat-2.md": "二号聊天\n",
    }
    assert _files(code) == {"plugin.py": ""} and _files(data) == {}
    print("ok: absolute paths stay")


def test_file_already_at_the_new_place_wins() -> None:
    """两边都有：内容相同就删掉旧的；不同就用新位置的，旧的连同它的 .bak 留在原处，日志里一行写明两处。"""
    code, data = _host()
    _write_files(code, _OLD_NOTES)
    _write_files(data, {"my_memory.md": "新位置的记忆\n", "chat_notes/chat-1.md": "一号聊天\n"})
    for _ in range(2):
        with _captured_log() as lines:
            p = _loaded_plugin(code, data)
        assert p._global_store.read() == "新位置的记忆\n"
        assert _files(code) == {
            "plugin.py": "",
            **{name: text for name, text in _OLD_NOTES.items() if name.startswith("my_memory")},
        }
        assert _files(data) == {
            "my_memory.md": "新位置的记忆\n",
            **{name: text for name, text in _OLD_NOTES.items() if name.startswith("chat_notes")},
        }
        both = [line for line in lines if "内容不同" in line]
        assert len(both) == 1 and str(code / "my_memory.md") in both[0] and str(data / "my_memory.md") in both[0]
    print("ok: file already at the new place wins")


def test_link_at_the_new_place_keeps_the_note() -> None:
    """新位置上是指向旧文件的链接（照着警告做了链接而不是复制）：换成真的文件，不能把唯一的一份删掉。"""
    code, data = _host()
    notes = {"my_memory.md": "全局的记忆\n", "chat_notes/chat-1.md": "一号聊天\n"}
    _write_files(code, notes)
    (data / "chat_notes").mkdir()
    for name in notes:
        (data / name).symlink_to(code / name)
    p = _loaded_plugin(code, data)
    assert _files(data) == notes and _files(code) == {"plugin.py": ""}
    assert not any(path.is_symlink() for path in data.rglob("*"))
    assert p._global_store.read() == "全局的记忆\n"
    assert p._get_chat_store("chat-1").read() == "一号聊天\n"
    print("ok: link at the new place keeps the note")


def test_differing_chat_note_is_warned_about_once() -> None:
    """默认设置下配置的目录就是默认目录：同一对目录只走一遍，一份冲突只说一次。"""
    code, data = _host()
    _write_files(code, {"chat_notes/chat-1.md": "旧位置的聊天\n"})
    _write_files(data, {"chat_notes/chat-1.md": "新位置的聊天\n"})
    with _captured_log() as lines:
        _loaded_plugin(code, data)
    assert sum("内容不同" in line for line in lines) == 1, lines
    print("ok: differing chat note is warned about once")


def test_absolute_chat_folder_in_the_plugin_folder_stays() -> None:
    """绝对路径指向插件目录自己的 chat_notes：那里就是配置的目录，不搬出去再搬回来。"""
    code, data = _host()
    _write_files(code, {"chat_notes/chat-1.md": "一号聊天\n"})
    with _captured_log() as lines:
        for _ in range(2):
            _loaded_plugin(code, data, per_chat_note_folder=str(code / "chat_notes"))
    assert not any("搬" in line for line in lines), lines
    assert _files(code) == {"plugin.py": "", "chat_notes/chat-1.md": "一号聊天\n"} and _files(data) == {}
    print("ok: absolute chat folder in the plugin folder stays")


def test_move_cut_off_at_any_step_loses_nothing() -> None:
    """搬到任何一步时进程没了：每一份至少还有一处完整的，下次加载搬完。"""
    import os
    from unittest.mock import patch

    class Killed(BaseException):
        """进程在这一步没了。"""

    def cut_after(steps: int) -> bool:
        """做完 ``steps`` 步、下一步做到一半时打断；返回有没有打断。"""
        code, data = _host()
        _write_files(code, _OLD_NOTES)
        left = [steps]

        def step(real, half=None):
            def run(*args, **kwargs):
                if left[0] == 0:
                    if half:
                        half(*args)
                    raise Killed
                left[0] -= 1
                return real(*args, **kwargs)

            return run

        def half_copy(source: Path, target: Path) -> None:
            target.write_bytes(source.read_bytes()[:5])

        killed = False
        with (
            patch.object(shutil, "copy2", step(shutil.copy2, half_copy)),
            patch.object(os, "fsync", step(os.fsync)),
            patch.object(os, "replace", step(os.replace)),
            patch.object(Path, "unlink", step(Path.unlink)),
            patch.object(os, "removedirs", step(os.removedirs)),
        ):
            try:
                _loaded_plugin(code, data)
            except Killed:
                killed = True
        before, after = _files(code), _files(data)
        for name, text in _OLD_NOTES.items():
            assert text in (before.get(name), after.get(name)), (steps, name)
        p = _loaded_plugin(code, data)
        assert _files(data) == _OLD_NOTES and _files(code) == {"plugin.py": ""}, steps
        assert not (code / "chat_notes").exists()
        assert p._global_store.read() == "全局的记忆\n"
        return killed

    steps = 0
    while cut_after(steps):
        steps += 1
    # 每个文件五步：复制、落盘、改名、目录落盘、删旧的；最后删空目录
    assert steps == 5 * len(_OLD_NOTES) + 1
    print("ok: move cut off at any step loses nothing")


def test_failed_move_goes_on_at_the_old_place() -> None:
    """搬不过去（新位置写不了）：照常加载，读写都在旧位置，警告只有一行；下次加载接着搬。"""
    import asyncio
    from unittest.mock import patch

    code, data = _host()
    _write_files(code, _OLD_NOTES)

    def full(source: Path, target: Path) -> None:
        if data in target.parents:
            raise OSError(28, "No space left on device")
        real_copy(source, target)

    real_copy = shutil.copy2
    with patch.object(shutil, "copy2", full), _captured_log() as lines:
        p = _loaded_plugin(code, data)
        p._llm_rewrite_writes = False
        result = asyncio.run(p._inject({"messages": [], "stream_id": "chat-1"}, p._injection_template))
        asyncio.run(p.append_instruction(content="新的一条"))
        asyncio.run(p.rewrite_instruction(content="换掉的一条", scope="stream", stream_id="chat-1"))
    injected = result["modified_kwargs"]["messages"][0]["content"]
    assert "全局的记忆" in injected and "一号聊天" in injected
    assert sum("没搬完" in line for line in lines) == 1, lines
    assert _files(data) == {}
    now = {
        **_OLD_NOTES,
        "my_memory.md": "全局的记忆\n新的一条\n",
        "chat_notes/chat-1.md": "换掉的一条\n",
        "chat_notes/chat-1.md.bak": "一号聊天\n",
    }
    assert _files(code) == {"plugin.py": "", **now}

    # 数据目录整个用不了时也照常加载
    broken = code.parent.parent / "broken"
    broken.write_text("", encoding="utf-8")
    assert _loaded_plugin(code, broken)._global_store.read() == "全局的记忆\n新的一条\n"
    with patch.object(Path, "iterdir", side_effect=PermissionError("列不出来")):
        assert _loaded_plugin(code, data)._get_chat_store("chat-1").read() == "换掉的一条\n"

    # 改设置时已经搬得过去了：打开着的存储跟着换位置，正在写的还握着同一把锁
    store, chat_store = p._global_store, p._get_chat_store("chat-1")
    asyncio.run(p.on_config_update("self", {}, "1"))
    assert _files(data) == now and _files(code) == {"plugin.py": ""}
    assert p._global_store is store and store.path == data / "my_memory.md"
    assert p._get_chat_store("chat-1") is chat_store and chat_store.read() == "换掉的一条\n"
    print("ok: failed move goes on at the old place")


def test_failed_copy_does_not_let_an_older_default_note_win() -> None:
    """配置目录里现在的那份一次没搬成：默认目录里更早的那份不能抢先占住新位置。"""
    from unittest.mock import patch

    code, data = _host()
    _write_files(code, {"chats/chat-1.md": "现在的记忆\n", "chat_notes/chat-1.md": "更早的记忆\n"})
    real_copy = shutil.copy2

    def fail_once(source: Path, target: Path) -> None:
        if source.parent == code / "chats":
            raise OSError(28, "No space left on device")
        real_copy(source, target)

    with patch.object(shutil, "copy2", fail_once), _captured_log() as lines:
        p = _loaded_plugin(code, data, per_chat_note_folder="chats")
    assert p._get_chat_store("chat-1").read() == "现在的记忆\n"
    assert sum("没搬完" in line for line in lines) == 1, lines
    p = _loaded_plugin(code, data, per_chat_note_folder="chats")
    assert p._get_chat_store("chat-1").read() == "现在的记忆\n"
    print("ok: failed copy does not let an older default note win")


def test_changed_chat_folder_takes_the_default_notes_along() -> None:
    """运行中改了 per_chat_note_folder：默认目录里的一次搬过去，已打开的聊天流跟着换；全局的那份不动。"""
    import asyncio

    code, data = _host()
    _write_files(data, {"chat_notes/global.md": "全局的记忆\n", "chat_notes/chat-1.md": "一号聊天\n"})
    _write_files(data, {"third/chat-3.md": "三号聊天\n"})
    p = _loaded_plugin(code, data, note_file="chat_notes/global.md")
    store = p._get_chat_store("chat-1")
    assert p._get_chat_store("chat-3").read() == ""
    bare = p._get_chat_store("chat-4")  # 改设置前打开过、还没有演化指令的聊天流

    _configure(p, note_file="chat_notes/global.md", per_chat_note_folder="third")
    asyncio.run(p.on_config_update("self", {}, "1"))
    assert _files(data) == {
        "chat_notes/global.md": "全局的记忆\n",
        "third/chat-1.md": "一号聊天\n",
        "third/chat-3.md": "三号聊天\n",
    }
    assert p._global_store.read() == "全局的记忆\n"
    assert p._get_chat_store("chat-1") is store and store.read() == "一号聊天\n"
    assert p._get_chat_store("chat-3").read() == "三号聊天\n"
    assert p._get_chat_store("chat-4") is bare and bare.path == data / "third" / "chat-4.md"
    bare.write("四号聊天\n")
    assert _files(data / "third")["chat-4.md"] == "四号聊天\n" and "chat-4.md" not in _files(data / "chat_notes")
    print("ok: changed chat folder takes the default notes along")


def test_two_names_of_one_folder_lose_nothing() -> None:
    """配置的目录与默认目录其实是同一个（macOS 不分大小写、挂载了两次）：不能当成两份删掉一份。"""
    import os
    from unittest.mock import patch

    code, data = _host()
    _write_files(data, {"chat_notes/chat-1.md": "一号聊天\n"})
    # 用链接代替，解析路径时不展开它
    (data / "Chat_Notes").symlink_to(data / "chat_notes")
    with patch.object(Path, "resolve", lambda self, strict=False: Path(os.path.abspath(self))):
        p = _loaded_plugin(code, data, per_chat_note_folder="Chat_Notes")
        assert p._get_chat_store("chat-1").read() == "一号聊天\n"
    print("ok: two names of one folder lose nothing")


def test_unusable_chat_folder_keeps_the_memory() -> None:
    """自定义目录用不了时照常加载、照常注入全局与本聊天流的演化指令，写入落在默认目录。"""
    import asyncio

    # "blocked" 是个文件，建不出目录；"/proc" 目录在，但搬不进文件
    for folder in ("blocked", "blocked/notes", "/proc"):
        code, data = _host()
        _write_files(data, {"blocked": ""})
        _write_files(code, {"chat_notes/chat-1.md": "默认目录里的记忆\n"})

        with _captured_log() as lines:
            p = _loaded_plugin(code, data, per_chat_note_folder=folder)
            p._llm_rewrite_writes = False
            p._global_store.write("全局的记忆\n")
            result = asyncio.run(p._inject({"messages": [], "stream_id": "chat-1"}, p._injection_template))
            asyncio.run(p.append_instruction(content="新的一条", scope="stream", stream_id="chat-1"))
        assert sum("没搬完" in line for line in lines) == 1, lines

        injected = result["modified_kwargs"]["messages"][0]["content"]
        assert "全局的记忆" in injected and "默认目录里的记忆" in injected
        assert _files(code) == {"plugin.py": ""}
        if folder != "/proc":  # 还没有演化指令的聊天流也有地方写
            asyncio.run(p.append_instruction(content="第一条", scope="stream", stream_id="chat-2"))
            assert (data / "chat_notes" / "chat-2.md").read_text(encoding="utf-8") == "第一条\n"
        assert (data / "chat_notes" / "chat-1.md").read_text(encoding="utf-8") == "默认目录里的记忆\n新的一条\n"

    # 目录修好后再加载：搬过去
    _loaded_plugin(code, data, per_chat_note_folder="fixed")
    assert _files(data / "fixed") == {"chat-1.md": "默认目录里的记忆\n新的一条\n"}
    print("ok: unusable chat folder keeps the memory")


def test_unreachable_note_is_a_read_error() -> None:
    """连文件在不在都查不了时（目录没有权限、名字过长）算读取失败，不拖累另一份演化指令。"""
    import tempfile

    import pytest

    store = plastic_plugin.NoteStore(Path(tempfile.mkdtemp(prefix="pm-note-")) / ("长" * 200 + ".md"))
    with pytest.raises(plastic_plugin.NoteStoreReadError):
        store.read()
    print("ok: unreachable note is a read error")


def test_tool_texts_promise_only_declared_parameters() -> None:
    """宿主会去掉没声明的参数：工具说明与报错里不能让模型改用它们传正文。"""
    import re

    p = plastic_plugin.PlasticMemoryPlugin()
    tools = [item for item in p.get_components() if item["name"].endswith("_instruction")]
    assert len(tools) == 2
    for tool in tools:
        texts = f"{tool} {p._empty_write_error(tool['name'], rewrite=tool['name'].startswith('rewrite'))}"
        assert "content" in texts
        assert not re.search(r"\b(instruction|note|text)\b", texts), texts
    print("ok: tool texts promise only declared parameters")


def test_polish_replaces_the_appended_piece() -> None:
    """整理换掉的是刚写入的那一段，不是前面碰巧相同的文字。"""
    import asyncio

    async def append(note: str, **arguments: str) -> str:
        p, _ = _plugin_with_llm(note, [_polish_answer("整理后")])
        await _call_and_wait(p, p.append_instruction(**arguments))
        return p._global_store.read()

    assert asyncio.run(append("喜欢猫\n别的\n", content="喜欢猫")) == "喜欢猫\n别的\n整理后\n\n"
    assert (
        asyncio.run(append("喜欢猫\n甲\n乙\n", content="喜欢猫", insert_after_string="甲\n"))
        == "喜欢猫\n甲\n整理后\n乙\n"
    )
    print("ok: polish replaces the appended piece")


def main() -> None:
    test_plugin_importable()
    test_tool_texts_promise_only_declared_parameters()
    test_polish_replaces_the_appended_piece()
    test_notes_move_into_the_data_folder_at_load()
    test_custom_relative_paths_move_too()
    test_absolute_paths_stay()
    test_file_already_at_the_new_place_wins()
    test_link_at_the_new_place_keeps_the_note()
    test_differing_chat_note_is_warned_about_once()
    test_absolute_chat_folder_in_the_plugin_folder_stays()
    test_move_cut_off_at_any_step_loses_nothing()
    test_failed_move_goes_on_at_the_old_place()
    test_failed_copy_does_not_let_an_older_default_note_win()
    test_changed_chat_folder_takes_the_default_notes_along()
    test_two_names_of_one_folder_lose_nothing()
    test_unusable_chat_folder_keeps_the_memory()
    test_unreachable_note_is_a_read_error()
    test_compact_keeps_the_note_before_it()
    test_compact_answer_that_does_not_count_changes_nothing()
    test_compact_takes_only_what_stands_between_the_marks()
    test_note_that_names_the_marks_or_the_end_of_thinking_is_compacted()
    test_compact_next_attempt_works_on_the_result_and_keeps_the_shortest()
    test_compact_keeps_the_first_result_when_the_next_call_raises()
    test_compact_counts_the_final_newline()
    test_failed_compact_does_not_bring_back_a_deleted_note()
    test_compact_says_when_the_note_is_still_over_the_limit()
    test_rewrite_keeps_the_note_before_it()
    test_rewrite_over_the_limit_keeps_the_note_before_it()
    test_polish_without_a_complete_pair_does_not_count()
    test_polish_takes_only_what_stands_between_the_marks()
    test_polish_prompt_names_the_marks_after_any_template()
    test_text_that_holds_the_marks_is_not_polished()
    test_failed_write_keeps_note()
    test_undecodable_note_is_read_and_kept()
    test_instruction_write_feedback()
    test_resolve_llm_route_prefers_task_names()
    test_resolve_llm_route_uses_model_name_when_not_a_task()
    test_resolve_llm_route_listing_unavailable_falls_back_to_task()
    test_llm_generate_uses_task_name_not_model()
    test_llm_generate_uses_model_name_for_concrete_model()
    test_llm_generate_listing_failure_keeps_task_name()
    test_resolve_effective_defaults()
    test_legacy_compact_model_follows_replyer()
    test_max_tokens_is_the_configured_number_or_32768()
    test_build_rewrite_payload_excludes_host_context()
    test_empty_content_with_host_context_skips_llm()
    test_prepare_instruction_write_schedules_async_notice()
    test_default_prompt_templates_recommend_markdown()
    test_verbose_injection_templates_follow_new_default()
    test_build_rewrite_payload_excludes_scope_and_anchor()
    test_inject_continues_when_one_scope_read_fails()
    test_inject_supports_maibot_1_2_context_items()
    test_compact_restores_when_file_cleared_during_llm()
    test_legacy_runtime_default_follows_code_not_file()
    test_restore_shipped_config_template()
    test_ensure_shipped_config_present_when_missing()
    test_version_upgrade_preserves_user_fields()
    test_runner_save_path_preserves_content()
    test_none_values_never_persisted()
    test_webui_blank_optional_scalars_normalize()
    test_custom_size_limit_preserved_on_upgrade()
    print("\n全部冒烟测试通过")


if __name__ == "__main__":
    main()
