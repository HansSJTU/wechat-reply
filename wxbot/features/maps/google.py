"""Google 地图: places (Places API (New) Text Search) and routes (Routes API computeRoutes: driving, public
transit, walking), for places outside mainland China. Two fixed hosts (places.googleapis.com, routes.googleapis.com);
the key `google_maps_key` in secrets/keys.toml goes in a header, never in a URL. wxbot/features/maps/__init__.py makes the tools.

Cost: Google bills each request at the dearest field it asks for. Searches ask only Text Search Pro fields (5,000
free a month) unless [google_maps] details is on (rating, phone, opening: Enterprise, 1,000 free); routes ask no
traffic or tolls (Compute Routes Essentials, 10,000 free). The panel's check asks IDs only (free) and one route.
Mainland China networks can't reach Google: the bot's machine needs a proxy (HTTPS_PROXY or the system proxy).
"""
import math

import httpx

from ai import keys

from ...core import schema
from ...infra import runtime
from .common import COORD_RE, MAP_LABELS, MODES, MapError, km, meters_between, minutes, num, scrub
from .common import settings as _settings

ID = "google_maps"
LABEL = "Google 地图"
SECTION = "google_maps"
PLACES = "https://places.googleapis.com/v1/places:searchText"
ROUTES = "https://routes.googleapis.com/directions/v2:computeRoutes"
KEY = "google_maps_key"
DEFAULTS = {"enabled": False, "max_results": 5, "radius_meters": 3000, "timeout_seconds": 10,
            "language": "zh-CN", "details": False}
_PRO = ("places.displayName", "places.formattedAddress", "places.location", "places.primaryTypeDisplayName",
        "places.businessStatus")
_DETAILS = ("places.rating", "places.userRatingCount", "places.priceLevel", "places.nationalPhoneNumber",
            "places.currentOpeningHours.openNow")
_TRAVEL = {"driving": "DRIVE", "transit": "TRANSIT", "walking": "WALK"}
_ROUTE_FIELDS = "routes.distanceMeters,routes.duration,routes.description,routes.warnings"
_TRANSIT_FIELDS = ("routes.distanceMeters,routes.duration,routes.localizedValues.transitFare,"
                   "routes.legs.steps.travelMode,routes.legs.steps.distanceMeters,routes.legs.steps.transitDetails")
# google.rpc.ErrorInfo reasons that a person fixes in Google Cloud (the key, the project), not a retry
_KEY_ERRORS = {"API_KEY_INVALID": "Key 不正确或已删除",
               "SERVICE_DISABLED": "项目里没启用这项 API（要启用 Places API (New) 和 Routes API）",
               "BILLING_DISABLED": "项目没绑结算账号（Google 要求绑卡，免费额度内不扣钱）",
               "API_KEY_SERVICE_BLOCKED": "Key 的「API 限制」里没勾这项服务",
               "API_KEY_IP_ADDRESS_BLOCKED": "Key 设了 IP 限制，本机不在里面",
               "API_KEY_HTTP_REFERRER_BLOCKED": "Key 限制成了网站用，「应用限制」要选「无」或「IP 地址」",
               "API_KEY_ANDROID_APP_BLOCKED": "Key 限制成了 Android 应用用",
               "API_KEY_IOS_APP_BLOCKED": "Key 限制成了 iOS 应用用",
               "RATE_LIMIT_EXCEEDED": "超出了调用配额", "RESOURCE_EXHAUSTED": "超出了调用配额"}
_PRICE = {"PRICE_LEVEL_FREE": "免费", "PRICE_LEVEL_INEXPENSIVE": "便宜", "PRICE_LEVEL_MODERATE": "中等",
          "PRICE_LEVEL_EXPENSIVE": "偏贵", "PRICE_LEVEL_VERY_EXPENSIVE": "很贵"}
_CLOSED = {"CLOSED_TEMPORARILY": "暂时停业", "CLOSED_PERMANENTLY": "已永久停业"}
_VEHICLE = {"BUS": "公交", "INTERCITY_BUS": "长途巴士", "TROLLEYBUS": "无轨电车", "SUBWAY": "地铁", "METRO_RAIL": "轻轨",
            "TRAM": "有轨电车", "MONORAIL": "单轨", "RAIL": "火车", "HEAVY_RAIL": "火车", "COMMUTER_TRAIN": "通勤火车",
            "HIGH_SPEED_TRAIN": "高铁", "LONG_DISTANCE_TRAIN": "长途火车", "FERRY": "轮渡", "CABLE_CAR": "缆车",
            "GONDOLA_LIFT": "缆车", "FUNICULAR": "缆索铁路", "SHARE_TAXI": "合乘出租"}


def settings(cfg) -> dict:
    """The [google_maps] table with defaults."""
    return _settings(cfg, SECTION, DEFAULTS)


def available(cfg) -> bool:
    """On in 系统插件 and a key is set."""
    return bool(settings(cfg)["enabled"]) and bool(keys.get(KEY))


def _text(v) -> str:
    """A LocalizedText ({text, languageCode}) or a plain string."""
    if isinstance(v, dict):
        v = v.get("text")
    return v.strip() if isinstance(v, str) else ""


def _post(url: str, body: dict, fields: str, timeout: float) -> dict:
    key = keys.get(KEY)
    if not key:
        raise MapError("还没配置 Google 地图 Key")
    headers = {"X-Goog-Api-Key": key, "X-Goog-FieldMask": fields}
    try:
        r = httpx.post(url, json=body, headers=headers, timeout=timeout)
    except httpx.HTTPError as e:
        raise MapError(f"Google 地图接口连不上（{type(e).__name__}）；在国内要给机器人开代理") from None
    try:
        data = r.json()
    except ValueError:
        data = None
    if r.status_code == 200 and isinstance(data, dict):
        runtime.record(ID)
        return data
    e = (data or {}).get("error") if isinstance(data, dict) else None
    e = e if isinstance(e, dict) else {}
    reasons = [d.get("reason") for d in e.get("details") or [] if isinstance(d, dict) and d.get("reason")]
    status = str(e.get("status") or f"HTTP {r.status_code}")
    why = next((_KEY_ERRORS[x] for x in reasons + [status] if x in _KEY_ERRORS), "")
    if not why and r.status_code in (401, 403):
        why = "Key 没有权限"
    if why:
        err = MapError(f"Google 地图 API Key 有问题：{why}（{reasons[0] if reasons else status}）")
        runtime.record(ID, str(err))
        raise err
    msg = scrub(str(e.get("message") or ""), key)[:160]
    raise MapError(f"Google 地图接口出错：{status}" + (f"：{msg}" if msg else ""))


def _latlng(place: str) -> dict | None:
    if (m := COORD_RE.match(place or "")):
        return {"latitude": float(m[2]), "longitude": float(m[1])}
    return None


def _where(place: str, city: str) -> str:
    q = (place or "").strip()
    return f"{q} {city}" if city and city not in q else q


def _place(p: dict, center: dict | None) -> dict:
    out = {"name": _text(p.get("displayName")), "address": _text(p.get("formattedAddress")),
           "type": _text(p.get("primaryTypeDisplayName"))}
    loc = p.get("location") or {}
    if center and num(loc.get("latitude")) is not None and num(loc.get("longitude")) is not None:
        out["distance_m"] = meters_between(center["latitude"], center["longitude"],
                                           float(loc["latitude"]), float(loc["longitude"]))
    if (closed := _CLOSED.get(p.get("businessStatus") or "")):
        out["status"] = closed
    if (rating := num(p.get("rating"))) is not None:
        out["rating"] = rating
        if (n := num(p.get("userRatingCount"))):
            out["ratings"] = int(n)
    if (price := _PRICE.get(p.get("priceLevel") or "")):
        out["price"] = price
    if (tel := _text(p.get("nationalPhoneNumber"))):
        out["tel"] = tel
    hours = p.get("currentOpeningHours")
    if isinstance(hours, dict) and isinstance(hours.get("openNow"), bool):
        out["open_now"] = hours["openNow"]
    return {k: v for k, v in out.items() if v not in ("", None)}


def _find(query: str, s: dict, limit: int, fields: tuple, bounds: dict | None = None) -> list[dict]:
    body = {"textQuery": query, "pageSize": limit}
    if s.get("language"):
        body["languageCode"] = s["language"]
    if bounds:
        body["locationRestriction"] = {"rectangle": bounds}
        body["rankPreference"] = "DISTANCE"  # else the top 20 by relevance can miss the nearest
    data = _post(PLACES, body, ",".join(fields), float(s["timeout_seconds"]))
    return [p for p in data.get("places") or [] if isinstance(p, dict)]


def locate(place: str, region: str = "", cfg=None) -> list[dict]:
    """The places `place` in `region` may be, best match first: [{area, lat, lon}], [] for none."""
    out = []
    for p in _find(_where(place, region), settings(cfg), 5, ("places.displayName", "places.formattedAddress", "places.location")):
        loc = p.get("location") or {}
        if num(loc.get("latitude")) is not None and num(loc.get("longitude")) is not None:
            out.append({"area": _text(p.get("formattedAddress")) or _text(p.get("displayName")) or place,
                        "lat": float(loc["latitude"]), "lon": float(loc["longitude"])})
    return out


def _box(center: dict, radius: float) -> dict:
    """The rectangle around a circle (Text Search restricts only to a rectangle)."""
    dlat = radius / 111320
    dlng = radius / (111320 * max(math.cos(math.radians(center["latitude"])), 0.01))
    return {"low": {"latitude": center["latitude"] - dlat, "longitude": center["longitude"] - dlng},
            "high": {"latitude": center["latitude"] + dlat, "longitude": center["longitude"] + dlng}}


def search(query: str, city: str = "", near: str = "", cfg=None, limit: int | None = None) -> dict:
    """Places matching `query`: around `near` (nearest first) when given, else in `city`."""
    s = settings(cfg)
    limit = max(1, min(20, int(limit or s["max_results"])))
    fields = _PRO + (_DETAILS if s["details"] else ())
    if not (query or "").strip():
        raise MapError("要搜的内容不能为空")
    if not near:
        found = _find(_where(query, city), s, limit, fields)
        out = {"places": [_place(p, None) for p in found[:limit]]}
        if not out["places"]:
            out["note"] = f"没有找到「{_where(query, city)}」"
        return out
    center, out = _latlng(near), {"near": {"name": near.strip()}}
    if center is None:
        hit = _find(_where(near, city), s, 1, ("places.displayName", "places.formattedAddress", "places.location"))
        loc = (hit[0].get("location") or {}) if hit else {}
        if num(loc.get("latitude")) is None or num(loc.get("longitude")) is None:
            raise MapError(f"Google 地图上找不到「{_where(near, city)}」")
        center = {"latitude": float(loc["latitude"]), "longitude": float(loc["longitude"])}
        out["near"] = {k: v for k, v in (("name", _text(hit[0].get("displayName"))),
                                         ("address", _text(hit[0].get("formattedAddress")))) if v}
    radius = float(s["radius_meters"])
    places = [_place(p, center) for p in _find(query.strip(), s, 20, fields, _box(center, radius))]
    places = sorted((p for p in places if p.get("distance_m", 0) <= radius), key=lambda p: p.get("distance_m", 0))
    out["places"] = places[:limit]
    if not out["places"]:
        out["note"] = f"没有找到「{near.strip()}」附近 {int(radius)} 米内的「{query.strip()}」"
    return out


def _waypoint(place: str, city: str) -> dict:
    if (ll := _latlng(place)):
        return {"location": {"latLng": ll}}
    q = _where(place, city)
    if not q:
        raise MapError("地点不能为空")
    return {"address": q}


def _secs(d) -> float | None:
    """A protobuf Duration as JSON: "1234s"."""
    return num(d[:-1]) if isinstance(d, str) and d.endswith("s") else num(d)


def _transit_steps(route: dict) -> list[str]:
    steps, walk = [], 0.0
    for leg in route.get("legs") or []:
        for st in leg.get("steps") or []:
            if not isinstance(st, dict):
                continue
            t = st.get("transitDetails")
            if st.get("travelMode") != "TRANSIT" or not isinstance(t, dict):
                walk += num(st.get("distanceMeters")) or 0
                continue
            if walk >= 1:
                steps.append(f"步行 {int(walk)} 米")
            walk = 0.0
            line = t.get("transitLine") or {}
            vehicle = line.get("vehicle") or {}
            kind = _VEHICLE.get(vehicle.get("type") or "") or _text(vehicle.get("name"))
            name = _text(line.get("nameShort")) or _text(line.get("name"))
            stops = t.get("stopDetails") or {}
            times = t.get("localizedValues") or {}
            dep_t = _text(((times.get("departureTime") or {}).get("time")))
            arr_t = _text(((times.get("arrivalTime") or {}).get("time")))
            dep = _text((stops.get("departureStop") or {}).get("name"))
            arr = _text((stops.get("arrivalStop") or {}).get("name"))
            head = _text(t.get("headsign"))
            n = num(t.get("stopCount"))
            extra = "，".join(x for x in (f"{int(n)} 站" if n else "", f"往 {head}" if head else "") if x)
            steps.append(" ".join(x for x in (kind, name) if x) + f"：{dep} {dep_t}".rstrip() + " 上车 → "
                         + f"{arr} {arr_t}".strip() + " 下车" + (f"（{extra}）" if extra else ""))
    if walk >= 1:
        steps.append(f"步行 {int(walk)} 米")
    return steps


def route(origin: str, destination: str, mode: str = "driving", city: str = "", cfg=None) -> dict:
    """Distance and time from `origin` to `destination`; for transit, up to 3 plans with their lines."""
    if mode not in MODES:
        raise MapError(f"出行方式只能是 {' / '.join(MODES)}")
    s = settings(cfg)
    body = {"origin": _waypoint(origin, city), "destination": _waypoint(destination, city),
            "travelMode": _TRAVEL[mode], "units": "METRIC"}
    if s.get("language"):
        body["languageCode"] = s["language"]
    if mode == "transit":
        body["computeAlternativeRoutes"] = True
    data = _post(ROUTES, body, _TRANSIT_FIELDS if mode == "transit" else _ROUTE_FIELDS, float(s["timeout_seconds"]))
    routes = [r for r in data.get("routes") or [] if isinstance(r, dict)]
    out = {"from": origin.strip(), "to": destination.strip(), "mode": mode}
    if not routes:
        out["note"] = "Google 没有给出路线（可能太远、跨海，或者这里查不到公交）"
        return out
    if mode == "transit":
        plans = []
        for r in routes[:3]:
            plan = {"minutes": minutes(_secs(r.get("duration"))), "distance_km": km(r.get("distanceMeters")),
                    "steps": _transit_steps(r)}
            if (fare := _text((r.get("localizedValues") or {}).get("transitFare"))):
                plan["fare"] = fare
            plans.append({k: v for k, v in plan.items() if v not in (None, [], "")})
        out["plans"] = plans
        return out
    r = routes[0]
    out.update(distance_km=km(r.get("distanceMeters")), minutes=minutes(_secs(r.get("duration"))))
    if (via := _text(r.get("description"))):
        out["via"] = via
    if (warn := [w for w in r.get("warnings") or [] if isinstance(w, str)][:2]):
        out["warnings"] = warn
    return {k: v for k, v in out.items() if v is not None}


def check() -> dict:
    """The panel's 检测: a Text Search for IDs only (free) and one walking route (Essentials)."""
    if not keys.get(KEY):
        return {"ok": False, "detail": "还没填 Key"}
    try:
        _post(PLACES, {"textQuery": "Eiffel Tower", "pageSize": 1}, "places.id", 10)
        _post(ROUTES, {"origin": {"location": {"latLng": {"latitude": 48.8584, "longitude": 2.2945}}},
                       "destination": {"location": {"latLng": {"latitude": 48.8606, "longitude": 2.3376}}},
                       "travelMode": "WALK"}, "routes.duration", 10)
    except MapError as e:
        return {"ok": False, "detail": str(e)}
    return {"ok": True, "detail": "Key 可用（地点和路线两项 API 都通）"}


# what the 系统设定 pages show of it: its settings, switch and login (panel/api/sources.py lists them)
CONFIG = schema.register_configurable(schema.Configurable(
    "google_maps", "Google 地图", "回复时查国外的地点、周边和路线（开车、公共交通、步行）；国内数据差。"
                                  "国内网络连不上 Google，机器人这台电脑要开代理。",
    section="google_maps",
    default_on=False,
    labels={**MAP_LABELS,
            "language": {"label": "结果语言", "enum": {"zh-CN": "中文", "en": "English"},
                         "help": "地名和地址用什么语言；没有中文名的地方照样是当地写法"},
            "details": {"label": "评分、电话和营业时间", "advanced": True,
                        "help": "搜索结果多带这几项；Google 按更贵的档计费：每月免费 1000 次，不开是 5000 次"}},
    auth=schema.Auth(
        check=check,
        keys=("google_maps_key",),
        kind="key",
        help="Google Cloud 控制台 → 新建项目并绑结算账号（要信用卡）→ 启用 Places API (New) 和 Routes API → "
                     "凭据 → 创建 API 密钥，API 限制只勾这两项。每项每月有免费额度，超出会扣费：可在「配额」里设每日上限",
        paste={"key": "google_maps_key", "help": "粘贴 Google Maps Platform 的 API 密钥（AIza 开头）"})))
