import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from conftest import module
from test_mai_insights.config_models import TargetRule


def make(tmp_path):
    p = module.Plugin()
    p.set_plugin_config({"plugin": {"config_version": "0.1.0"}, "batch_max_items": 1, "batch_max_chars": 500})
    p.store = module.StateFile(tmp_path / "insights.json", module.initial_state())
    p.logical_now = lambda: datetime.fromisoformat("2026-11-27T12:00:00+08:00")
    p._set_context(SimpleNamespace(api=SimpleNamespace(get=AsyncMock(return_value=None)), logger=Mock()))
    return p


async def test_collection_uses_zero_models_and_batch_commits_only_after_reduce(tmp_path, json_wrap):
    p = make(tmp_path)
    p.config.max_items = 1  # 精选容量不能截断原料
    for i in range(3):
        p.add_item(
            title=f"材料{i}",
            summary=f"摘要{i}",
            url=f"https://news.example/{i}",
            published_at=p.logical_now(),
            source="f",
        )
    assert len(p.today_items()) == 3
    item_id = p.today_items()[0]["id"]
    output = json.dumps(
        {"overview": "全貌", "insights": [{"item_id": item_id, "text": "好玩的角度"}]}, ensure_ascii=False
    )
    p.generate = AsyncMock(return_value=json_wrap(output))
    await p.prepare(force=True)
    assert p.generate.await_count >= 4
    assert all(row["digested"] for row in p.today_items())
    p.scope_gate.remember(module.ChatIdentity("qq", "u", "g", "s"), 10)
    p.config.targets = [TargetRule(chat="qq:group:g", subscribe=["*"])]
    assert len((await p.api_today(stream_id="s"))["data"]["items"]) == 1
    assert (await p.api_today())["data"]["items"] == []
    p.config.targets = []
    assert (await p.api_today(stream_id="s"))["data"]["items"] == []
    before = p.generate.await_count
    await p.prepare(force=True)
    assert p.generate.await_count == before


@pytest.mark.parametrize(
    "output",
    [
        "not json",
        '```json\n{"overview":"全貌", "insights":[]}',
        '```json\n{"overview":"全貌", "insights":[]}\n```\n解释',
        '```json\n{"overview":"全貌", "insights":[{"item_id":"unknown", "text":"角度"}]}\n```',
    ],
)
async def test_failed_digest_keeps_all_raw_items_pending(tmp_path, output):
    p = make(tmp_path)
    p.add_item(
        title="材料", summary="原文", url="https://news.example/a", published_at=p.logical_now(), source="f"
    )
    p.generate = AsyncMock(return_value=output)
    await p.prepare(force=True)
    assert not p.today_items()[0].get("digested")
    assert "digest_at" not in p.store.data


async def test_direct_group_topics_json_becomes_readable_summary(tmp_path, json_wrap):
    p = make(tmp_path)
    p.ctx.message = SimpleNamespace(
        get_by_time_in_chat=AsyncMock(
            return_value=[{"processed_plain_text": "今天讨论了新版本", "user_id": "u", "platform": "qq"}]
        )
    )
    p.generate = AsyncMock(
        return_value=json_wrap('{"topics":[{"title":"新版本","body":"支持了更方便的操作。"}]}')
    )
    items, text = await p.group_summary_structured("s")
    assert items == [{"title": "新版本", "body": "支持了更方便的操作。"}]
    assert text == "- 新版本：支持了更方便的操作。"
    p.generate.assert_awaited_once()


async def test_new_observation_sources_are_always_muted_and_have_tags(tmp_path):
    p = make(tmp_path)
    p.set_plugin_config(
        {
            "plugin": {"config_version": "0.1.0"},
            "observe_groups": [{"group": "group:observed", "tags": ["tech"]}],
        }
    )
    assert p.observation("qq", "observed")
    assert p.source_tags("group:qq:observed") == ["tech"]
    response = await p.guard_send(
        message={"platform": "qq", "message_info": {"group_info": {"group_id": "observed"}}}
    )
    assert response["action"] == "abort"


async def test_optional_search_enrichment_is_bounded_and_material_reaches_digest(tmp_path):
    p = make(tmp_path)
    p.config.batch_max_chars = 10000
    p.config.max_enrich_per_digest = 1
    for i in range(2):
        p.add_item(
            title=f"材料{i}",
            summary="摘要",
            url=f"https://news.example/{i}",
            published_at=p.logical_now(),
            source="f",
        )
    p.call_optional = AsyncMock(side_effect=[None, {"text": "补充的正文"}])
    p.generate = AsyncMock(return_value=json.dumps({"overview": "总览", "insights": []}))
    await p.prepare(force=True)
    calls = [call for call in p.call_optional.await_args_list if call.args[0] == "zeyr.better-search.fetch"]
    assert len(calls) == 1
    assert "补充的正文" in p.generate.await_args_list[0].args[0]
    assert all(row["digested"] for row in p.today_items())


async def test_digest_does_not_mix_observation_groups_with_other_sources(tmp_path):
    p = make(tmp_path)
    for source, title in [("group:qq:private", "仅观察群可见"), ("public", "公开摘要")]:
        p.add_item(title=title, summary=title, url="", published_at=p.logical_now(), source=source)
    p.generate = AsyncMock(return_value=json.dumps({"overview": "摘要", "insights": []}))

    await p.prepare(force=True)

    prompts = [call.args[0] for call in p.generate.await_args_list]
    assert len(prompts) == 2
    assert "仅观察群可见" in prompts[0] and "公开摘要" not in prompts[0]
    assert "公开摘要" in prompts[1] and "仅观察群可见" not in prompts[1]
    assert all(row["digested"] for row in p.today_items())


async def test_runner_failure_only_defers_affected_source(tmp_path):
    class RPCError(Exception):
        pass

    plugin = make(tmp_path)
    for source in ("group:qq:observed", "feed"):
        plugin.add_item(
            title=source, summary="材料", url="", published_at=plugin.logical_now(), source=source
        )
    plugin.ctx.llm = SimpleNamespace(
        generate=AsyncMock(
            side_effect=[RPCError(), {"success": True, "response": '{"overview":"新闻","insights":[]}'}]
        )
    )
    await plugin.prepare()
    await plugin.prepare()
    assert plugin.ctx.llm.generate.await_count == 2
    saved = module.StateFile(plugin.store.path, module.initial_state()).data
    assert saved["digest_retries"]["group:qq:observed"]["attempts"] == 1
    assert not saved["items"][0].get("digested") and saved["items"][1]["digested"]
