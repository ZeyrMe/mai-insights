import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from conftest import module
from test_mai_insights.config_models import SummaryTarget, TargetRule
from test_mai_insights.delivery import MAX_DELIVERY_ATTEMPTS, MAX_SETTLEMENT_ATTEMPTS


@pytest.fixture
def plugin(tmp_path):
    instance = module.Plugin()
    instance.set_plugin_config({})
    instance.config.summary_hours = [18]
    instance.store = module.StateFile(tmp_path / "insights.json", module.initial_state())
    instance.now = datetime.fromisoformat("2026-11-27T18:05:00+08:00")
    instance.logical_now = lambda: instance.now
    instance._set_context(
        SimpleNamespace(
            logger=Mock(),
            api=SimpleNamespace(get=AsyncMock(return_value=False)),
            maisaka=SimpleNamespace(
                reply=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "text": "见闻"}))
            ),
            send=SimpleNamespace(text=AsyncMock(return_value=True)),
        )
    )
    instance.resolve_stream = AsyncMock(side_effect=lambda platform, group_id, user_id: group_id or user_id)
    instance.send_card_or_text = AsyncMock(return_value=True)
    instance.build_digest_sections = AsyncMock(return_value=("概览", [], "新闻"))
    instance.config.targets = [TargetRule(chat="first", mode="both", subscribe=["*"])]
    item = instance.add_item(
        title="新闻",
        summary="简介",
        url="https://news.example/article",
        published_at=instance.logical_now() - timedelta(minutes=10),
        source="feed",
    )
    item.update(prepared=True, insight="见闻")
    return instance


async def test_summary_isolates_failed_target_and_keeps_legacy_targets_running(plugin):
    plugin.config.targets.append(TargetRule(chat="second", mode="digest", subscribe=["*"]))
    plugin.config.summary_targets = [SummaryTarget(user_id="admin")]
    plugin.config.include_group_recap = True
    plugin.summary = AsyncMock(return_value="兼容总结")
    plugin.group_summary_structured = AsyncMock(return_value=([{"title": "群聊"}], "本群回顾"))

    async def build(rows, *, target_group_source):
        if target_group_source == "group:qq:first":
            raise ValueError("坏数据")
        return "概览", [], "新闻"

    plugin.build_digest_sections.side_effect = build
    await plugin.scheduled_summaries()
    await plugin.scheduled_summaries()
    assert {call.args[0] for call in plugin.send_card_or_text.await_args_list} == {"second", "admin"}
    assert plugin.build_digest_sections.await_count == 2
    assert len(plugin.store.data["summaries"]) == 2
    assert (await plugin.api_panel_snapshot())["data"]["counts"]["summary_failures"] == 1
    plugin.now += timedelta(minutes=1)
    plugin.build_digest_sections.side_effect = None
    await plugin.scheduled_summaries()
    assert plugin.send_card_or_text.await_args.args[0] == "first"
    assert plugin.send_card_or_text.await_count == 3
    assert plugin.store.data["summary_retries"] == {}


async def test_failed_send_reuses_draft_and_does_not_retry_successful_recap(plugin):
    plugin.config.include_group_recap = True
    plugin.group_summary_structured = AsyncMock(return_value=([{"title": "群聊"}], "本群回顾"))
    plugin.send_card_or_text.side_effect = [False, TimeoutError(), {"sent": True, "message_id": "receipt"}]
    await plugin.scheduled_summaries()
    for minutes in (1, 1, 1):
        plugin.now += timedelta(minutes=minutes)
        await plugin.scheduled_summaries()
    assert plugin.build_digest_sections.await_count == plugin.group_summary_structured.await_count == 1
    assert plugin.send_card_or_text.await_count == 3
    assert len(plugin.send_card_or_text.await_args.kwargs["sections"]) == 1
    assert not plugin.summary_drafts
    plugin.store = module.StateFile(plugin.store.path, module.initial_state())
    await plugin.scheduled_summaries()
    assert plugin.send_card_or_text.await_count == 3
    assert list(plugin.store.data["summaries"].values()) == ["receipt"]


async def test_summary_attempt_limit_and_deadline_prune_retries(plugin):
    plugin.send_card_or_text.return_value = False
    for _ in range(MAX_DELIVERY_ATTEMPTS + 2):
        await plugin.scheduled_summaries()
        plugin.now += timedelta(minutes=10)
    assert plugin.send_card_or_text.await_count == MAX_DELIVERY_ATTEMPTS
    assert not plugin.summary_drafts
    plugin.now = plugin.now.replace(hour=20, minute=0)
    await plugin.scheduled_summaries()
    assert not plugin.store.data["summary_retries"]
    assert plugin.send_card_or_text.await_count == MAX_DELIVERY_ATTEMPTS


async def test_late_summary_uses_original_slot_and_excludes_next_day_rows(plugin):
    plugin.config.summary_hours = [23]
    plugin.config.include_group_recap = True
    plugin.group_summary_structured = AsyncMock(return_value=([], ""))
    plugin.now = datetime.fromisoformat("2026-11-28T00:10:00+08:00")
    plugin.add_item(
        title="次日新闻",
        summary="次日简介",
        url="https://news.example/new",
        published_at=plugin.now,
        source="feed",
    )
    await plugin.scheduled_summaries()
    assert [row["title"] for row in plugin.build_digest_sections.await_args.args[0]] == ["新闻"]
    assert plugin.group_summary_structured.await_args.kwargs["as_of"].day == 27
    assert plugin.send_card_or_text.await_args.kwargs["date_label"] == "2026-11-27 23:00"
    assert list(plugin.store.data["summaries"]) == ["2026-11-27:23:target:first"]


async def test_reconfigured_summary_does_not_send_obsolete_drafts(plugin):
    async def reconfigure(*args, **kwargs):
        plugin.invalidate_delivery()
        return "概览", [], "过期内容"

    plugin.build_digest_sections.side_effect = reconfigure
    await plugin.scheduled_summaries()
    plugin.send_card_or_text.assert_not_awaited()
    assert not plugin.summary_drafts


async def test_summary_cancellation_propagates_without_charging_retries(plugin):
    plugin.build_digest_sections.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await plugin.scheduled_summaries()
    assert not plugin.store.data.get("summary_retries")
    assert not plugin.summary_lock.locked()


@pytest.mark.parametrize("kind", ["group", "private", "unknown"])
async def test_external_receipt_is_idempotent_and_enforces_target_budget(plugin, kind):
    if kind != "unknown":
        user = "sender" if kind == "group" else "target"
        group = "target" if kind == "group" else ""
        plugin.scope_gate.remember(module.ChatIdentity("qq", user, group, "stream"), 10)
    key = f"qq:{kind}:target" if kind != "unknown" else "stream:stream"
    target = key if kind != "unknown" else "qq:group:target"
    plugin.store.data["activity"] = {target: (plugin.now - timedelta(minutes=10)).isoformat()}
    item = plugin.today_items()[0]
    original = plugin.now
    for _ in range(2):
        assert (await plugin.api_mark_shared(item["id"], "stream", "receipt"))["success"]
        plugin.now += timedelta(minutes=5)
    assert plugin.store.data["share_counts"] == {f"2026-11-27:{key}": 1}
    assert plugin.store.data["cooldowns"][key] == original.isoformat()
    assert not plugin.local_share_allowed(target, stream="stream")
    plugin.config.max_shares_per_day = 1
    plugin.store.data["cooldowns"] = {}
    assert not plugin.local_share_allowed(target, stream="stream")


async def test_share_send_failure_backs_off_without_blocking_other_group(plugin):
    plugin.config.targets.append(TargetRule(chat="second", mode="insight", subscribe=["*"]))
    plugin.store.data["activity"] = {
        f"qq:group:{chat}": (plugin.now - timedelta(minutes=10)).isoformat() for chat in ("first", "second")
    }
    plugin.ctx.send.text.side_effect = [False, True, True]
    assert await plugin.share_one()
    assert plugin.ctx.maisaka.reply.generate.await_args.kwargs["timeout_ms"] == 45000
    assert not await plugin.share_one()
    assert plugin.ctx.send.text.await_count == 2
    assert (await plugin.api_panel_snapshot())["data"]["counts"]["share_failures"] == 1
    plugin.now += timedelta(minutes=1)
    assert await plugin.share_one()
    assert plugin.ctx.send.text.await_args.args[1] == "first"
    assert not plugin.store.data["share_retries"]


async def test_settlements_expire_and_recover_from_partial_failure(plugin):
    payload = {"receipt_id": "receipt", "text": "新闻"}
    outbox = plugin.store.data["outbox"]
    outbox.update(
        expired=dict(payload, expires_at=plugin.now.timestamp()),
        exhausted=dict(payload, attempts=MAX_SETTLEMENT_ATTEMPTS),
        legacy=dict(payload),
    )
    plugin.call = AsyncMock(side_effect=[{}, TimeoutError(), {}])
    await plugin.flush_outbox()
    assert list(outbox) == ["legacy"]
    assert outbox["legacy"]["settled"] and outbox["legacy"]["attempts"] == 1
    await plugin.flush_outbox()
    assert plugin.call.await_count == 2
    plugin.now += timedelta(minutes=1)
    await plugin.flush_outbox()
    assert plugin.call.await_args.args[0] == "zeyr.mai-day.append_dynamic_event"
    assert not outbox
    assert not module.StateFile(plugin.store.path, module.initial_state()).data["outbox"]


async def test_background_tick_does_not_duplicate_long_job(plugin):
    done = asyncio.Event()
    worker = AsyncMock(side_effect=done.wait)
    plugin.start_background("summaries", worker)
    plugin.start_background("summaries", worker)
    done.set()
    await plugin.jobs["summaries"]
    worker.assert_awaited_once()
    assert not plugin.jobs


async def test_observer_still_removes_reply_tool_when_frequency_times_out(plugin):
    plugin.config.passive_observation_groups = ["qq:observer"]
    plugin.observation_streams["stream"] = ("qq", "user", "observer")
    plugin.silence_observation = AsyncMock(side_effect=TimeoutError())
    decision = await plugin.planner(session_id="stream", tool_definitions=[{"function": {"name": "reply"}}])
    assert decision["modified_kwargs"]["tool_definitions"] == []


@pytest.mark.parametrize("format_name", ["host", "number", "iso"])
async def test_observation_uses_host_message_timestamp(plugin, format_name):
    plugin.config.passive_observation_groups = ["qq:observer"]
    plugin.silence_observation = AsyncMock()
    stamp = plugin.now - timedelta(minutes=4, microseconds=123456)
    wire_value = {"host": str(stamp.timestamp()), "number": stamp.timestamp(), "iso": stamp.isoformat()}
    message = {
        "platform": "qq",
        "session_id": "session",
        "timestamp": wire_value[format_name],
        "message_info": {"user_info": {"user_id": "author"}, "group_info": {"group_id": "observer"}},
        "processed_plain_text": "这条来自观察群的消息包含足够长的有意义的正文，可供本日整理。",
    }
    await plugin.observe_message(message)
    assert len(plugin.today_items()) == 2
    observed = plugin.today_items()[-1]
    assert observed["source"] == "group:qq:observer"
    assert datetime.fromisoformat(observed["published_at"]) == stamp
