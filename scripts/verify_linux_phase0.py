#!/usr/bin/env -S uv run
"""Phase 0 verification script for running wechat-reply on a Linux server (native or Docker).

Checks:
  1. Sandboxed Chromium (`chromium_sandbox=True`) launch in native Linux or Docker.
  2. Offline fortune-card HTML render cold-start latency (P50 / P95 over N runs, default 3).
  3. Optional `--douyin-url <url>`: Douyin `/aweme/v1/web/aweme/detail/` fetch via New Headless Chromium.
  4. Optional `--check-login zhihu|weibo|douyin`: opt-in minimal check that site login pages render
     without a hard IP block.

Self-contained: uses only Python stdlib + Playwright.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlsplit

_DOUYIN_DETAIL_MATCH = "/aweme/v1/web/aweme/detail/"
_DOUYIN_SHARE_RE = re.compile(r"^/share/(video|note|slides)/(\d+)")

_LOGIN_URLS = {
    "zhihu": "https://www.zhihu.com/signin",
    "weibo": "https://passport.weibo.com/sso/signin?entry=miniblog&source=miniblog&url=https%3A%2F%2Fweibo.com%2F",
    "douyin": "https://www.douyin.com/",
}

_HARD_BLOCK_PATTERNS = (
    "access denied",
    "403 forbidden",
    "request blocked",
    "您的网络环境存在异常",
    "您的请求存在异常",
    "系统检测到您的网络",
    "当前ip已被限制",
    "ip受限",
)

_SOFT_CHALLENGE_PATTERNS = (
    "安全验证",
    "滑块验证",
    "请完成验证",
    "拖动下方滑块",
    "captcha",
    "verifycenter",
)

_FORTUNE_SAMPLE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<style>
  :root {
    --serif: "Songti SC", "STSong", "Noto Serif CJK SC", "Noto Serif SC", "Source Han Serif SC", Georgia, serif;
    --sans: "PingFang SC", -apple-system, "Hiragino Sans GB", "Noto Sans CJK SC", "Noto Sans SC", "Source Han Sans SC", sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 28px;
    background: #f6f1e7;
    color: #26211c;
    font-family: var(--sans);
  }
  .card {
    width: 764px;
    margin: 0 auto;
    background: #fbf8f1;
    border: 1px solid #d7ccb8;
    border-radius: 18px;
    padding: 28px 32px;
    box-shadow: 0 12px 28px rgba(48, 35, 20, 0.08);
  }
  .head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    border-bottom: 1px solid #e3dac8;
    padding-bottom: 16px;
  }
  h1 {
    margin: 0;
    font-family: var(--serif);
    font-size: 28px;
    letter-spacing: 0.08em;
  }
  .sub { color: #75695b; font-size: 14px; margin-top: 4px; }
  .pillars {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 12px;
    margin: 22px 0;
  }
  .pillar {
    background: #f3ece0;
    border: 1px solid #e0d5c1;
    border-radius: 12px;
    padding: 14px 10px;
    text-align: center;
  }
  .pillar .label { font-size: 12px; color: #7a6d5d; }
  .pillar .gz { font-family: var(--serif); font-size: 28px; margin-top: 6px; color: #286850; }
  .pillar .wx { font-size: 12px; color: #af4533; margin-top: 4px; }
  .reading h2 {
    font-family: var(--serif);
    font-size: 18px;
    margin: 18px 0 8px;
    color: #315e79;
  }
  .reading p {
    margin: 0 0 10px;
    font-size: 15px;
    line-height: 1.75;
    color: #352e27;
  }
</style>
</head>
<body>
  <div class="card">
    <div class="head">
      <div>
        <h1>八字命盘 · 渲染基准卡</h1>
        <div class="sub">甲辰年 · 丙寅月 · 戊午日 · 壬子时（Linux Chromium 冷启动校验）</div>
      </div>
      <svg width="52" height="52" viewBox="0 0 52 52" aria-hidden="true">
        <rect x="3" y="3" width="46" height="46" rx="10" fill="none" stroke="#af4533" stroke-width="2.5"/>
        <text x="26" y="33" text-anchor="middle" font-size="22" fill="#af4533" font-family="Noto Serif CJK SC, serif">吉</text>
      </svg>
    </div>
    <div class="pillars">
      <div class="pillar"><div class="label">年柱</div><div class="gz">甲辰</div><div class="wx">木 · 土</div></div>
      <div class="pillar"><div class="label">月柱</div><div class="gz">丙寅</div><div class="wx">火 · 木</div></div>
      <div class="pillar"><div class="label">日柱</div><div class="gz">戊午</div><div class="wx">土 · 火</div></div>
      <div class="pillar"><div class="label">时柱</div><div class="gz">壬子</div><div class="wx">水 · 水</div></div>
    </div>
    <div class="reading">
      <h2>格局总览</h2>
      <p>木火通明而生旺土，时柱壬子润泽全局。本卡片用于验证 Linux 服务器无头沙箱 Chromium 渲染中文字体（思源黑体 / 思源宋体）、CSS Grid 排版及内联 SVG 的速度与稳定性。</p>
      <h2>提点</h2>
      <p>冷启动 P95 建议低于 8 秒（与算命卡片默认渲染预算一致）；若明显偏慢，可检查服务器 CPU 负载、/dev/shm 配置或字体缓存。</p>
    </div>
  </div>
</body>
</html>
"""


def _import_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "未安装 playwright。请在 Linux 环境中运行：uv sync --frozen && uv run playwright install chromium"
        ) from exc
    return sync_playwright


def _in_docker() -> bool:
    if os.path.exists("/.dockerenv"):
        return True
    try:
        with open("/proc/1/cgroup", encoding="utf-8", errors="ignore") as f:
            txt = f.read().lower()
        return any(tok in txt for tok in ("docker", "containerd", "kubepods", "podman"))
    except OSError:
        return False


def _read_apparmor_userns_flag() -> str | None:
    path = "/proc/sys/kernel/apparmor_restrict_unprivileged_userns"
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def _probe_cjk_font() -> str:
    fc_match = shutil.which("fc-match")
    if not fc_match:
        return "(fc-match not found)"
    try:
        out = subprocess.check_output(
            [fc_match, "-f", "%{family[0]}\n", "sans-serif:lang=zh-cn"],
            stderr=subprocess.DEVNULL,
            timeout=5,
            text=True,
        ).strip()
        return out or "(empty)"
    except Exception as exc:
        return f"(error: {exc})"


def _env_info() -> dict[str, Any]:
    libc_name, libc_ver = platform.libc_ver()
    return {
        "platform": sys.platform,
        "machine": platform.machine(),
        "python": platform.python_version(),
        "libc": f"{libc_name} {libc_ver}".strip() or "unknown",
        "in_docker": _in_docker(),
        "euid": os.geteuid() if hasattr(os, "geteuid") else None,
        "apparmor_restrict_unprivileged_userns": _read_apparmor_userns_flag(),
        "cjk_font_sans": _probe_cjk_font(),
        "playwright_browsers_path": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""),
        "wxbot_chromium_path": os.environ.get("WXBOT_CHROMIUM_PATH", ""),
    }


def _launch_kwargs(chromium_path: str | None, *, mode: str = "fetch") -> dict[str, Any]:
    args = ["--disable-dev-shm-usage"]
    if mode in ("fetch", "login"):
        # Matches wxbot/infra/web_chromium.py fetch/login launch flags.
        args.append("--disable-blink-features=AutomationControlled")
    kwargs: dict[str, Any] = {
        "headless": True,
        "chromium_sandbox": True,
        "args": args,
    }
    if chromium_path:
        kwargs["executable_path"] = chromium_path
    elif mode != "render":
        kwargs["channel"] = "chromium"
    return kwargs


def _make_chrome_ua(browser_version: str) -> str:
    major = (browser_version or "136").split(".", 1)[0]
    ver = browser_version if re.fullmatch(r"\d+(?:\.\d+){1,3}", browser_version or "") else f"{major}.0.0.0"
    arch = "aarch64" if platform.machine().lower() in ("aarch64", "arm64") else "x86_64"
    return (
        f"Mozilla/5.0 (X11; Linux {arch}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{ver} Safari/537.36"
    )


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = max(1, math.ceil((pct / 100.0) * len(sorted_vals)))
    return sorted_vals[min(rank - 1, len(sorted_vals) - 1)]


def check_sandbox(chromium_path: str | None) -> dict[str, Any]:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return {
            "ok": False,
            "error": "当前以 root (euid=0) 运行，Chromium 沙箱禁止 root；请切换为普通用户（Docker 请传 --user UID:GID）。",
        }
    sync_playwright = _import_playwright()
    t0 = time.perf_counter()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs(chromium_path, mode="sandbox"))
            try:
                version = browser.version
                ctx = browser.new_context(offline=True)
                page = ctx.new_page()
                page.set_content("<!doctype html><html><body><h1 id='ok'>sandbox-ok</h1></body></html>")
                text = page.locator("#ok").inner_text()
                ua = page.evaluate("() => navigator.userAgent")
                ctx.close()
            finally:
                browser.close()
    except Exception as exc:
        hint = (
            "Docker 环境请确认已使用 --security-opt seccomp=./scripts/docker-seccomp.json 与非 root --user；"
            if _in_docker()
            else "原生 Ubuntu 23.10+ 请确认已为 Playwright Chromium 安装精确 AppArmor userns 规则"
            "（/etc/apparmor.d/wechat-reply-playwright-chromium-<user>）并已安装系统共享库"
            "（sudo PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m playwright install-deps chromium）。"
        )
        return {"ok": False, "error": f"{exc}", "hint": hint}
    elapsed = time.perf_counter() - t0
    return {
        "ok": text == "sandbox-ok",
        "elapsed_s": round(elapsed, 3),
        "chromium_version": version,
        "default_ua": ua,
    }


def check_render_latency(runs: int, chromium_path: str | None) -> dict[str, Any]:
    sync_playwright = _import_playwright()
    timings: list[float] = []
    sizes: list[int] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        with sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs(chromium_path, mode="render"))
            try:
                ctx = browser.new_context(
                    viewport={"width": 820, "height": 1200},
                    device_scale_factor=2,
                    offline=True,
                )
                page = ctx.new_page()
                page.set_content(_FORTUNE_SAMPLE_HTML, wait_until="load")
                png = page.screenshot(type="png", full_page=True)
                ctx.close()
            finally:
                browser.close()
        timings.append(time.perf_counter() - t0)
        sizes.append(len(png))
    s_timings = sorted(timings)
    p50 = _percentile(s_timings, 50)
    p95 = _percentile(s_timings, 95)
    return {
        "ok": all(sz > 10_000 for sz in sizes),
        "runs": runs,
        "timings_s": [round(x, 3) for x in timings],
        "p50_s": round(p50, 3),
        "p95_s": round(p95, 3),
        "min_s": round(s_timings[0], 3),
        "max_s": round(s_timings[-1], 3),
        "png_bytes": sizes[-1] if sizes else 0,
        "within_8s_budget": p95 <= 8.0,
    }


def check_douyin(url: str, timeout: float, chromium_path: str | None) -> dict[str, Any]:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {"ok": False, "url": url, "error": "无效的 URL（需要 http/https 链接）"}
    sync_playwright = _import_playwright()
    t0 = time.perf_counter()
    captured: list[dict[str, Any]] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs(chromium_path, mode="fetch"))
            try:
                ua = _make_chrome_ua(browser.version)
                ctx = browser.new_context(
                    user_agent=ua,
                    locale="zh-CN",
                    timezone_id="Asia/Shanghai",
                    viewport={"width": 1280, "height": 800},
                )
                page = ctx.new_page()

                def on_response(resp):
                    if _DOUYIN_DETAIL_MATCH not in resp.url:
                        return
                    entry: dict[str, Any] = {"url": resp.url, "status": resp.status}
                    try:
                        body = resp.text()
                        entry["bytes"] = len(body)
                        data = json.loads(body)
                        detail = data.get("aweme_detail") if isinstance(data, dict) else None
                        if isinstance(detail, dict) and detail.get("aweme_id"):
                            entry["aweme_id"] = str(detail.get("aweme_id"))
                            entry["desc"] = str(detail.get("desc") or "")[:80]
                            author = detail.get("author")
                            if isinstance(author, dict):
                                entry["author"] = str(author.get("nickname") or "")
                            entry["has_detail"] = True
                        else:
                            entry["has_detail"] = False
                            if isinstance(data, dict):
                                entry["status_code"] = data.get("status_code")
                    except Exception as exc:
                        entry["parse_error"] = str(exc)
                    captured.append(entry)

                page.on("response", on_response)
                page.goto(url, wait_until="domcontentloaded", timeout=int(timeout * 1000))
                final_url = page.url
                # If short link resolved to iesdouyin share page, also load www.douyin.com desktop page
                # where aweme/detail XHR fires (matching wxbot/readers/douyin.py fallback).
                fp = urlsplit(final_url)
                m_share = _DOUYIN_SHARE_RE.match(fp.path or "")
                if m_share and not any(c.get("has_detail") for c in captured):
                    kind, aweme_id = m_share.group(1), m_share.group(2)
                    desktop_kind = "note" if kind in ("note", "slides") else "video"
                    desktop_url = f"https://www.douyin.com/{desktop_kind}/{aweme_id}"
                    page.goto(desktop_url, wait_until="domcontentloaded", timeout=int(timeout * 1000))
                    final_url = page.url

                deadline = time.monotonic() + max(5.0, min(timeout, 15.0))
                while time.monotonic() < deadline:
                    if any(c.get("has_detail") for c in captured):
                        break
                    page.wait_for_timeout(300)

                title = page.title()
                body_text = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 400)")
                ctx.close()
            finally:
                browser.close()
    except Exception as exc:
        return {"ok": False, "url": url, "elapsed_s": round(time.perf_counter() - t0, 3), "error": str(exc)}

    elapsed = round(time.perf_counter() - t0, 3)
    good = next((c for c in captured if c.get("has_detail")), None)
    lower_text = f"{title} {body_text}".lower()
    challenge = any(pat in lower_text for pat in _SOFT_CHALLENGE_PATTERNS)
    return {
        "ok": good is not None,
        "url": url,
        "final_url": final_url,
        "title": title,
        "elapsed_s": elapsed,
        "detail_api_hits": len(captured),
        "aweme_detail": good,
        "challenge_detected": challenge,
    }


def check_login_page(site: str, timeout: float, chromium_path: str | None) -> dict[str, Any]:
    url = _LOGIN_URLS[site]
    sync_playwright = _import_playwright()
    t0 = time.perf_counter()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs(chromium_path, mode="login"))
            try:
                ua = _make_chrome_ua(browser.version)
                ctx = browser.new_context(
                    user_agent=ua,
                    locale="zh-CN",
                    timezone_id="Asia/Shanghai",
                    viewport={"width": 1280, "height": 800},
                )
                page = ctx.new_page()
                resp = page.goto(url, wait_until="domcontentloaded", timeout=int(timeout * 1000))
                status = resp.status if resp is not None else None
                page.wait_for_timeout(2000)
                final_url = page.url
                title = page.title()
                text = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 600)")
                shot = page.screenshot(type="jpeg", quality=60)
                ctx.close()
            finally:
                browser.close()
    except Exception as exc:
        return {
            "site": site,
            "url": url,
            "status_label": "FAIL",
            "ok": False,
            "elapsed_s": round(time.perf_counter() - t0, 3),
            "error": str(exc),
        }

    elapsed = round(time.perf_counter() - t0, 3)
    lower_blob = f"{title}\n{text}\n{final_url}".lower()
    hard_block = (status is not None and status in (403, 405, 429)) or (status is not None and status >= 500) or any(
        pat in lower_blob for pat in _HARD_BLOCK_PATTERNS
    )
    soft_challenge = any(pat in lower_blob for pat in _SOFT_CHALLENGE_PATTERNS)
    if hard_block:
        label = "FAIL"
        ok = False
    elif soft_challenge:
        label = "WARN"
        ok = True
    else:
        label = "PASS" if len(shot) > 5_000 else "WARN"
        ok = len(shot) > 2_000
    return {
        "site": site,
        "url": url,
        "final_url": final_url,
        "http_status": status,
        "title": title,
        "screenshot_bytes": len(shot),
        "elapsed_s": elapsed,
        "hard_block": hard_block,
        "soft_challenge": soft_challenge,
        "status_label": label,
        "ok": ok,
    }


def _parse_sites(raw: list[str] | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    for item in raw:
        for part in item.split(","):
            s = part.strip().lower()
            if not s:
                continue
            if s not in _LOGIN_URLS:
                raise ValueError(f"不支持的站点 {s!r}（可选：{', '.join(_LOGIN_URLS)}）")
            if s not in out:
                out.append(s)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=3, help="冷启动 HTML 卡片渲染次数（默认 3）")
    ap.add_argument("--douyin-url", default="", help="可选：测试抖音分享链接的 aweme/detail 抓取")
    ap.add_argument(
        "--check-login",
        action="append",
        help="可选（显式开启，最小请求）：检查登录页是否未被硬 IP 封锁，可选 zhihu|weibo|douyin（可重复或逗号分隔）",
    )
    ap.add_argument("--timeout", type=float, default=25.0, help="网络校验超时秒数（默认 25）")
    ap.add_argument(
        "--chromium-path",
        default=os.environ.get("WXBOT_CHROMIUM_PATH", ""),
        help="可选：显式指定 Chromium 可执行文件路径（默认读取 WXBOT_CHROMIUM_PATH 或 Playwright 自带）",
    )
    ap.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出完整报告")
    args = ap.parse_args(argv)

    if args.runs < 1:
        ap.error("--runs 必须 >= 1")
    try:
        login_sites = _parse_sites(args.check_login)
    except ValueError as exc:
        ap.error(str(exc))

    chromium_path = args.chromium_path.strip() or None
    report: dict[str, Any] = {"env": _env_info(), "checks": {}}
    all_ok = True

    if not args.as_json:
        env = report["env"]
        print("=== Phase 0 Linux VPS 环境信息 ===")
        print(
            f"OS={env['platform']}/{env['machine']}  Python={env['python']}  "
            f"libc={env['libc']}  docker={env['in_docker']}  euid={env['euid']}"
        )
        print(
            f"apparmor_userns={env['apparmor_restrict_unprivileged_userns']}  "
            f"cjk_sans={env['cjk_font_sans']}"
        )

    # 1. Sandboxed Chromium check
    sandbox_res = check_sandbox(chromium_path)
    report["checks"]["sandbox"] = sandbox_res
    if not sandbox_res.get("ok"):
        all_ok = False
    if not args.as_json:
        print("\n[1/2] Sandboxed Chromium (chromium_sandbox=True)")
        if sandbox_res.get("ok"):
            print(
                f"  PASS  version={sandbox_res['chromium_version']}  "
                f"elapsed={sandbox_res['elapsed_s']}s"
            )
        else:
            print(f"  FAIL  {sandbox_res.get('error')}")
            if sandbox_res.get("hint"):
                print(f"  HINT  {sandbox_res['hint']}")

    # 2. Fortune card / HTML render cold-start latency
    if sandbox_res.get("ok"):
        render_res = check_render_latency(args.runs, chromium_path)
        report["checks"]["render_latency"] = render_res
        if not render_res.get("ok"):
            all_ok = False
        if not args.as_json:
            print(f"\n[2/2] Fortune Card HTML 冷启动渲染（N={render_res['runs']}）")
            status_tag = "PASS" if render_res["ok"] else "FAIL"
            budget_note = "OK (<=8s)" if render_res["within_8s_budget"] else "SLOW (>8s 预算)"
            print(
                f"  {status_tag}  P50={render_res['p50_s']}s  P95={render_res['p95_s']}s  "
                f"runs={render_res['timings_s']}  png={render_res['png_bytes']}B  [{budget_note}]"
            )
    else:
        report["checks"]["render_latency"] = {"ok": False, "skipped": True, "reason": "sandbox check failed"}

    # 3. Optional Douyin aweme/detail check
    if args.douyin_url:
        if sandbox_res.get("ok"):
            dy_res = check_douyin(args.douyin_url, args.timeout, chromium_path)
            report["checks"]["douyin"] = dy_res
            if not dy_res.get("ok"):
                all_ok = False
            if not args.as_json:
                print("\n[Optional] Douyin aweme/detail (New Headless Chromium)")
                if dy_res.get("ok"):
                    d = dy_res["aweme_detail"]
                    print(
                        f"  PASS  aweme_id={d.get('aweme_id')}  author={d.get('author', '')}  "
                        f"elapsed={dy_res['elapsed_s']}s  desc={d.get('desc', '')!r}"
                    )
                else:
                    print(
                        f"  FAIL  hits={dy_res.get('detail_api_hits', 0)}  "
                        f"challenge={dy_res.get('challenge_detected')}  "
                        f"final_url={dy_res.get('final_url', '')}  error={dy_res.get('error', '')}"
                    )
        else:
            report["checks"]["douyin"] = {"ok": False, "skipped": True, "reason": "sandbox check failed"}

    # 4. Optional login page accessibility check
    if login_sites:
        report["checks"]["login_pages"] = {}
        for site in login_sites:
            if not sandbox_res.get("ok"):
                report["checks"]["login_pages"][site] = {"ok": False, "skipped": True, "reason": "sandbox check failed"}
                continue
            res = check_login_page(site, args.timeout, chromium_path)
            report["checks"]["login_pages"][site] = res
            if not res.get("ok"):
                all_ok = False
            if not args.as_json:
                print(f"\n[Optional] Login page check: {site}")
                print(
                    f"  {res['status_label']}  http={res.get('http_status')}  "
                    f"shot={res.get('screenshot_bytes', 0)}B  elapsed={res.get('elapsed_s')}s  "
                    f"challenge={res.get('soft_challenge', False)}  title={res.get('title', '')!r}"
                )
                if res.get("error"):
                    print(f"  ERROR {res['error']}")

    report["ok"] = all_ok
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"\n=== 结果：{'全部通过 (PASS)' if all_ok else '存在未通过项 (FAIL)'} ===")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
