"""API keys & site credentials: environment variables first, then secrets/keys.toml (mode 600, never commit)."""
import os
import tempfile
import threading
import tomllib

SECRETS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "secrets")
KEYS_FILE = os.path.join(SECRETS, "keys.toml")  # another app reusing ai/ may point this elsewhere

# name in keys.toml -> environment variable
NAMES = {
    "openai_api_key": "OPENAI_API_KEY",
    "deepseek_api_key": "DEEPSEEK_API_KEY",
    "ark_api_key": "ARK_API_KEY",
    "openrouter_api_key": "OPENROUTER_API_KEY",
    "dashscope_api_key": "DASHSCOPE_API_KEY",
    "siliconflow_api_key": "SILICONFLOW_API_KEY",
    "gemini_api_key": "GEMINI_API_KEY",
    "volcspeech_api_key": "VOLCSPEECH_API_KEY",
    # QWeather (wxbot/features/weather.py): JWT (host + developer id + project + key id + Ed25519 key file) or an API key
    "qweather_host": "QWEATHER_HOST",
    "qweather_developer_id": "QWEATHER_DEVELOPER_ID",
    "qweather_project_id": "QWEATHER_PROJECT_ID",
    "qweather_key_id": "QWEATHER_KEY_ID",
    "qweather_private_key_path": "QWEATHER_PRIVATE_KEY_PATH",
    "qweather_api_key": "QWEATHER_API_KEY",
    # map keys for the map_search / map_route reply tools (wxbot/features/maps): 高德「Web服务」, Google Maps Platform
    "amap_key": "AMAP_KEY",
    "google_maps_key": "GOOGLE_MAPS_API_KEY",
    # Optional site cookies / tokens for shared link readers (wxbot/readers/: bili, zhihu, weibo, douyin)
    "bilibili_cookie": "BILIBILI_COOKIE",
    "bilibili_refresh_token": "BILIBILI_REFRESH_TOKEN",
    "zhihu_cookie": "ZHIHU_COOKIE",
    "weibo_cookie": "WEIBO_COOKIE",
    "douyin_cookie": "DOUYIN_COOKIE",
}

_file_cache: dict | None = None
_file_sig: tuple | None = None  # (path, mtime_ns, inode): set_value replaces the file, so the inode changes too
_lock = threading.Lock()  # the /agent server handles requests in threads: reads and saves take turns


def _load() -> dict:
    """keys.toml, re-read when it changes on disk (the /agent panel updates credentials while the bot runs)."""
    global _file_cache, _file_sig
    with _lock:  # the cache and its signature change together
        path = KEYS_FILE
        try:
            st = os.stat(path)
            sig = (path, st.st_mtime_ns, st.st_ino)
        except OSError:
            sig = (path, None, None)
        if _file_cache is None or sig != _file_sig:
            try:
                with open(path, "rb") as f:
                    _file_cache = tomllib.load(f)
            except FileNotFoundError:
                _file_cache = {}
            _file_sig = sig
        return _file_cache


def env_name(name: str) -> str:
    """Its environment variable: NAMES, or the name upper-cased (a provider added in [providers])."""
    return NAMES.get(name) or name.upper()


def in_env(name: str) -> bool:
    """Set by its environment variable, which wins over the file."""
    return bool(os.environ.get(env_name(name), "").strip())


def get(name: str) -> str:
    if in_env(name):
        return os.environ[env_name(name)].strip()
    return str(_load().get(name, "")).strip()


def _restrict_windows_key_file(path: str) -> None:
    """Remove inherited access before writing secrets into the new file."""
    import re
    import subprocess

    system = os.path.join(os.environ["SystemRoot"], "System32")
    identity = subprocess.check_output([os.path.join(system, "whoami.exe"), "/user", "/fo", "csv", "/nh"])
    sid = re.search(rb'"(S-1-[0-9-]+)"', identity)
    if not sid:
        raise RuntimeError("Could not identify the Windows user for the keys file")
    grant = "*" + sid[1].decode("ascii") + ":F"
    subprocess.run([os.path.join(system, "icacls.exe"), path, "/inheritance:r", "/grant:r", grant],
                   check=True, stdout=subprocess.DEVNULL)


def set_values(pairs: dict[str, str]) -> None:
    """Write (or with "" remove) one or more keys in keys.toml in one atomic replace; mode 600."""
    import tomlkit  # /agent panel and automatic cookie refresh write

    global _file_cache, _file_sig
    with _lock:  # two saves at once would each drop the other's key
        path = KEYS_FILE
        try:
            with open(path, encoding="utf-8") as f:
                doc = tomlkit.parse(f.read())
        except FileNotFoundError:
            doc = tomlkit.document()
        for name, value in pairs.items():
            if value:
                doc[name] = value
            else:
                doc.pop(name, None)
        os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".keys-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                if os.name == "nt":
                    _restrict_windows_key_file(tmp)
                f.write(tomlkit.dumps(doc))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            _file_cache = _file_sig = None
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def set_value(name: str, value: str) -> None:
    """Write (or with "" remove) one key in keys.toml, keeping the other lines and comments; mode 600."""
    set_values({name: value})
