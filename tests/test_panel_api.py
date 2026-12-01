from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_mai_insights.runtime import StateFile


@pytest.mark.asyncio
async def test_panel_snapshot_and_clear_cooldowns(plugin_class, tmp_path):
    plugin = plugin_class()
    plugin.set_plugin_config({"plugin": {"config_version": "0.1.0"}})
    plugin.store = StateFile(
        tmp_path / "insights.json",
        {
            "schema_version": 1,
            "items": [],
            "shared": {},
            "cooldowns": {"qq:group:1": "2026-11-27T10:00:00+08:00"},
            "outbox": {},
            "summaries": {},
        },
    )
    plugin.health = {"rss_demo": "ok", "rss_bad": "timeout"}

    snap = await plugin.api_panel_snapshot()
    assert snap["success"] is True
    data = snap["data"]
    assert data["ready"] is True
    assert data["cooldown_count"] == 1
    assert len(data["health"]) == 2

    cleared = await plugin.api_panel_action("clear_cooldowns", {})
    assert cleared["success"] is True
    assert plugin.store.data["cooldowns"] == {}

    bad = await plugin.api_panel_action("invalid", {})
    assert bad["success"] is False


@pytest.mark.asyncio
async def test_panel_runtime_feeds_and_group_roles(plugin_class, tmp_path):
    plugin = plugin_class()
    plugin.set_plugin_config(
        {
            "plugin": {"config_version": "0.2.0"},
            "feeds": [{"id": "cfg_feed", "url": "https://example.com/cfg.xml", "tags": ["tech"]}],
            "observe_groups": [{"group": "111222", "tags": ["gossip"]}],
            "scope": {"mode": "whitelist"},
        }
    )
    plugin.store = StateFile(
        tmp_path / "insights.json",
        {
            "schema_version": 1,
            "items": [],
            "shared": {},
            "cooldowns": {},
            "outbox": {},
            "summaries": {},
        },
    )
    plugin._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=AsyncMock(return_value=None)),
            frequency=SimpleNamespace(get_adjust=AsyncMock(return_value={"success": False})),
        )
    )

    added = await plugin.api_panel_action(
        "upsert_feed",
        {"id": "rt_feed", "url": "https://example.com/rt.xml", "tags": ["acg"], "enabled": True},
    )
    assert added["success"] is True
    assert len(plugin.effective_feeds()) == 2

    disabled_cfg = await plugin.api_panel_action("delete_feed", {"source_key": "cfg_feed"})
    assert disabled_cfg["success"] is True
    assert not [f for f in plugin.effective_feeds() if f.id == "cfg_feed" and f.enabled]

    role = await plugin.api_panel_action(
        "set_group_role",
        {
            "platform": "qq",
            "group_id": "999888",
            "observe": True,
            "share_target": False,
            "scope_rule": "include",
        },
    )
    assert role["success"] is True
    assert plugin.observation("qq", "999888") is True
    assert await plugin.target_in_scope("qq", group_id="999888") is True

    role_off = await plugin.api_panel_action(
        "set_group_role",
        {"platform": "qq", "group_id": "111222", "observe": False, "share_target": True},
    )
    assert role_off["success"] is True
    assert plugin.observation("qq", "111222") is False
    assert any(t.chat == "qq:group:111222" for t in plugin.effective_targets())

    snap = await plugin.api_panel_snapshot()
    assert snap["success"] is True
    assert len(snap["data"]["feeds"]) == 2
    assert snap["data"]["scope_overrides"]["qq:group:999888"] == "include"
