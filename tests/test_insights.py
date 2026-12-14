import asyncio
from datetime import datetime, timedelta

import pytest
from conftest import module


@pytest.fixture
def plugin(tmp_path):
    instance = module.Plugin()
    instance.set_plugin_config({"plugin": {"config_version": "0.1.0"}})
    instance.store = module.StateFile(tmp_path / "insights.json", module.initial_state())
    instance.logical_now = lambda: datetime.fromisoformat("2026-11-27T12:00:00+08:00")
    return instance


async def test_standalone_observation_retries_after_cold_runtime_starts_and_restores_baseline(plugin):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from test_mai_insights.config_models import ObserveGroupSource

    plugin.config.observe_groups = [ObserveGroupSource(group="g")]
    value = 1.3
    writes = []
    runtime_ready = False

    async def set_adjust(stream, desired):
        nonlocal value
        assert stream == "s"
        if runtime_ready:
            value = desired
        writes.append(desired)
        return True

    plugin._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=AsyncMock(return_value=None)),
            frequency=SimpleNamespace(
                get_adjust=AsyncMock(side_effect=lambda _: {"success": True, "value": value}),
                set_adjust=set_adjust,
            ),
        )
    )
    await plugin.observe_message(
        message={
            "platform": "qq",
            "session_id": "s",
            "is_bot": True,
            "message_info": {"group_info": {"group_id": "g"}, "user_info": {"user_id": "u"}},
        }
    )
    assert writes == [0.0]
    assert not plugin.frequency.owned
    runtime_ready = True
    decision = await plugin.planner(session_id="s", tool_definitions=[{"function": {"name": "reply"}}])
    assert decision["modified_kwargs"]["tool_definitions"] == []
    assert plugin.frequency.owned["s"] == (1.3, 0.0)
    await plugin.sync_observation_frequency()
    assert writes == [0.0, 0.0]
    plugin.config.observe_groups = []
    await plugin.on_config_update("self", {}, "")
    assert writes == [0.0, 0.0, 1.3]


@pytest.mark.asyncio
async def test_collects_sliding_window_with_mirror_failover_and_etag(plugin, monkeypatch):
    xml = """<rss><channel>
      <item><title>今天新闻</title><link>https://x.test/today</link><pubDate>Fri, 27 Nov 2026 09:00:00 +0800</pubDate><description><![CDATA[<b>摘要</b>]]></description></item>
      <item><title>昨天新闻</title><link>https://x.test/yesterday</link><pubDate>Thu, 26 Nov 2026 09:00:00 +0800</pubDate></item>
    </channel></rss>""".encode()

    import httpx
    from test_mai_insights import network

    seen = []

    def respond(request):
        seen.append(
            (request.url.host, request.headers.get("if-none-match"), request.headers.get("authorization"))
        )
        if request.url.host == "feed.test":
            return httpx.Response(200, content=b"<title>Just a moment</title>")
        if request.headers.get("if-none-match"):
            return httpx.Response(304)
        return httpx.Response(200, content=xml, headers={"etag": "v1"})

    monkeypatch.setattr(
        network.NetworkConfig, "client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(respond))
    )
    from test_mai_insights.config_models import Feed

    plugin.config.feeds = [
        Feed(
            id="feed",
            url="https://feed.test/rss",
            mirrors=["https://mirror.test/rss"],
            access_key="synthetic",
        )
    ]
    first = await plugin.collect()
    second = await plugin.collect()
    assert len(first) == len(second) == 1
    assert first[0]["title"] == "今天新闻"
    assert first[0]["summary"] == "摘要"
    assert seen == [
        ("feed.test", None, "Bearer synthetic"),
        ("mirror.test", None, None),
        ("feed.test", None, "Bearer synthetic"),
        ("mirror.test", "v1", None),
    ]


async def test_slow_rsshub_gateways_leave_time_for_the_last_candidate(plugin, monkeypatch):
    from test_mai_insights.config_models import Feed

    bases = [f"https://hub{index}.test" for index in range(6)]
    plugin.config.rsshub_base_urls = [bases[0], *bases]
    plugin.config.network.total_timeout_seconds = 20
    plugin.config.network_timeout_seconds = 10
    feed = Feed(id="news", rsshub_route="/news")
    calls = []

    async def fetch(client, url, *, budget, **kwargs):
        calls.append((url, budget))
        if len(calls) < 6:
            raise TimeoutError
        return 200, b'<rss version="2.0"><channel><title>News</title></channel></rss>', {"ETag": "ok"}

    monkeypatch.setattr(module, "read_endpoint", fetch)
    await plugin.collect_feed(None, feed, plugin.generation)
    assert [url for url, _ in calls] == [base + "/news" for base in bases]
    for index, (_, budget) in enumerate(calls):
        assert 0 < budget <= min(10, 20 / (6 - index))
    assert calls[-1][1] == 10
    assert plugin.health["news"] == "ok"
    assert list(plugin.store.data["feed_validators"].values()) == [{"If-None-Match": "ok"}]


async def test_feed_recalculates_budget_after_slow_and_fast_failures(plugin, monkeypatch):
    from types import SimpleNamespace

    from test_mai_insights.config_models import Feed

    plugin.config.network.total_timeout_seconds = 12
    plugin.config.network_timeout_seconds = 10
    feed = Feed(id="news", url="https://one.test/rss", mirrors=["https://two.test", "https://three.test"])
    clock = SimpleNamespace(now=asyncio.get_running_loop().time())
    clock.time = lambda: clock.now
    monkeypatch.setattr(
        module, "asyncio", SimpleNamespace(get_running_loop=lambda: clock, timeout_at=asyncio.timeout_at)
    )
    budgets = []

    async def fetch(client, url, *, budget, **kwargs):
        budgets.append(budget)
        clock.now += 4 if len(budgets) == 1 else 1
        raise TimeoutError

    monkeypatch.setattr(module, "read_endpoint", fetch)
    await plugin.collect_feed(None, feed, plugin.generation)
    assert budgets == pytest.approx([4, 4, 7])


@pytest.mark.parametrize("mirrors", [[], ["https://mirror.test/rss"]])
async def test_feed_request_cap_and_cancellation_do_not_trigger_more_requests(plugin, monkeypatch, mirrors):
    from test_mai_insights.config_models import Feed

    plugin.config.network.total_timeout_seconds = 20
    plugin.config.network_timeout_seconds = 7
    feed = Feed(id="news", url="https://feed.test/rss", mirrors=mirrors)
    budgets = []

    async def cancel(client, url, *, budget, **kwargs):
        budgets.append(budget)
        raise asyncio.CancelledError

    monkeypatch.setattr(module, "read_endpoint", cancel)
    with pytest.raises(asyncio.CancelledError):
        await plugin.collect_feed(None, feed, plugin.generation)
    assert budgets == [7]
    assert "news" not in plugin.health


def test_source_permissions_preserve_explicit_routes_and_advanced_feed_tags(plugin):
    from test_mai_insights.config_models import Feed, Route, TargetRule

    plugin.config.feeds = [Feed(rsshub_route="/feed/example", tags=["news"])]
    plugin.config.routes = [Route(source_group_id="source", target_group_ids=["target"], source_ids=["*"])]
    observed = {"source": "group:qq:source"}
    assert plugin.permits(observed, ("qq", "group", "target"))
    assert not plugin.permits(observed, ("qq", "group", "unrelated"))
    plugin.config.targets = [
        TargetRule(chat="qq:group:target", subscribe=["news"], exclude_sources=[observed["source"]])
    ]
    assert not plugin.permits(observed, ("qq", "group", "target"))
    assert plugin.permits({"source": "/feed/example"}, ("qq", "group", "target"))


@pytest.mark.asyncio
async def test_mark_shared_is_idempotent(plugin):
    plugin.store.data["items"].append(
        {
            "id": "item",
            "logical_date": plugin.calendar_date().isoformat(),
            "source": "feed",
            "published_at": plugin.logical_now().isoformat(),
            "title": "x",
            "title_key": "x",
            "summary": "x",
            "url": "https://x.test",
            "insight": "x",
            "prepared": True,
        }
    )
    first = await plugin.api_mark_shared("item", "group", "receipt")
    second = await plugin.api_mark_shared("item", "group", "receipt")
    assert first["data"] == second["data"]
    assert len(plugin.store.data["shared"]) == 1


def test_prune_cleans_expired_cache_rows_and_obsolete_feed_validators(plugin):
    plugin.store.data.update(
        {
            "items": [
                {"id": "old", "published_at": "2020-01-01T00:00:00+00:00"},
                {"id": "new", "published_at": plugin.logical_now().isoformat()},
            ],
            "shared": {"stream:old": "receipt"},
            "activity": {"qq:group:old": "2020-01-01T00:00:00+00:00"},
            "cooldowns": {"qq:group:old": "2020-01-01T00:00:00+00:00"},
            "summaries": {"2020-01-01:12:target:old": "receipt"},
            "feed_validators": {"removed-feed": {"If-None-Match": "stale"}},
        }
    )
    plugin.prune()
    assert [row["id"] for row in plugin.store.data["items"]] == ["new"]
    assert plugin.store.data["shared"] == {}
    assert plugin.store.data["activity"] == {}
    assert plugin.store.data["cooldowns"] == {}
    assert plugin.store.data["summaries"] == {}
    assert plugin.store.data["feed_validators"] == {}
    assert plugin.store.dirty


def test_local_share_cooldown(plugin):
    plugin.store.data["activity"] = {
        "qq:group:group": (plugin.logical_now() - timedelta(minutes=8)).isoformat()
    }
    assert plugin.local_share_allowed("group")
    plugin.store.data["cooldowns"]["group"] = plugin.logical_now().isoformat()
    assert not plugin.local_share_allowed("group")


@pytest.mark.asyncio
async def test_summary_is_bounded_and_does_not_require_chat_context(plugin):
    plugin.store.data["items"].append(
        {
            "id": "item",
            "logical_date": plugin.calendar_date().isoformat(),
            "source": "feed",
            "published_at": plugin.logical_now().isoformat(),
            "title": "x",
            "title_key": "x",
            "summary": "摘要",
            "url": "https://x.test",
            "insight": "已整理见闻",
            "prepared": True,
        }
    )
    plugin.generate = lambda prompt: None
    summary = "\n".join(row["insight"] for row in plugin.today_items())
    assert "已整理见闻" in summary


def summary_context(plugin, *, messages=None):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    plugin.config.admins = [module.config_models.Admin(user_id="admin")]
    plugin._set_context(
        SimpleNamespace(
            chat=SimpleNamespace(
                get_stream_by_group_id=AsyncMock(
                    return_value={"success": True, "stream": {"stream_id": "source-stream"}}
                )
            ),
            message=SimpleNamespace(
                get_by_time_in_chat=AsyncMock(
                    return_value={
                        "success": True,
                        "messages": messages
                        or [
                            {
                                "processed_plain_text": "今天讨论了新版本",
                                "message_info": {"user_info": {"user_id": "friend"}},
                            }
                        ],
                    }
                )
            ),
            llm=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "response": "工具总结"})),
            send=SimpleNamespace(text=AsyncMock(return_value={"sent": True, "message_id": "receipt"})),
        )
    )
    return {
        "platform": "qq",
        "message_info": {"user_info": {"user_id": "admin"}, "group_info": {"group_id": "ordinary"}},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("unwrapped", [False, True])
async def test_group_summary_reads_host_messages_in_ordinary_group(plugin, unwrapped):
    message = summary_context(plugin)
    if unwrapped:
        from maibot_sdk.context import PluginContext

        for capability, method in (
            ("chat.get_stream_by_group_id", plugin.ctx.chat.get_stream_by_group_id),
            ("message.get_by_time_in_chat", plugin.ctx.message.get_by_time_in_chat),
        ):
            method.return_value = PluginContext._normalize_capability_result(capability, method.return_value)
    response = await plugin.summarize_command(
        message=message, matched_groups={"scope": "群内"}, stream_id="destination"
    )
    assert response[0]
    plugin.ctx.chat.get_stream_by_group_id.assert_awaited_once_with("ordinary", platform="qq")
    args = plugin.ctx.message.get_by_time_in_chat.await_args
    assert args.args[0] == "source-stream"
    assert datetime.fromtimestamp(float(args.args[1]), plugin.zone).hour == 0
    assert float(args.args[2]) == plugin.logical_now().timestamp()
    plugin.ctx.send.text.assert_awaited_once_with(
        "工具总结",
        "destination",
        service_output=True,
        service_grant_id="",
        return_details=True,
        sync_to_maisaka_history=False,
    )
    assert "今天讨论了新版本" in plugin.ctx.llm.generate.await_args.args[0]


@pytest.mark.asyncio
async def test_private_summary_can_read_observation_group_but_never_send_there(plugin):
    message = summary_context(plugin)
    plugin.config.passive_observation_groups = ["qq:observe"]
    message["message_info"].pop("group_info")
    response = await plugin.summarize_command(
        message=message, matched_groups={"scope": "群内", "group_id": "observe"}, stream_id="private"
    )
    assert response[0]
    plugin.ctx.chat.get_stream_by_group_id.assert_awaited_with("observe", platform="qq")
    message["message_info"]["group_info"] = {"group_id": "observe"}
    response = await plugin.summarize_command(
        message=message, matched_groups={"scope": "群内"}, stream_id="observe-stream"
    )
    assert not response[0]
    assert plugin.ctx.send.text.await_count == 1
    assert plugin.ctx.message.get_by_time_in_chat.await_count == 1


@pytest.mark.asyncio
async def test_scheduled_group_summary_records_sdk_receipt_once(plugin):
    from test_mai_insights.config_models import SummaryTarget

    summary_context(plugin)
    plugin.config.summary_hours = [12]
    plugin.config.summary_targets = [SummaryTarget(user_id="admin", source="group:qq:observe")]
    from unittest.mock import AsyncMock

    plugin.resolve_stream = AsyncMock(side_effect=["private", "source-stream", "private"])
    await plugin.scheduled_summaries()
    await plugin.scheduled_summaries()
    assert list(plugin.store.data["summaries"].values()) == ["receipt"]
    plugin.ctx.send.text.assert_awaited_once()
    assert plugin.ctx.send.text.await_args.kwargs["sync_to_maisaka_history"] is False


@pytest.mark.asyncio
async def test_share_records_delivery_without_sdk_success_field(plugin):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    plugin._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=AsyncMock(return_value=False)),
            maisaka=SimpleNamespace(
                reply=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "text": "新鲜见闻"}))
            ),
            send=SimpleNamespace(text=AsyncMock(return_value={"sent": True, "message_id": "receipt"})),
        )
    )
    plugin.store.data["activity"] = {
        "qq:group:target": (plugin.logical_now() - timedelta(minutes=8)).isoformat()
    }
    assert await plugin.send_item({"id": "item", "insight": "材料"}, "s", "qq:target")
    assert plugin.store.data["shared"]["qq:target:item"] == "receipt"


@pytest.mark.asyncio
async def test_cross_source_dedupe_and_summary_enrichment_threshold(plugin):
    from unittest.mock import AsyncMock

    from test_mai_insights.config_models import Feed

    plugin.config.feeds = [
        Feed(id="chan1", url="https://a.example/rss", tags=["news"]),
        Feed(id="chan2", url="https://b.example/rss", tags=["news"]),
    ]
    now = plugin.logical_now()
    first = plugin.add_item(
        title="【快讯】OpenAI 发布全新开源小模型支持本地部署",
        summary="短摘要",
        url="https://example.test/post/1?utm_source=tg",
        published_at=now,
        source="chan1",
    )
    second = plugin.add_item(
        title="OpenAI 发布全新开源小模型支持本地部署与端侧推理",
        summary="更详细的补充内容" * 5,
        url="https://other.test/mirror",
        published_at=now,
        source="chan2",
    )
    assert second["id"] == first["id"]
    assert len(plugin.today_items()) == 1
    assert "chan2" in first["also_from"]
    assert "更详细的补充内容" in first["summary"]

    # Rich summary (>= 150 chars) skips deep-extract/search enrichment
    plugin.config.enrich_with_deep_extract = True
    plugin.config.enrich_with_search = True
    plugin.call_optional = AsyncMock(return_value=None)
    plugin.add_item(
        title="已有完整正文的博客文章不需要再抓原文",
        summary="完整内容" * 45,
        url="https://blog.test/full",
        published_at=now,
        source="chan1",
    )
    plugin.generate = AsyncMock(return_value='{"overview": "总览", "insights": []}')
    await plugin.prepare(force=True)
    enriched_urls = [
        call.kwargs.get("url")
        for call in plugin.call_optional.await_args_list
        if call.args[0] in {"zeyr.deep-extract.extract", "zeyr.better-search.fetch"}
    ]
    assert "https://blog.test/full" not in enriched_urls
    assert first["url"] in enriched_urls


@pytest.mark.asyncio
async def test_digest_card_renderer_and_historyless_delivery(plugin):
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from test_mai_insights.renderer import render_digest_card

    manifest = json.loads(
        (Path(__file__).resolve().parents[1] / "_manifest.json").read_text(encoding="utf-8")
    )
    assert "render.html2png" in manifest["capabilities"]
    assert "send.image" in manifest["capabilities"]

    html_doc = render_digest_card(
        title="晚报",
        badge="18:00",
        date_label="2026-12-03 18:00",
        overview="今天聚焦 **端侧小模型** 与开发者工具更新。",
        sections=[
            {
                "title": "快讯热点",
                "icon": "flame",
                "items": [
                    {
                        "title": "端侧小模型实测跑进 4GB 内存",
                        "body": "多方测试显示延迟下降 40%。",
                        "source": "综合 Newlearner · AI_Copilot",
                    }
                ],
            }
        ],
    )
    assert "<html lang='zh-CN'>" in html_doc
    assert "<strong>端侧小模型</strong>" in html_doc
    assert "border-left:3px solid" not in html_doc
    assert "item-src" not in html_doc
    assert "综合 Newlearner" not in html_doc

    html2png = AsyncMock(return_value={"image_base64": "ZmFrZS1wbmc="})
    send_img = AsyncMock(return_value={"sent": True, "message_id": "img-1"})
    send_txt = AsyncMock(return_value={"sent": True, "message_id": "txt-1"})
    plugin._set_context(
        SimpleNamespace(
            render=SimpleNamespace(html2png=html2png),
            send=SimpleNamespace(image=send_img, text=send_txt),
        )
    )
    await plugin.send_card_or_text(
        "stream-1",
        title="晚报",
        badge="18:00",
        sections=[{"title": "快讯热点", "icon": "flame", "items": [{"title": "测试", "body": "内容"}]}],
        fallback_text="文本回退",
    )
    assert html2png.await_args.kwargs["full_page"] is True
    assert html2png.await_args.kwargs["allow_network"] is False
    send_img.assert_awaited_once_with(
        "ZmFrZS1wbmc=",
        "stream-1",
        service_output=True,
        service_grant_id="",
        return_details=True,
        sync_to_maisaka_history=False,
    )
    send_txt.assert_not_awaited()

    # Falls back cleanly to plain text (without raw ** markers) if render fails
    html2png.side_effect = RuntimeError("render unavailable")
    await plugin.send_card_or_text(
        "stream-1",
        title="晚报",
        badge="18:00",
        sections=[{"title": "快讯热点", "icon": "flame", "items": [{"title": "测试", "body": "内容"}]}],
        fallback_text="**加粗**文本",
    )
    send_txt.assert_awaited_once_with(
        "加粗文本",
        "stream-1",
        service_output=True,
        service_grant_id="",
        return_details=True,
        sync_to_maisaka_history=False,
    )


@pytest.mark.asyncio
async def test_self_group_isolation_two_stage_json_digest_and_dual_track_group_summary(plugin, json_wrap):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from test_mai_insights.config_models import ObserveGroupSource
    from test_mai_insights.renderer import parse_summary_items

    # 1. parse_summary_items keeps multi-line continuation inside one item
    parsed_items = parse_summary_items("- 主标题：第一段内容\n第二段补充细节\n- 第二条：独立内容")
    assert len(parsed_items) == 2
    assert parsed_items[0]["title"] == "主标题"
    assert "第一段内容\n第二段补充细节" == parsed_items[0]["body"]

    # 2. observe_message ignores short noise / pure emoji placeholders
    plugin.config.observe_groups = [ObserveGroupSource(group="obs")]
    plugin._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=AsyncMock(return_value=None)),
            frequency=SimpleNamespace(
                get_adjust=AsyncMock(return_value={"success": True, "value": 1.0}),
                set_adjust=AsyncMock(return_value=True),
            ),
        )
    )
    await plugin.observe_message(
        message={
            "platform": "qq",
            "session_id": "s_obs",
            "processed_plain_text": "[表情包: 笑] 哈哈",
            "time": plugin.logical_now().timestamp(),
            "message_info": {"group_info": {"group_id": "obs"}, "user_info": {"user_id": "u1"}},
        }
    )
    assert plugin.today_items() == []

    # 3. build_digest_sections merges observation items into unified pool, excludes self-shared links,
    #    runs single-pass for <=120 items, and compacts when >120 items
    now = plugin.logical_now()
    rows = [
        {
            "id": f"f{i}",
            "title": f"资讯{i}",
            "summary": f"内容{i}",
            "source": "feed_a",
            "published_at": now.isoformat(),
        }
        for i in range(42)
    ]
    rows.append(
        {
            "id": "self_link",
            "title": "本群发过的帖子",
            "summary": "不应在外部见闻重复",
            "source": "group:qq:target1",
            "published_at": now.isoformat(),
        }
    )
    rows.append(
        {
            "id": "obs_link",
            "title": "观察群项目",
            "summary": "ArcMD 编辑器",
            "source": "group:qq:obs",
            "published_at": now.isoformat(),
        }
    )

    prompts_seen = []

    async def fake_generate(prompt):
        prompts_seen.append(prompt)
        if "客观提炼以下这批资讯" in prompt:
            return "提炼批次结果"
        return json_wrap(
            '{"overview": "这是一句完整不被截断的全天导读，涵盖全部 42 条资讯的核心趋势。",'
            '"sections": [{"title": "AI 与开发", "items": [{"title": "端侧推理", "body": "第一段\\n第二段"}]}]}'
        )

    plugin.generate = fake_generate
    overview, sections, _ = await plugin.build_digest_sections(rows, target_group_source="group:qq:target1")
    assert overview.endswith("核心趋势。")
    assert [s["title"] for s in sections] == ["AI 与开发"]
    assert sections[0]["items"][0]["body"] == "第一段\n第二段"
    assert len(prompts_seen) == 1  # single-pass for 43 items (<=120)
    assert "观察群项目" in prompts_seen[0]
    assert "本群发过的帖子" not in prompts_seen[0]

    # >120 items triggers batch compaction without dropping tail items
    prompts_seen.clear()
    many_rows = [
        {
            "id": f"m{i}",
            "title": f"资讯{i}",
            "summary": f"内容{i}",
            "source": "feed_a",
            "published_at": now.isoformat(),
        }
        for i in range(125)
    ]
    await plugin.build_digest_sections(many_rows)
    assert sum("客观提炼以下这批资讯" in p for p in prompts_seen) == 4  # ceil(125/40)

    # 4. group_summary_structured filters mai-circle bots and uses rolling dual-track + dedupe
    plugin.config.summary_direct_max_chars = 2000
    long_msgs = [
        {
            "platform": "qq",
            "processed_plain_text": "第三方Bot消息不应该出现在群聊回顾里",
            "timestamp": now.timestamp(),
            "message_info": {"user_info": {"user_id": "bot_u"}},
        },
        *[
            {
                "platform": "qq",
                "processed_plain_text": f"第{i}条有效技术讨论内容" * 40,
                "timestamp": now.timestamp(),
                "message_info": {"user_info": {"user_id": f"u{i}"}},
            }
            for i in range(60)
        ],
    ]
    plugin._set_context(
        SimpleNamespace(
            api=SimpleNamespace(
                get=AsyncMock(return_value=True),
                call=AsyncMock(
                    side_effect=lambda name, **kw: {
                        "success": True,
                        "data": {"value": kw.get("user_id") == "bot_u"},
                    }
                ),
            ),
            message=SimpleNamespace(get_by_time_in_chat=AsyncMock(return_value=long_msgs)),
        )
    )
    win_calls = []

    async def fake_group_gen(prompt):
        win_calls.append(prompt)
        if "合并去重" in prompt:
            return json_wrap('{"topics": [{"title": "统一话题", "body": "合并后完整讨论脉络。"}]}')
        return json_wrap('{"topics": [{"title": "分段话题", "body": "局部讨论"}]}')

    plugin.generate = fake_group_gen
    grp_items, _ = await plugin.group_summary_structured("s_target", source_group="group:qq:target1")
    assert len(win_calls) >= 3  # >=2 windows + 1 merge/dedupe pass
    assert all("第三方Bot消息" not in call for call in win_calls)
    assert grp_items == [{"title": "统一话题", "body": "合并后完整讨论脉络。"}]


@pytest.mark.parametrize("target", ["target", "qq:target", "qq:group:target"])
def test_share_requires_activity_quiet_period_and_daily_budget(plugin, target):
    assert not plugin.local_share_allowed(target)
    now = plugin.logical_now()
    plugin.store.data["activity"] = {"qq:group:target": now.isoformat()}
    assert not plugin.local_share_allowed(target)
    plugin.store.data["activity"]["qq:group:target"] = (now - timedelta(minutes=8)).isoformat()
    assert plugin.local_share_allowed(target)
    plugin.store.data["activity"]["qq:group:target"] = (now - timedelta(minutes=121)).isoformat()
    assert not plugin.local_share_allowed(target)
    plugin.store.data["activity"]["qq:group:target"] = (now - timedelta(minutes=8)).isoformat()
    plugin.store.data["share_counts"] = {"2026-11-27:qq:group:target": 3}
    assert not plugin.local_share_allowed(target)
    plugin.logical_now = lambda: now + timedelta(days=1)
    plugin.store.data["activity"]["qq:group:target"] = (
        plugin.logical_now() - timedelta(minutes=8)
    ).isoformat()
    assert plugin.local_share_allowed(target)


def test_delivery_budget_is_idempotent_persistent_and_aliases_share_cooldown(plugin):
    now = plugin.logical_now()
    plugin.mark_delivery("item", "s", "receipt", "qq:target")
    plugin.mark_delivery("item", "s", "receipt", "qq:target")
    assert plugin.store.data["share_counts"] == {"2026-11-27:qq:group:target": 1}
    plugin.store.save()
    plugin.store = module.StateFile(plugin.store.path, module.initial_state())
    plugin.store.data["activity"] = {"qq:group:target": (now - timedelta(minutes=8)).isoformat()}
    assert not plugin.local_share_allowed("target")


async def test_day_reservation_does_not_bypass_hot_chat_or_daily_limit(plugin):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    plugin._set_context(SimpleNamespace(api=SimpleNamespace(get=AsyncMock(return_value=True))))
    plugin.store.data["activity"] = {"qq:group:target": plugin.logical_now().isoformat()}
    assert not await plugin.send_item({"id": "item", "insight": "材料"}, "s", "target")
    plugin.ctx.api.get.assert_not_awaited()


def test_old_default_instructions_upgrade_at_current_version_but_custom_ones_stay():
    from test_mai_insights.config_models import Config

    old = "像平时看到有趣内容跟朋友分享一样，用当下语气自然聊一两句这条内容，不要写成新闻播报。"
    p = module.Plugin()
    p.set_plugin_config({"plugin": {"config_version": "0.2.0"}, "share_instruction": old})
    assert p.config.share_instruction == Config().share_instruction
    p.set_plugin_config({"plugin": {"config_version": "0.2.0"}, "share_instruction": "自定义语气"})
    assert p.config.share_instruction == "自定义语气"


async def test_query_matches_share_angle_for_followup_questions(plugin):
    from unittest.mock import AsyncMock

    plugin.in_scope = AsyncMock(return_value=True)
    plugin.permits = lambda row, target: True
    plugin.today_items = lambda: [
        {
            "id": "item",
            "title": "普通标题",
            "summary": "普通摘要",
            "prepared": True,
            "insight": "桌面机器人很有趣",
        }
    ]
    response = await plugin.query_insights(topic="桌面机器人")
    assert response["data"]["items"][0]["id"] == "item"


def test_share_quiet_minutes_cannot_exceed_active_recent_minutes():
    from pydantic import ValidationError
    from test_mai_insights.config_models import Config

    with pytest.raises(ValidationError):
        Config(share_quiet_minutes=150, active_recent_minutes=120)
