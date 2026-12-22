"""Where things are. Run from a checkout (also in the Docker image), the shipped files and the user's sit side by
side in it. Installed as a package (`uvx wechat-reply setup`), the shipped files are inside the package, which every
update replaces, and the user's are in ~/wechat-reply (or $WECHAT_REPLY_DIR)."""
import os

_CODE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the checkout, or site-packages
_SHIPPED = os.path.join(_CODE, "wxbot", "shipped")  # only in the wheel (pyproject.toml, force-include)
PACKAGED = os.path.isdir(_SHIPPED)

ROOT = _SHIPPED if PACKAGED else _CODE  # what we ship: config.toml, examples/, scripts/. Never write here
# the user's files: config.local.toml, secrets/, data/
HOME = (os.path.abspath(os.path.expanduser(os.environ.get("WECHAT_REPLY_DIR", "").strip() or "~/wechat-reply"))
        if PACKAGED else _CODE)
DATA = os.path.join(HOME, "data")

BOT_CMD = "uvx wechat-reply" if PACKAGED else "uv run monitor.py"  # as the user types them, for messages
SETUP_CMD = "uvx wechat-reply setup" if PACKAGED else "scripts/setup.sh"
SETUP_HINT = f"在{'终端' if PACKAGED else '项目目录'}运行 {SETUP_CMD}"
