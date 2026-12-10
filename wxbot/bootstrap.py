"""The one place that loads the built-in site readers and features and installs them where lower layers
look them up: L1 net's User-Agent table and the transport's Mini Program table today, the settings and
feature registries as they arrive. Lower layers never import upward: they are told. Every entry point calls
load_all() before anything runs: monitor.py (via wxbot.main), panel/server.py and tests/run.py. Calling it
again does nothing."""
_loaded = False


def load_all() -> None:
    global _loaded
    if _loaded:
        return
    from . import sources  # the 系统插件 table, with every site reader
    from .infra import net
    from .transport import base as transport_base

    net.set_ua_lookup(lambda host: (r.ua if (r := sources.reader_for_host(host)) else None))
    transport_base.set_weapp_resolver(lambda appid, uname, src_low, path_low, qs: next(
        (r.weapp.url(path_low, qs) for r in sources.READERS
         if r.weapp and r.weapp.matches(appid, uname, src_low, path_low)), ""))
    _loaded = True
