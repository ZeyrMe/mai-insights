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
