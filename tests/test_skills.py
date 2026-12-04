"""技能（Skill）多行 YAML frontmatter 解析、附属参考文件加载与异常告警回归。"""

import logging
from pathlib import Path

import pytest
from test_harness_core import FakeConnection, make_store

from qq_agent_harness.contracts import ConversationScope, ToolContext
from qq_agent_harness.registry import ToolRegistry
from qq_agent_harness.skills import build_tools, discover_skills, parse_skill_header


def test_parse_skill_header_supports_folded_literal_and_continuation_lines() -> None:
    folded = (
        "---\n"
        "name: singing\n"
        "description: >-\n"
        "  第一行说明\n"
        "  第二行合并\n"
        "\n"
        "  第二段内容\n"
        "notes: |\n"
        "  name: fake-hijack\n"
        "  description: fake-desc\n"
        "---\n"
        "# 正文标题\n内容\n"
    )
    name, desc, body = parse_skill_header(folded, "fallback")
    assert name == "singing"
    assert desc == "第一行说明 第二行合并\n\n第二段内容"
    assert body.startswith("# 正文标题")

    literal = (
        "---\n"
        "name: 'multi-lit'\n"
        "description: |\n"
        "  line A\n"
        "  line B\n"
        "---\n"
        "body\n"
    )
    name2, desc2, _ = parse_skill_header(literal, "fallback")
    assert name2 == "multi-lit"
    assert desc2 == "line A\nline B"

    continuation = (
        "---\n"
        "name: cont-skill\n"
        "description: first part\n"
        "  second part\n"
        "  third part\n"
        "---\n"
        "body\n"
    )
    name3, desc3, _ = parse_skill_header(continuation, "fallback")
    assert name3 == "cont-skill"
    assert desc3 == "first part second part third part"


async def test_skill_load_reference_file_boundaries_and_warnings(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = make_store(tmp_path)
    store.settings.groups["a"].policy.categories["skills"] = True
    store.settings.runtime.config_text_max_bytes = 2048

    # 1. 目录型技能 + 附属参考文件
    store.save_file(
        "skills/audio-kit/SKILL.md",
        "---\nname: audio-kit\ndescription: >\n  音频合成\n  与检查\n---\n主流程说明。\n",
        expected_sha=None,
    )
    store.save_file(
        "skills/audio-kit/refs/presets.md",
        "Khim = program 15\n",
        expected_sha=None,
    )
    # 2. 另一个目录型技能（用于验证禁止跨技能目录读取）
    store.save_file(
        "skills/other-skill/SKILL.md",
        "---\nname: other-skill\ndescription: 其他技能\n---\n其他内容。\n",
        expected_sha=None,
    )
    store.save_file(
        "skills/other-skill/secret.md",
        "not allowed\n",
        expected_sha=None,
    )
    # 3. 单文件技能
    store.save_file(
        "skills/quick.md",
        "---\nname: quick\ndescription: 单文件规范\n---\n内容。\n",
        expected_sha=None,
    )
    # 4. 异常技能：非法 UTF-8、超大、重名
    (tmp_path / "skills" / "broken.md").write_bytes(b"\xff\xfe\x80invalid")
    (tmp_path / "skills" / "huge.md").write_text("x" * 3000, encoding="utf-8")
    store.save_file(
        "skills/dup.md",
        "---\nname: quick\ndescription: 重复名称\n---\n重复。\n",
        expected_sha=None,
    )

    with caplog.at_level(logging.WARNING, logger="qq_agent_harness.skills"):
        catalog = discover_skills(store)
    assert [item.name for item in catalog] == ["audio-kit", "other-skill", "quick"]
    audio_summary = next(item for item in catalog if item.name == "audio-kit")
    assert audio_summary.description == "音频合成 与检查"
    assert any("broken.md" in rec.getMessage() for rec in caplog.records)
    assert any("huge.md" in rec.getMessage() for rec in caplog.records)
    assert any("dup.md" in rec.getMessage() for rec in caplog.records)

    reg = ToolRegistry(lambda: store.settings)
    for tool in build_tools(lambda: store):
        reg.add(tool)
    ctx = ToolContext(
        ConversationScope(bot_id="b", kind="group", peer_id="a"), "t-skill", FakeConnection()
    )

    # 加载主 SKILL.md 返回附属文件清单
    main_res = await reg.execute(ctx, "skill__load", {"name": "audio-kit"})
    assert main_res.status == "ok" and isinstance(main_res.data, dict)
    assert main_res.data["files"] == ["refs/presets.md"]

    # 按 file 参数读取合法附属文件
    ref_res = await reg.execute(
        ctx, "skill__load", {"name": "audio-kit", "file": "refs/presets.md"}
    )
    assert ref_res.status == "ok" and isinstance(ref_res.data, dict)
    assert ref_res.data["content"] == "Khim = program 15\n"
    assert ref_res.data["path"] == "skills/audio-kit/refs/presets.md"

    # 拒绝越界路径（包含尝试读取 harness.toml 或跨技能目录）
    for bad_file in (
        "../../harness.toml",
        "../other-skill/secret.md",
        "/etc/passwd",
        "refs\\presets.md",
        "C:presets.md",
    ):
        denied = await reg.execute(ctx, "skill__load", {"name": "audio-kit", "file": bad_file})
        assert denied.status == "error" and denied.error_type == "InvalidArguments"

    # 若平台支持软链接，拒绝读取指向外部或 harness.toml 的符号链接
    sym = tmp_path / "skills" / "audio-kit" / "leak.toml"
    try:
        sym.symlink_to(store.path)
    except OSError:
        pass
    else:
        sym_res = await reg.execute(ctx, "skill__load", {"name": "audio-kit", "file": "leak.toml"})
        assert sym_res.status == "error" and sym_res.error_type == "InvalidArguments"

    # 单文件技能拒绝 file 参数；不存在的附属文件返回 FileNotFound
    single_err = await reg.execute(ctx, "skill__load", {"name": "quick", "file": "a.md"})
    assert single_err.status == "error" and single_err.error_type == "InvalidOperation"
    miss_err = await reg.execute(ctx, "skill__load", {"name": "audio-kit", "file": "missing.md"})
    assert miss_err.status == "error" and miss_err.error_type == "FileNotFound"
