"""The one place that loads the built-in readers and features and installs them where lower layers look them
up: L1 net's User-Agent table, the transport's Mini Program table, and the config tables each module declares
(core/schema.py, checked only once all of them are in). Lower layers never import upward: they are told.
Every entry point calls load_all() before anything runs: monitor.py (via wxbot.main), panel/server.py and
tests/run.py. Calling it again does nothing."""
import importlib

from . import sources
from .core import schema
from .infra import net
from .transport import base as transport_base

# Every module that registers something on import. A new reader, feature or config table goes here.
BUILTIN = (
    "wxbot.sources",            # the 系统插件 table, with every site reader
    "wxbot.plugins",            # the per-chat plugins; checks [plugins] and each chat's plugins table
    "wxbot.maps",               # [amap], [google_maps]
    "wxbot.files",              # [files]
    "wxbot.memory",             # [memory]
    "wxbot.media.emoticons",    # [emoji]
    "wxbot.media.stt",          # [stt]
    "wxbot.transport.base",     # [wechat]
)
_loaded = False


def load_all() -> None:
    global _loaded
    if _loaded:
        return
    for name in BUILTIN:
        importlib.import_module(name)
    net.set_ua_lookup(lambda host: (r.ua if (r := sources.reader_for_host(host)) else None))
    transport_base.set_weapp_resolver(lambda appid, uname, src_low, path_low, qs: next(
        (r.weapp.url(path_low, qs) for r in sources.READERS
         if r.weapp and r.weapp.matches(appid, uname, src_low, path_low)), ""))
    schema.mark_loaded()
    _loaded = True
