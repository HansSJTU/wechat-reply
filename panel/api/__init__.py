"""/agent API, one module per resource. Each declares its routes: `GET` (path -> handler of the query
parameters) and `POST` (path -> handler of the JSON body); panel/server.py serves them all."""
from panel.api import chats, config, credentials, memory, models, plugins, reminders, skills, star, stickers, usage, wechat

MODULES = (config, chats, memory, reminders, plugins, skills, models, credentials, star, stickers, usage, wechat)


def _late(mod, fn):
    """A route to one of the module's own functions looks it up when called, not when the table was built: a
    test that patches `config.save_system_config` (to write into a temp dir) must reach that one, or the route
    would write the real config.local.toml. Lambdas in the tables already look their names up when called."""
    name = getattr(fn, "__name__", "")
    if getattr(mod, name, None) is fn:
        return lambda arg: getattr(mod, name)(arg)
    return fn


GET = {path: _late(m, fn) for m in MODULES for path, fn in m.GET.items()}
POST = {path: _late(m, fn) for m in MODULES for path, fn in m.POST.items()}
