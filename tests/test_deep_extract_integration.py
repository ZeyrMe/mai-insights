from datetime import UTC, datetime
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
