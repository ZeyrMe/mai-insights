from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import module


@pytest.fixture
def plugin(tmp_path):
    instance = module.Plugin()
    instance.set_plugin_config({"plugin": {"config_version": "0.1.0"}})
    instance.store = module.StateFile(tmp_path / "insights.json", module.initial_state())
    return instance


@pytest.mark.asyncio
async def test_group_share_keeps_attribution_but_redacts_cross_group_view(plugin):
    plugin.config.ingest_shared_links = True
    plugin.target_in_scope = AsyncMock(return_value=True)
    plugin.logical_now = lambda: datetime(2026, 11, 27, 8, 30, tzinfo=UTC)
    args = dict(
        origin_kind="group_shared_link",
        source_group="qq:group:123",
        shared_by={"user_id": "456", "nickname": "阿明"},
        origin_platform="GitHub",
        author="原作者",
        title="同名标题",
        summary="正文",
        url="https://github.com/a/b",
        shared_at=plugin.logical_now().isoformat(),
    )
    first = await plugin.ingest_shared_link(**args)
    assert first["success"]
    assert (await plugin.ingest_shared_link(**args))["data"] == first["data"]
    row = plugin.store.data["items"][0]
    assert row["shared_link"]["shared_by"]["nickname"] == "阿明"
    assert not plugin.permits(row, ("qq", "group", "123"))
    assert plugin.is_group_replay({"url": row["url"]}, "qq", "123")
    public = plugin.public_insights([row])[0]
    assert "阿明" not in str(public) and "456" not in str(public)
    assert public["author"] == "原作者"


async def test_preflight_and_ingest_recheck_scope_switches_and_bot_status(plugin):
    plugin.target_in_scope = AsyncMock(return_value=True)
    api = SimpleNamespace(
        get=AsyncMock(return_value=True), call=AsyncMock(return_value=module.result({"value": False}))
    )
    plugin._set_context(SimpleNamespace(api=api))
    sender = {"platform": "qq", "group_id": "123", "user_id": "456"}
    args = dict(
        origin_kind="group_shared_link",
        source_group="qq:group:123",
        shared_by={"user_id": "456"},
        origin_platform="github",
        author="原作者",
        title="项目动态",
        summary="介绍",
        url="https://news.example/release",
        shared_at=plugin.logical_now().isoformat(),
    )
    assert (await plugin.can_ingest_shared_link(**sender))["data"] == {"value": False}
    plugin.config.ingest_shared_links = True
    plugin.config.enabled = False
    assert not (await plugin.can_ingest_shared_link(**sender))["data"]["value"]
    plugin.config.enabled = True
    assert not (await plugin.can_ingest_shared_link("qq", "123", ""))["data"]["value"]
    api.get.assert_not_awaited()
    assert (await plugin.can_ingest_shared_link(**sender))["data"]["value"]
    assert not plugin.store.data["items"]
    plugin.target_in_scope.return_value = False
    assert not (await plugin.ingest_shared_link(**args))["success"]
    assert not (await plugin.can_ingest_shared_link(**sender))["data"]["value"]
    api.call.assert_awaited_once_with("zeyr.mai-circle.is_bot", version="1", platform="qq", user_id="456")
    plugin.target_in_scope.return_value = True
    api.call.return_value = module.result({"value": True})
    assert not (await plugin.can_ingest_shared_link(**sender))["data"]["value"]
    assert (await plugin.ingest_shared_link(**args))["data"] == {"skipped": "known_bot"}
    assert not plugin.store.data["items"]
    api.get.return_value = False
    assert (await plugin.can_ingest_shared_link(**sender))["data"]["value"]
    assert (await plugin.ingest_shared_link(**args))["success"]


async def test_resharing_after_freshness_window_preserves_history_and_new_attribution(plugin):
    plugin.config.ingest_shared_links = True
    plugin.target_in_scope = AsyncMock(return_value=True)
    now = datetime(2026, 11, 27, 8, 30, tzinfo=UTC)
    plugin.logical_now = lambda: now

    async def ingest(user, floor):
        response = await plugin.ingest_shared_link(
            origin_kind="group_shared_link",
            source_group="qq:group:123",
            shared_by={"user_id": user},
            origin_platform="forum",
            author="原作者",
            title="同一个话题",
            summary="介绍",
            url=f"https://news.example/topic#{floor}",
            shared_at=now.isoformat(),
        )
        return response["data"]["item_id"]

    first = await ingest("one", "floor1")
    plugin.store.data["items"][0].update(digested=True, prepared=True)
    now += timedelta(hours=25)
    second = await ingest("two", "floor1")
    assert first != second
    assert await ingest("two", "floor1") == second
    assert await ingest("two", "floor2") != second
    assert len(plugin.store.data["items"]) == 3
    assert len(plugin.today_items()) == 2
    fresh = plugin.today_items()[0]
    assert fresh["shared_link"]["shared_by"]["user_id"] == "two"
    assert not fresh.get("digested") and not fresh["prepared"]


@pytest.mark.parametrize("data", [None, False, [], {}, {"value": None}, {"value": 0}, {"value": "false"}])
async def test_installed_circle_must_return_boolean_before_preflight_and_collection(plugin, data):
    plugin.config.ingest_shared_links = True
    plugin.target_in_scope = AsyncMock(return_value=True)
    api = SimpleNamespace(
        get=AsyncMock(return_value=True),
        call=AsyncMock(return_value={"schema_version": 1, "success": True, "data": data}),
    )
    plugin._set_context(SimpleNamespace(api=api))
    assert (await plugin.can_ingest_shared_link("qq", "123", "456"))["data"] == {"value": False}
    with pytest.raises(RuntimeError):
        await plugin.ingest_shared_link(
            origin_kind="group_shared_link",
            source_group="qq:group:123",
            shared_by={"user_id": "456"},
            origin_platform="generic",
            author="作者",
            title="普通网页",
            summary="摘要",
            url="https://news.example/article",
            shared_at=plugin.logical_now().isoformat(),
        )
    assert not plugin.store.data["items"]


async def test_observed_group_webpage_is_never_fetched_again_during_enrichment(plugin):
    plugin.config.ingest_shared_links = True
    plugin.config.passive_observation_groups = ["qq:123"]
    plugin.config.enrich_with_search = plugin.config.enrich_with_deep_extract = True
    plugin.target_in_scope = AsyncMock(return_value=True)
    plugin.call_optional = AsyncMock(return_value=None)
    plugin.generate = AsyncMock(return_value='{"overview":"摘要","insights":[]}')
    await plugin.ingest_shared_link(
        origin_kind="group_shared_link",
        source_group="qq:group:123",
        shared_by={"user_id": "456"},
        origin_platform="generic",
        author="作者",
        title="普通网页",
        summary="只使用已获准的摘要",
        url="https://news.example/article",
        shared_at=plugin.logical_now().isoformat(),
    )
    await plugin.prepare()
    plugin.call_optional.assert_awaited_once_with("zeyr.mai-day.get_state")
    assert "只使用已获准的摘要" in plugin.generate.await_args.args[0]


async def test_blank_web_query_flags_remain_distinct_while_utm_variations_deduplicate(plugin):
    plugin.config.ingest_shared_links = True
    plugin.target_in_scope = AsyncMock(return_value=True)
    base = "https://news.example/article"

    async def ingest(query):
        response = await plugin.ingest_shared_link(
            origin_kind="group_shared_link",
            source_group="qq:group:123",
            shared_by={"user_id": "456"},
            origin_platform="generic",
            author="作者",
            title="同名文章",
            summary="摘要",
            url=base + query,
            shared_at=plugin.logical_now().isoformat(),
        )
        return response["data"]["item_id"]

    original = await ingest("")
    printable = await ingest("?print=")
    assert printable != original
    assert await ingest("?utm_source=feed&UTM_campaign=") == original
    assert await ingest("?UTM_source=share&print=&utm_campaign=test") == printable
    assert [row["url"] for row in plugin.today_items()] == [base, base + "?print="]
