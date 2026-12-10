"""L1: small text helpers: meaningful length, dates, sizes, sampling a long text, short hashes."""
import datetime
import hashlib
import re


BEIJING = datetime.timezone(datetime.timedelta(hours=8))
_PUNCT_RE = re.compile(r"[\s，。！？、；：,.!?;:/\\\-~～\[\]()（）【】]+")


def text_length(text: str) -> int:
    """Length of a post's words: no whitespace or punctuation (each site strips its own tags first)."""
    return len(_PUNCT_RE.sub("", text or ""))


def format_ts(val) -> str:
    """A Unix time in seconds or milliseconds as Beijing "YYYY-MM-DD HH:MM（北京时间）", '' when missing."""
    try:
        ts = float(val)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    return (datetime.datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts, tz=BEIJING).strftime("%Y-%m-%d %H:%M")
            + "（北京时间）")


def sample_text(text: str, budget: int, what: str = "内容") -> str:
    """Fit a long text into `budget` chars: its head, middle and tail, a third each, with the cuts marked."""
    if budget <= 0 or len(text) <= budget:
        return text
    third = budget // 3
    mid_start = max(third, (len(text) - third) // 2)
    cut = f"\n…（中间省略部分{what}）…\n"
    return text[:third].rstrip() + cut + text[mid_start:mid_start + third].strip() + cut + text[-third:].lstrip()


def format_size(n: int) -> str:
    """Human-readable SI size, as config.toml's byte caps count: "340 KB", "1.4 MB", "12 MB"; "" for none."""
    if not n or n <= 0:
        return ""
    if n >= 1_000_000:
        mb = n / 1_000_000
        return f"{mb:.1f}".removesuffix(".0") + " MB" if mb < 10 else f"{mb:.0f} MB"
    if n >= 1000:
        return f"{max(1, round(n / 1000))} KB"
    return f"{n} B"


def short_hash(url: str) -> str:
    return hashlib.md5((url or "").encode()).hexdigest()[:16]
