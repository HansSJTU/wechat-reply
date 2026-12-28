"""The one place that loads the built-in readers and features and installs them where lower layers look them
up: L1 net's User-Agent table, the transport's Mini Program table, and the config tables each module declares
(core/schema.py, checked only once all of them are in); and tells ai/ where the user's keys are. Lower layers never
import upward: they are told.
Every entry point calls load_all() before anything runs: monitor.py (via wxbot.app.main), panel/server.py and
tests/run.py. Calling it again does nothing."""
import importlib
import os

from ai import keys

from .. import features
from ..core import paths, schema
from ..infra import net
from ..readers import sites
from ..transport import base as transport_base

# Every module that registers something on import. A new reader, feature or config table goes here.
BUILTIN = (
    "wxbot.readers.web",        # 链接解析 and 公众号; the [links] table (readers/sites.py)
    "wxbot.features.abilities",  # what the reply model is told it can do here
    "wxbot.features.links",     # 链接阅读回复工具 (read_link)
    "wxbot.features.files",     # 文件; [files]
    "wxbot.features.records",   # 转发的聊天记录里的图片 (read_record_images)
    *(f"wxbot.features.{m}" for m in ("weather", "market", "news", "path")),  # the pushers, in the 插件 page's order
    "wxbot.features.maps",      # 高德 / Google 地图: Configurables, chat attachables, their tools; [amap], [google_maps]
    "wxbot.features.watch",     # 盯消息: attachable, pusher, watch_page (reads pages through links)
    "wxbot.features.weather_place",  # set_weather_place: moving the weather alerts from the chat (uses the maps)
    "wxbot.features.svg",       # SVG 画图: Configurable, chat attachable, send_svg tool; [svg]
    "wxbot.features.deep_analysis",  # 深度分析: Configurable, chat attachable, deep_analyze tool; [deep_analysis]
    "wxbot.features.fortune",   # 赛博算命: Configurable, chat attachable, fortune / almanac / birth_profile; [fortune]
    "wxbot.features.turtle_soup",  # 海龟汤: Configurable, chat attachable, turtle_soup tool, the game (Session); [turtle_soup]
    "wxbot.features.skills",    # each skill in data/skills as a chat attachable, and their tools
    *(f"wxbot.readers.{m}" for m in ("xhs", "douyin", "bili", "youtube", "weibo", "zhihu", "douban", "toutiao",
                                     "tencent_news", "channels")),  # the sites and 视频号, each with its reader
    "wxbot.media.videos",       # 视频理解; [video]
    "wxbot.features",           # the chat slices' registries; checks [plugins] and each chat's plugins table
    "wxbot.features.memory",    # [memory]
    "wxbot.features.red_packet",  # [red_packet]
    "wxbot.media.emoticons",    # [emoji]
    "wxbot.features.emoji",     # 表情包回复工具 (send_sticker / search_stickers)
    "wxbot.media.stt",          # [stt]
    "wxbot.transport.base",     # [wechat], [media]
    "wxbot.app.housekeeping",   # [housekeeping]
)
_loaded = False


def load_all() -> None:
    global _loaded
    if _loaded:
        return
    keys.SECRETS = os.path.join(paths.HOME, "secrets")
    keys.KEYS_FILE = os.path.join(keys.SECRETS, "keys.toml")
    for name in BUILTIN:
        importlib.import_module(name)
    net.set_ua_lookup(lambda host: (r.ua if (r := sites.reader_for_host(host)) else None))
    transport_base.set_weapp_resolver(lambda appid, uname, src_low, path_low, qs: next(
        (r.weapp.url(path_low, qs) for r in sites.readers()
         if r.weapp and r.weapp.matches(appid, uname, src_low, path_low)), ""))
    schema.mark_loaded()
    features.check_slices()  # slices sharing an id describe one feature
    _loaded = True
