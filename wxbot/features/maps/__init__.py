"""Map tools for the reply model: map_search (places by keyword in a city, or around a place) and map_route (driving,
public transit, walking), from 高德 (amap.py, mainland China) and Google 地图 (google.py, everywhere else).

Per chat: each provider is a ChatAttachable (MapPlugin below) the chat adds in its 插件 page
(`[chat_profiles.<chat>.plugins] amap = true`, `google_maps = true`), and `places` names the places its people mean
by 家 / 外婆家 / 公司 (one per line, "名字 = 地址"), so 回外婆家怎么走 needs no question back. A provider is used only
while it is attached and not paused there, on in 系统插件, and has its key. With both, the model says whether a
place is in mainland China and the call goes to 高德 or Google accordingly.
"""
import re

from ai import keys

from ...core import schema
from ...core.config import chat_profile
from ...core.log import log
from ...infra.reply_steps import label, short
from .. import Ability, ChatAttachable, chat_plugin_cfg, register_attachable, register_tools
from . import amap, google
from .common import MODES, MapError

PROVIDERS = {m.ID: m for m in (amap, google)}  # by plugin id: "amap", "google_maps"
_SEP = re.compile(r"\s*[=＝:：]\s*")
_PAREN = re.compile(r"\s*[（(][^）)]*[）)]\s*$")


def providers(cfg, chat: str, resolved=None) -> list:
    """The provider modules `chat` uses now: its plugin attached and not paused, on in 系统插件, and with a key."""
    return [m for pid, m in PROVIDERS.items()
            if chat_plugin_cfg(cfg, chat, pid, resolved=resolved)["enabled"] and m.available(cfg)]


def locate(cfg, chat: str, place: str, region: str, in_china: bool, resolved=None) -> list[dict]:
    """Where `place` is by the first of `chat`'s maps that knows it: [{area, lat, lon}], several for a name that is
    not unique, [] when none does. 高德 is not asked about places abroad: it answers 东京 with villages in China."""
    for m in providers(cfg, chat, resolved=resolved):
        if m is amap and not in_china:
            continue
        try:
            if hits := m.locate(place, region, cfg):
                return hits
        except MapError as e:
            log(f"[{chat}] {m.ID} locate: {e}")
    return []


MODE_NAMES = {"driving": "驾车", "transit": "公交", "walking": "步行"}


def parse_places(text: str) -> dict[str, str]:
    """`places` as {name: address}: one per line, "名字 = 地址" (also ＝ : ：); other lines are skipped."""
    out = {}
    for line in str(text or "").splitlines():
        line = line.strip().lstrip("-•*·").strip()
        parts = _SEP.split(line, maxsplit=1)
        if len(parts) == 2 and parts[0] and parts[1]:
            out[parts[0]] = parts[1]
    return out


def chat_places(cfg, chat: str, resolved=None) -> dict[str, str]:
    return parse_places(chat_profile(cfg, chat, resolved=resolved).get("places") or "")


def _lookup(places: dict, value: str) -> str:
    """A place name the chat set → its address: the exact name, or the one name whose note in brackets was left
    off ("家" for "家（爸妈）"); anything else is passed on as it is."""
    v = (value or "").strip()
    if v in places:
        return places[v]
    hits = [k for k in places if _PAREN.sub("", k) == v]
    return places[hits[0]] if len(hits) == 1 else v


def instructions(provs: list, places: dict) -> str:
    names = [p.ID for p in provs]
    parts = ["有人问去某个地方怎么走、要多久、多远、打车大概多少钱，或者想找某类店、某个地点在哪、附近有什么时，"
             "调用 map_search / map_route 查地图再回答，别凭印象编路线、距离和店名。"
             "不知道在哪个城市、起点在哪就先问一句，别乱猜。"
             "回答时说清你查的是哪个地点（同名的地方很多），只挑最有用的一两条，像发微信一样简短。"
             "时间是地图的估算，开车要考虑路况，说成“大概”。"]
    if names == ["amap"]:
        parts.append("地图用的是高德，只覆盖中国（主要是大陆）。")
    elif names == ["google_maps"]:
        parts.append("地图用的是 Google 地图，查中国大陆以外的地方；大陆的数据很差，别拿它查国内。")
    else:
        parts.append("地点在中国大陆就传 in_china=true（查高德），港澳台和国外传 false（查 Google 地图）。")
    if places:
        rows = "\n".join(f"- {k}：{v}" for k, v in places.items())
        parts.append("这个会话的常用地点（名字可以原样当 origin / destination / near 传，工具会换成地址）：\n" + rows
                     + "\n有人说“回家”“去外婆家”这类话就用这些，不用再问地址；有好几个“家”时看是谁说的"
                       "（名字后括号里写了是谁的），拿不准再问。回答里不用把整条地址念出来。")
    return "\n".join(parts)


_PLACE = "地名、店名或地址（如“上海虹桥站”“人民广场”“XX路100号”），常用地点的名字，或 “经度,纬度”"
_CITY = {"type": ["string", "null"], "description": "城市名，如“上海”“London”；知道就填，能避免同名地点查错；不知道传 null"}
_IN_CHINA = {"type": "boolean", "description": "地点在中国大陆吗：true 查高德，false（港澳台、国外）查 Google 地图"}


def tools(cfg, chat: str, resolved=None):
    """(tool specs, handlers, instructions) of the map tools for `chat`, or ([], {}, "") when it has none."""
    provs = providers(cfg, chat, resolved=resolved)
    if not provs:
        return [], {}, ""
    places = chat_places(cfg, chat, resolved=resolved)
    both = len(provs) > 1
    by_china = {p.ID == "amap": p for p in provs}

    def pick(in_china):  # with both, 高德 for mainland China and Google elsewhere
        return by_china.get(bool(in_china), provs[0]) if both else provs[0]

    def run(fn_name, in_china, *args):
        prov = pick(in_china)
        try:
            return getattr(prov, fn_name)(*args, cfg=cfg)
        except MapError as e:
            log(f"[{chat}] {prov.ID} {fn_name}: {e}")
            return {"error": str(e)}

    def map_search(query: str, city: str | None = None, near: str | None = None, in_china: bool = True):
        return run("search", in_china, query, city or "", _lookup(places, near or "") if near else "")

    def map_route(origin: str, destination: str, mode: str = "driving", city: str | None = None,
                  in_china: bool = True):
        return run("route", in_china, _lookup(places, origin), _lookup(places, destination), mode or "driving",
                   city or "")

    extra = {"in_china": _IN_CHINA} if both else {}
    search_props = {"query": {"type": "string", "description": "要找的东西：店名、地名或类别（如“川菜”“药店”“加油站”）"},
                    "city": _CITY,
                    "near": {"type": ["string", "null"], "description": "可选：找这个地点附近的；不需要传 null。" + _PLACE},
                    **extra}
    route_props = {"origin": {"type": "string", "description": "起点。" + _PLACE},
                   "destination": {"type": "string", "description": "终点。" + _PLACE},
                   "mode": {"type": "string", "enum": list(MODES), "description": "driving 开车/打车，transit 公交地铁，walking 步行"},
                   "city": _CITY, **extra}
    specs = [
        {"type": "function", "name": "map_search",
         "description": "在地图上找地点：在某个城市按关键词搜（如“上海 迪士尼”“杭州 西湖边的杭帮菜”），"
                        "或者找某个地点附近的东西（near，按距离由近到远）。返回名称、地址、距离等。",
         "parameters": {"type": "object", "additionalProperties": False, "required": list(search_props),
                        "properties": search_props},
         "strict": True},
        {"type": "function", "name": "map_route",
         "description": "算两个地点之间的路线：开车（距离、时间）、公交地铁（最多 3 个方案，含线路、站点和车次）或步行。",
         "parameters": {"type": "object", "additionalProperties": False, "required": list(route_props),
                        "properties": route_props},
         "strict": True},
    ]
    # how a call reads in the chat view's chain (wxbot/reply_steps.py): the provider it went to, what it looked for
    def search_step(a):
        return {"name": f"{'搜周边' if a.get('near') else '搜地点'} {short(a.get('query'))}",
                "tag": pick(a.get("in_china", True)).LABEL, "kind": "map",
                "note": " ".join(x for x in (a.get("city"), a.get("query")) if x) + (f"，{a['near']} 附近" if a.get("near") else "")}

    def search_result(res):
        got = [p["name"] for p in res.get("places") or [] if isinstance(p, dict) and p.get("name")]
        return f"{len(got)} 个：{'、'.join(short(n, 16) for n in got[:3])}" if got else res.get("note") or "没有找到"

    def route_step(a):
        return {"name": f"{MODE_NAMES.get(a.get('mode'), a.get('mode') or '')}路线",
                "tag": pick(a.get("in_china", True)).LABEL, "kind": "map",
                "note": f"{a.get('origin')} → {a.get('destination')}"}

    def route_result(res):
        if res.get("plans"):
            return f"{len(res['plans'])} 个方案" + (f" · {res['distance_km']} 公里" if res.get("distance_km") else "")
        return " · ".join(x for x in (f"{res['distance_km']} 公里" if res.get("distance_km") is not None else "",
                                      f"约 {res['minutes']} 分钟" if res.get("minutes") is not None else "") if x) \
            or res.get("note") or ""

    return specs, {"map_search": label(map_search, search_step, search_result),
                   "map_route": label(map_route, route_step, route_result)}, instructions(provs, places)


for _sec in ("amap", "google_maps"):  # each provider's table (the key is in secrets/keys.toml)
    schema.register(schema.Section(_sec, (
        schema.Field("enabled", "bool"), schema.Field("details", "bool"), schema.Field("language", "str"),
        schema.Field("max_results", "num", lo=1, hi=20), schema.Field("radius_meters", "num", lo=1, hi=50000),
        schema.Field("timeout_seconds", "num", lo=1))))


# ---- the slices: each provider a chat can add, the tools they share (their Configurables: amap.py, google.py)
class MapPlugin(ChatAttachable):
    """A map provider a chat adds in its 插件 page: its reply model gets map_search / map_route. Its key and global
    settings stay with the provider ([amap] / [google_maps], 系统设定 → 提醒与插件 → 回复工具); a chat's 常用地点 is
    its `places`, edited on this plugin's page."""
    category = "回复工具"

    def __init__(self, provider, description: str):
        self.provider = provider  # wxbot/features/maps/amap.py or google.py
        self.id = provider.ID
        self.name = provider.CONFIG.name
        self.description = description
        self.settings_page = f"proactive|source:{provider.ID}"

    def secrets_ready(self) -> bool:
        return bool(keys.get(self.provider.KEY))


def _ability_text(ctx) -> str:
    where = {("amap",): "国内", ("google_maps",): "国外"}.get(
        tuple(p.ID for p in providers(ctx.cfg, ctx.chat, resolved=ctx.profiles)), "国内外")
    return f"查{where}地图：地点、附近的店、开车公交步行怎么走要多久"


class _MapTools:
    id = "maps"
    order = 30
    tool_rounds = 0
    abilities = (Ability("maps", "查地图", _ability_text, tools=("map_search", "map_route"), covers=tuple(PROVIDERS),
                         on=lambda ctx: bool(providers(ctx.cfg, ctx.chat, resolved=ctx.profiles))),)

    def tools(self, cfg, chat: str, resolved=None):
        return tools(cfg, chat, resolved=resolved)


register_attachable(MapPlugin(amap, "回复时能查国内的地点、附近的店和路线（开车、公交地铁、步行）"))
register_attachable(MapPlugin(google, "回复时能查国外的地点、附近的店和路线（开车、公共交通、步行）"))
register_tools(_MapTools())
