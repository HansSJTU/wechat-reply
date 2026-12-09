"""高德地图 / Google 地图 as per-chat plugins (amap.py, google_maps.py): attached in a chat's 插件 page, they give
its reply model the map_search / map_route tools (wxbot/maps). Both attached: the model picks by whether the place
is in mainland China. Their key and global settings stay with the provider (`[amap]` / `[google_maps]`, 系统设定 →
提醒与插件 → 回复工具); a chat's 常用地点 is its `places`, edited on these plugins' pages."""
from ai import keys

from . import ProactivePlugin


class MapPlugin(ProactivePlugin):
    category = "回复工具"
    reply_tool = True

    def __init__(self, provider, description: str):
        self.provider = provider  # wxbot/maps/amap.py or google.py
        self.id = provider.ID
        self.name = {"amap": "高德地图"}.get(provider.ID, provider.LABEL)
        self.description = description
        self.settings_page = f"proactive|source:{provider.ID}"

    def secrets_ready(self) -> bool:
        return bool(keys.get(self.provider.KEY))
