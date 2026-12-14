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
    instance.resolve_stream = AsyncMock(
        side_effect=lambda platform, group_id="", user_id="": group_id or user_id
    )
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

    async def build(rows, *, target_group_source, stages):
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


@pytest.mark.parametrize("response", ["", '{"overview":"空","sections":[]}', '{"sections":[{"items":[]}]}'])
async def test_empty_model_summary_is_a_bounded_failure_but_no_material_is_not(plugin, response):
    del plugin.build_digest_sections
    plugin.ctx.llm = SimpleNamespace(generate=AsyncMock(return_value={"success": True, "response": response}))
    item = plugin.store.data["items"].pop()
    await plugin.scheduled_summaries()
    plugin.ctx.llm.generate.assert_not_awaited()
    assert not plugin.store.data.get("summary_failures")
    plugin.store.data["items"].append(item)
    for _ in range(MAX_DELIVERY_ATTEMPTS + 1):
        await plugin.scheduled_summaries()
        await plugin.scheduled_summaries()
        plugin.now += timedelta(minutes=10)
    assert plugin.ctx.llm.generate.await_count == MAX_DELIVERY_ATTEMPTS
    assert plugin.store.data["summary_failures"] == MAX_DELIVERY_ATTEMPTS
    assert not plugin.summary_drafts
    plugin.send_card_or_text.assert_not_awaited()


async def test_failed_final_synthesis_reuses_all_feed_batches(plugin):
    del plugin.build_digest_sections
    original = plugin.store.data["items"][0]
    plugin.store.data["items"] = [dict(original, id=str(index), title=f"材料{index}") for index in range(121)]
    final = '{"sections":[{"title":"快讯","items":[{"body":"新消息"}]}]}'
    plugin.generate = AsyncMock(side_effect=["首批提炼稿", "二", "三", "四", TimeoutError(), final])
    await plugin.scheduled_summaries()
    assert plugin.generate.await_count == 5
    assert plugin.store.data["summary_failures"] == 1
    assert "首批提炼稿" not in plugin.store.path.read_text()
    plugin.now += timedelta(minutes=1)
    await plugin.scheduled_summaries()
    assert plugin.generate.await_count == 6
    assert plugin.generate.await_args_list[-1] == plugin.generate.await_args_list[-2]
    plugin.send_card_or_text.assert_awaited_once()
    assert not plugin.summary_drafts


async def test_failed_group_merge_reuses_completed_windows(plugin):
    plugin.store.data["items"] = []
    plugin.config.include_group_recap = True
    plugin.config.summary_direct_max_chars = 2000
    messages = [
        {"processed_plain_text": "讨论" * 800, "message_info": {"user_info": {"user_id": str(index)}}}
        for index in range(14)
    ]
    plugin.ctx.message = SimpleNamespace(get_by_time_in_chat=AsyncMock(return_value=messages))
    topics = '{"topics":[{"title":"群内话题","body":"讨论结果"}]}'
    plugin.generate = AsyncMock(side_effect=[topics, topics, TimeoutError(), topics])
    await plugin.scheduled_summaries()
    assert plugin.generate.await_count == 3
    plugin.now += timedelta(minutes=1)
    await plugin.scheduled_summaries()
    assert plugin.generate.await_count == 4
    assert "合并去重" in plugin.generate.await_args.args[0]
    plugin.send_card_or_text.assert_awaited_once()


async def test_equivalent_destinations_and_overlapping_legacy_targets_send_only_once(plugin):
    plugin.config.summary_targets = [
        SummaryTarget(group_id="first"),
        SummaryTarget(group_id="first", source="feeds"),
    ]
    plugin.summary = AsyncMock(return_value="兼容目标")
    await plugin.scheduled_summaries()
    plugin.config.targets[0].chat = "qq:group:first"
    plugin.invalidate_delivery()
    await plugin.scheduled_summaries()
    plugin.summary.assert_not_awaited()
    plugin.send_card_or_text.assert_awaited_once()
    assert list(plugin.store.data["summaries"]) == ["2026-11-27:18:target:qq:group:first"]


@pytest.mark.parametrize("source", ["feeds", "group:qq:observe"])
async def test_empty_legacy_summary_waits_for_material_and_preserves_manual_message(plugin, source):
    plugin.config.targets = []
    plugin.config.summary_targets = [SummaryTarget(user_id="admin", source=source)]
    plugin.store.data["items"] = []
    plugin.store.data["summary_retries"] = {"old": {"attempts": "unknown"}}
    plugin.ctx.message = SimpleNamespace(get_by_time_in_chat=AsyncMock(return_value=[]))
    await plugin.scheduled_summaries()
    plugin.send_card_or_text.assert_not_awaited()
    assert not plugin.store.data.get("summary_failures")
    assert not plugin.store.data["summary_retries"]
    assert not plugin.summary_drafts
    assert "没有符合条件" in await plugin.summary(source)


@pytest.mark.parametrize(
    "previous", ["target:first", "target:group:first", SummaryTarget(group_id="first").model_dump_json()]
)
async def test_normalized_target_honors_old_receipts_and_attempt_limits(plugin, previous):
    old = f"2026-11-27:18:{previous}"
    canonical = "2026-11-27:18:target:qq:group:first"
    plugin.config.targets[0].chat = "qq:group:first"
    plugin.store.data["summary_retries"] = {
        old: {"attempts": 5, "retry_at": 0, "expires_at": plugin.now.timestamp() + 60}
    }
    await plugin.scheduled_summaries()
    assert plugin.store.data["summary_retries"][canonical]["attempts"] == 5
    plugin.store.data["summaries"][old] = "old-receipt"
    await plugin.scheduled_summaries()
    assert not plugin.store.data["summary_retries"]
    assert module.StateFile(plugin.store.path, module.initial_state()).data["summaries"] == {
        canonical: "old-receipt"
    }
    plugin.resolve_stream.assert_not_awaited()


@pytest.mark.parametrize("stage", ["render", "render_error", "grant", "deadline"])
async def test_summary_does_not_send_stale_images_or_fallback_text(plugin, stage):
    del plugin.send_card_or_text
    plugin.build_digest_sections.return_value = (
        "概览",
        [{"items": [{"title": "标题", "body": "正文"}]}],
        "新闻",
    )
    plugin.ctx.send.image = AsyncMock(return_value=True)

    async def render(*args, **kwargs):
        if stage == "deadline":
            plugin.now += timedelta(hours=2)
        elif stage != "grant":
            plugin.config.enabled = False
            plugin.invalidate_delivery()
            if stage == "render_error":
                raise RuntimeError("渲染失败")
        return {"image_base64": "aW1hZ2U="}

    async def authorize(name, **kwargs):
        if name.endswith(".authorize_service_send"):
            plugin.invalidate_delivery()
        return module.result({"grant_id": "temporary"})

    plugin.ctx.render = SimpleNamespace(html2png=AsyncMock(side_effect=render))
    plugin.ctx.api.get.return_value = stage == "grant"
    plugin.ctx.api.call = AsyncMock(side_effect=authorize)
    await plugin.scheduled_summaries()
    plugin.ctx.render.html2png.assert_awaited_once()
    plugin.ctx.send.image.assert_not_awaited()
    plugin.ctx.send.text.assert_not_awaited()
    assert not plugin.store.data["summaries"]
    if stage == "grant":
        assert plugin.ctx.api.call.await_args.args[0].endswith(".revoke_service_send")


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
    assert list(plugin.store.data["summaries"]) == ["2026-11-27:23:target:qq:group:first"]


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


async def test_bad_outbox_rows_and_permanent_refusals_do_not_delay_valid_settlements(plugin):
    payload = {"receipt_id": "receipt", "text": "内容"}
    plugin.store.data["outbox"].update(
        bad_deadline=dict(payload, expires_at="2026-11-27"),
        bad_attempts=dict(payload, attempts="2"),
        bad_retry=dict(payload, retry_at=float("nan")),
        bad_text=dict(payload, text=["列表"]),
        refused=dict(payload),
        long=dict(payload, text="长" * 4001),
        refused_event=dict(payload, settled=True),
        transient=dict(payload),
    )
    plugin.ctx.api.call = AsyncMock(
        side_effect=[
            {"success": True, "result": module.result(error="租约不存在")},
            module.result({}),
            module.result({}),
            module.result(error="无效事件"),
            {"success": False, "result": None},
        ]
    )
    await plugin.flush_outbox()
    await plugin.flush_outbox()
    calls = plugin.ctx.api.call.await_args_list
    assert len(calls) == 5
    assert calls[2].args[0] == "zeyr.mai-day.append_dynamic_event"
    assert calls[2].kwargs["text"] == "长" * 4000
    saved = module.StateFile(plugin.store.path, module.initial_state()).data["outbox"]
    assert list(saved) == ["transient"]
    assert saved["transient"]["attempts"] == 1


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
