"""高德地图 (AMap): places by keyword in a city or around a place, and routes (driving, public transit, walking),
from the AMap Web Service API (restapi.amap.com, a fixed host: nothing the chat says can point a request anywhere
else) with the key `amap_key` in secrets/keys.toml. Mainland China only. wxbot/features/maps/__init__.py makes the tools.

Only the fields worth saying in a chat go back to the model (name, address, distance, time, cost, lines).
The key travels in the query string, so no request URL or exception text carrying it is logged or returned.
"""
import httpx

from ai import keys

from ...core import schema
from ...infra import runtime
from .common import COORD_RE, MAP_LABELS, MODES, MapError, km, minutes, scrub
from .common import settings as _settings

ID = "amap"
LABEL = "高德"
SECTION = "amap"
HOST = "https://restapi.amap.com"
KEY = "amap_key"
DEFAULTS = {"enabled": False, "max_results": 5, "radius_meters": 3000, "timeout_seconds": 10}
# AMap `info` codes that a person fixes in 系统设定 (the key, its type, its quota), not a retry
_KEY_ERRORS = {"INVALID_USER_KEY": "Key 不正确或已删除", "USERKEY_PLAT_NOMATCH": "Key 的服务平台不是「Web服务」",
               "INVALID_USER_SCODE": "Key 的安全密钥不匹配", "SERVICE_NOT_AVAILBALE": "Key 没有开通这项服务",
               "INSUFFICIENT_PRIVILEGES": "Key 没有这项服务的权限", "INVALID_USER_IP": "Key 设了 IP 白名单，本机不在里面",
               "DAILY_QUERY_OVER_LIMIT": "Key 今天的调用量用完了", "USER_DAILY_QUERY_OVER_LIMIT": "Key 今天的调用量用完了",
               "ACCESS_TOO_FREQUENT": "调用太频繁", "CUQPS_HAS_EXCEEDED_THE_LIMIT": "调用太频繁"}


def settings(cfg) -> dict:
    """The [amap] table with defaults."""
    return _settings(cfg, SECTION, DEFAULTS)


def available(cfg) -> bool:
    """On in 系统插件 and a key is set."""
    return bool(settings(cfg)["enabled"]) and bool(keys.get(KEY))


def _s(v) -> str:
    """AMap sends an empty field as [] (or {}): a string, "" for those."""
    return v.strip() if isinstance(v, str) else ""


def _num(v) -> float | None:
    try:
        return float(_s(v))
    except ValueError:
        return None


def _get(path: str, params: dict, timeout: float) -> dict:
    key = keys.get(KEY)
    if not key:
        raise MapError("还没配置高德 Key")
    try:
        r = httpx.get(HOST + path, params={**params, "key": key, "output": "JSON"}, timeout=timeout)
    except httpx.HTTPError as e:  # its text may hold the request URL, and so the key
        raise MapError(f"高德接口连不上（{type(e).__name__}）") from None
    if r.status_code != 200:
        raise MapError(f"高德接口 HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError:
        raise MapError("高德接口返回的不是 JSON") from None
    if str(data.get("status")) != "1":
        info = scrub(_s(data.get("info")) or "UNKNOWN", key)
        why = _KEY_ERRORS.get(info)
        err = MapError(f"高德 API Key 有问题：{why}（{info}）" if why else f"高德接口出错：{info}")
        if why:
            runtime.record(ID, str(err))
        raise err
    runtime.record(ID)
    return data


def _place(p: dict) -> dict:
    out = {"name": _s(p.get("name")), "address": _s(p.get("address")),
           "area": "".join(dict.fromkeys(x for x in (_s(p.get("pname")), _s(p.get("cityname")), _s(p.get("adname"))) if x)),
           "type": _s(p.get("type")).split(";")[-1]}
    if (d := _num(p.get("distance"))) is not None:
        out["distance_m"] = int(d)
    biz = p.get("biz_ext") if isinstance(p.get("biz_ext"), dict) else {}
    if (rating := _s(biz.get("rating"))):
        out["rating"] = rating
    if (cost := _s(biz.get("cost"))):
        out["avg_cost_yuan"] = cost
    if (tel := _s(p.get("tel"))):
        out["tel"] = tel
    return {k: v for k, v in out.items() if v not in ("", None)}


def _resolve(place: str, city: str, timeout: float) -> dict:
    """{name, address, location "lng,lat", citycode} of a place name, an address, or "lng,lat"."""
    if (m := COORD_RE.match(place or "")):
        return {"name": place.strip(), "address": "", "location": f"{m[1]},{m[2]}", "citycode": ""}
    q = (place or "").strip()
    if not q:
        raise MapError("地点不能为空")
    data = _get("/v3/place/text", {"keywords": q, "city": city, "citylimit": "true" if city else "false",
                                   "offset": 1, "page": 1, "extensions": "base"}, timeout)
    for p in data.get("pois") or []:
        if _s(p.get("location")):
            return {"name": _s(p.get("name")), "address": _s(p.get("address")),
                    "location": _s(p.get("location")), "citycode": _s(p.get("citycode"))}
    data = _get("/v3/geocode/geo", {"address": q, "city": city}, timeout)
    for g in data.get("geocodes") or []:
        if _s(g.get("location")):
            return {"name": q, "address": _s(g.get("formatted_address")),
                    "location": _s(g.get("location")), "citycode": _s(g.get("citycode"))}
    raise MapError(f"高德地图上找不到「{q}」" + (f"（在{city}）" if city else ""))


def _address(region: str, place: str) -> str:
    """`region` and `place` as one address, what they share said once: 高德 finds a shop in 香港 for 上海上海."""
    if place in region or region in place:
        return max(place, region, key=len)
    n = next((n for n in range(min(len(region), len(place)), 1, -1) if region.endswith(place[:n])), 0)
    return region + place[n:]


def locate(place: str, region: str = "", cfg=None) -> list[dict]:
    """The areas and addresses `place` in `region` may be: [{area, lat, lon}], [] for none."""
    data = _get("/v3/geocode/geo", {"address": _address(region, place), "city": ""}, float(settings(cfg)["timeout_seconds"]))
    out = []
    for g in data.get("geocodes") or []:
        if (m := COORD_RE.match(_s(g.get("location")))):
            out.append({"area": _s(g.get("formatted_address")) or place, "lat": float(m[2]), "lon": float(m[1])})
    return out


def _citycode(where: dict, timeout: float) -> str:
    if where.get("citycode"):
        return where["citycode"]
    data = _get("/v3/geocode/regeo", {"location": where["location"]}, timeout)
    comp = (data.get("regeocode") or {}).get("addressComponent") or {}
    return _s(comp.get("citycode"))


def search(query: str, city: str = "", near: str = "", cfg=None, limit: int | None = None) -> dict:
    """Places matching `query`: around `near` (nearest first) when given, else in `city`."""
    s = settings(cfg)
    timeout, limit = float(s["timeout_seconds"]), int(limit or s["max_results"])
    if not (query or "").strip():
        raise MapError("要搜的内容不能为空")
    if near:
        center = _resolve(near, city, timeout)
        data = _get("/v3/place/around", {"location": center["location"], "keywords": query.strip(),
                                         "radius": int(s["radius_meters"]), "sortrule": "distance",
                                         "offset": limit, "page": 1, "extensions": "all"}, timeout)
        out = {"near": {k: center[k] for k in ("name", "address") if center[k]}}
    else:
        data = _get("/v3/place/text", {"keywords": query.strip(), "city": city,
                                       "citylimit": "true" if city else "false",
                                       "offset": limit, "page": 1, "extensions": "all"}, timeout)
        out = {}
    out["places"] = [_place(p) for p in (data.get("pois") or [])[:limit]]
    if not out["places"]:
        out["note"] = "没有找到" + (f"「{near}」附近 {int(s['radius_meters'])} 米内" if near else "") + f"的「{query}」"
    return out


def _segment(seg: dict) -> list[str]:
    """One transit segment as steps: walk, a bus / metro line, a train."""
    steps = []
    walk = seg.get("walking") if isinstance(seg.get("walking"), dict) else {}
    if (d := _num(walk.get("distance"))):
        steps.append(f"步行 {int(d)} 米")
    bus = seg.get("bus") if isinstance(seg.get("bus"), dict) else {}
    lines = [b for b in (bus.get("buslines") or []) if isinstance(b, dict) and _s(b.get("name"))]
    if lines:
        b = lines[0]
        dep = _s((b.get("departure_stop") or {}).get("name"))
        arr = _s((b.get("arrival_stop") or {}).get("name"))
        via = _s(b.get("via_num"))
        alt = "、".join(_s(x.get("name")).split("(")[0] for x in lines[1:3])
        steps.append(f"{_s(b['name']).split('(')[0]}：{dep} 上车 → {arr} 下车" + (f"（{int(via) + 1} 站）" if via.isdigit() else "")
                     + (f"，也可坐 {alt}" if alt else ""))
    rail = seg.get("railway") if isinstance(seg.get("railway"), dict) else {}
    if _s(rail.get("name")) or _s(rail.get("trip")):
        dep, arr = rail.get("departure_stop") or {}, rail.get("arrival_stop") or {}
        steps.append(f"{_s(rail.get('trip')) or _s(rail.get('name'))}：{_s(dep.get('name'))} {_s(dep.get('time'))} 开"
                     f" → {_s(arr.get('name'))} {_s(arr.get('time'))} 到".replace("  ", " "))
    return steps


def route(origin: str, destination: str, mode: str = "driving", city: str = "", cfg=None) -> dict:
    """Distance, time and cost from `origin` to `destination`; for transit, up to 3 plans with their lines."""
    if mode not in MODES:
        raise MapError(f"出行方式只能是 {' / '.join(MODES)}")
    timeout = float(settings(cfg)["timeout_seconds"])
    a, b = _resolve(origin, city, timeout), _resolve(destination, city, timeout)
    out = {"from": {k: a[k] for k in ("name", "address") if a[k]}, "to": {k: b[k] for k in ("name", "address") if b[k]},
           "mode": mode}
    if mode == "transit":
        c1 = _citycode(a, timeout)
        c2 = _citycode(b, timeout)
        if not c1:
            raise MapError("不知道起点在哪个城市，查不了公交")
        data = _get("/v3/direction/transit/integrated", {"origin": a["location"], "destination": b["location"],
                                                         "city": c1, "cityd": c2 or c1, "strategy": 0,
                                                         "extensions": "base"}, timeout)
        r = data.get("route") or {}
        if (dist := km(r.get("distance"))) is not None:
            out["distance_km"] = dist
        if (taxi := _s(r.get("taxi_cost"))):
            out["taxi_cost_yuan"] = taxi
        plans = []
        for t in (r.get("transits") or [])[:3]:
            steps = [x for seg in (t.get("segments") or []) for x in _segment(seg)]
            plan = {"minutes": minutes(t.get("duration")), "steps": steps}
            if (cost := _s(t.get("cost"))):
                plan["cost_yuan"] = cost
            if (w := _num(t.get("walking_distance"))):
                plan["walk_m"] = int(w)
            plans.append({k: v for k, v in plan.items() if v not in (None, [], "")})
        out["plans"] = plans
        if not plans:
            out["note"] = "高德没有给出公交方案（可能太近或太远，或者不在同一片公交网里）"
        return out
    # The taxi fare comes back only with extensions=all (transit gives it either way).
    data = _get(f"/v3/direction/{mode}", {"origin": a["location"], "destination": b["location"],
                                          "extensions": "all" if mode == "driving" else "base"}, timeout)
    r = data.get("route") or {}
    paths = r.get("paths") or []
    if not paths:
        raise MapError("高德没有给出路线")
    p = paths[0]
    out.update(distance_km=km(p.get("distance")), minutes=minutes(p.get("duration")))
    if mode == "driving":
        if (taxi := _s(r.get("taxi_cost"))):
            out["taxi_cost_yuan"] = taxi
        if (tolls := _num(p.get("tolls"))):
            out["tolls_yuan"] = tolls
        if (lights := _s(p.get("traffic_lights"))):
            out["traffic_lights"] = lights
        roads = [_s(st.get("road")) for st in (p.get("steps") or []) if isinstance(st, dict)]
        if (roads := [x for x in dict.fromkeys(roads) if x][:6]):
            out["main_roads"] = roads
    return {k: v for k, v in out.items() if v is not None}


def check() -> dict:
    """The panel's 检测: one geocode with the stored key."""
    if not keys.get(KEY):
        return {"ok": False, "detail": "还没填 Key"}
    try:
        _get("/v3/geocode/geo", {"address": "北京市天安门"}, 10)
    except MapError as e:
        return {"ok": False, "detail": str(e)}
    return {"ok": True, "detail": "Key 可用"}


# what the 系统设定 pages show of it: its settings, switch and login (panel/api/sources.py lists them)
CONFIG = schema.register_configurable(schema.Configurable(
    "amap", "高德地图", "回复时查国内的地点、周边和路线（开车、公交地铁、步行）；只覆盖中国。",
    section="amap",
    default_on=False,
    labels=MAP_LABELS,
    auth=schema.Auth(
        check=check,
        keys=("amap_key",),
        kind="key",
        help="高德开放平台（lbs.amap.com）→ 应用管理 → 添加 Key，服务平台选「Web服务」；个人认证开发者有免费额度",
        paste={"key": "amap_key", "help": "粘贴高德「Web服务」类型的 Key"})))
