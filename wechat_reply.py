"""The `wechat-reply` command of the installed package (`uvx wechat-reply <command>`): installs, updates and removes
the background services, runs the panel, and passes everything else to the bot's own command line (wxbot.app.main).
In a checkout the same things are scripts/setup.sh, panel/server.py and monitor.py."""
import importlib.util
import os
import shutil
import subprocess
import sys

from wxbot import __version__
from wxbot.core import paths

SETUP = ("setup", "update", "uninstall")
USAGE = f"""wechat-reply {__version__}

安装与维护：
  uvx wechat-reply setup          安装并启动后台服务；重复运行可修复或重启
  uvx wechat-reply update         更新到最新版本并重启服务
  uvx wechat-reply uninstall      停止并移除服务和程序，配置和聊天记录会保留

命令行工具：
  uvx wechat-reply chats [关键词]                   列出或搜索会话 ID
  uvx wechat-reply send --to <id> --text '你好'     发送测试文本
  uvx wechat-reply login [--qr]                     在终端扫码登录助手号
  uvx wechat-reply sync-emoji                       同步并标注收藏表情包
  uvx wechat-reply run [--dry-run]                  在前台运行机器人（后台服务也在运行时不要用）
  uvx wechat-reply panel [--port 8766]              在前台运行管理面板

配置、密钥和聊天记录在 {paths.HOME}（用环境变量 WECHAT_REPLY_DIR 换位置）。
"""


def _complete() -> bool:
    """uvx's own copy lacks the packages that need a compiler (scripts/build_wheel.py); setup installs all of it."""
    return importlib.util.find_spec("pilk") is not None


def _hand_over() -> None:
    """Become the installed copy, if there is one. uvx picks that by itself, but not when its options differ from
    the ones it was installed with, e.g. a PyPI mirror set in only one of the two shells."""
    uv = os.environ.get("UV") or shutil.which("uv")
    if not uv:
        return
    r = subprocess.run([uv, "tool", "dir"], capture_output=True, text=True)
    tool = os.path.join(r.stdout.strip(), "wechat-reply")
    exe = os.path.join(tool, "bin", "wechat-reply")
    if r.returncode == 0 and os.path.exists(exe) and os.path.realpath(tool) != os.path.realpath(sys.prefix):
        sys.stdout.flush()
        os.execv(exe, [exe, *sys.argv[1:]])


def _setup(args: list[str]) -> None:
    """Become scripts/setup.sh, telling it which Python has the package and where the user's files go."""
    if paths.PACKAGED:
        os.environ["WXBOT_PYTHON"] = sys.executable
        os.environ["WECHAT_REPLY_DIR"] = paths.HOME
    sys.stdout.flush()
    os.execv("/bin/bash", ["/bin/bash", os.path.join(paths.ROOT, "scripts", "setup.sh"), *(args if args != ["setup"] else [])])


def main() -> None:
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    if paths.PACKAGED and not _complete():
        _hand_over()
    if cmd in SETUP:
        return _setup(args)
    if cmd in ("", "help", "-h", "--help"):  # never start a bot by accident, as a bare monitor.py would
        return print(USAGE)
    if cmd != "--version" and not _complete():
        sys.exit("wechat-reply 还没有安装，请先运行：uvx wechat-reply setup")
    if cmd == "panel":
        from panel import server
        sys.argv = [f"{sys.argv[0]} panel", "serve", *args[1:]]
        return server.main()
    from wxbot.app.main import main as bot
    return bot()


if __name__ == "__main__":
    main()
