"""Google 地图 for a chat's replies (see _maps.py)."""
from ..maps import google
from ._maps import MapPlugin

PLUGIN = MapPlugin(google, "回复时能查国外的地点、附近的店和路线（开车、公共交通、步行）")
