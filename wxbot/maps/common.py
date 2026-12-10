"""What the map providers (amap.py: 高德, google.py: Google 地图) share: the error the model sees, coordinates,
units. A provider module has ID (its system plugin in wxbot/sources.py), LABEL, KEY (secrets/keys.toml), SECTION
(its config table), available(cfg), search(), route() and check()."""
import math
import re

MODES = ("driving", "transit", "walking")
# "经度,纬度" (lng first, as 高德 writes it); both providers read a place given this way as coordinates
COORD_RE = re.compile(r"^\s*(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,2}(?:\.\d+)?)\s*$")


class MapError(Exception):
    """A failed map call, worded for the model (and the panel); never carries the key."""


def settings(cfg, section: str, defaults: dict) -> dict:
    return {**defaults, **((cfg or {}).get(section) or {})}


def scrub(text: str, key: str) -> str:
    return text.replace(key, "***") if key else text


def num(v) -> float | None:
    try:
        return float(v.strip() if isinstance(v, str) else v)
    except (TypeError, ValueError):
        return None


def minutes(sec) -> int | None:
    v = num(sec)
    return None if v is None else max(1, round(v / 60))


def km(m) -> float | None:
    v = num(m)
    return None if v is None else round(v / 1000, 1)


def meters_between(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    """Great-circle distance, for a provider that doesn't say how far a place is."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2)
    return int(2 * 6371000 * math.asin(math.sqrt(a)))


# the providers' settings as the 系统设定 page shows them
MAP_LABELS = {"max_results": {"label": "结果条数", "unit": "条", "help": "每次搜索交给模型的地点数量（1～20）"},
               "radius_meters": {"label": "周边搜索半径", "unit": "米", "help": "找某个地点附近的东西时搜多远（最大 50000）"},
               "timeout_seconds": {"label": "请求超时", "unit": "秒", "advanced": True}}
