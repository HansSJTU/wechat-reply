"""高德地图 for a chat's replies (see _maps.py)."""
from ..maps import amap
from ._maps import MapPlugin

PLUGIN = MapPlugin(amap, "回复时能查国内的地点、附近的店和路线（开车、公交地铁、步行）")
