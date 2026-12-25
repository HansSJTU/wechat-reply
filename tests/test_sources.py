"""系统插件 (panel/api/sources.py, wxbot/readers/sites.py): per-site switches, cookies in keys.toml, masking, read health, login checks."""
import json
import os
import stat
import unittest
from unittest.mock import patch

from helpers import isolate_keys, run_ui_js, temp_store

from ai import keys
from panel.api import config as config_api
from panel.api import credentials, shared, sources
from wxbot.core.paths import ROOT
from wxbot.features import links
from wxbot.infra import net, runtime
from wxbot.media import videos
from wxbot.readers import bili, sites, web, zhihu

ZC0 = '2|1:0|10:1700000000|4:z_c0|92:Mi4xQUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=|abcdef0123'  # base64 with `=`


class TestSources(unittest.TestCase):
    def test_mask_never_shows_a_value(self):
        for val in ("abcDEF123==", "sk-secret-value"):
            self.assertEqual(sources._mask(val), f"{len(val)} 字符", val)

    def setUp(self):
        auth_envs = [keys.NAMES[k] for s in sources.all_sources().values() for k in s.auth.keys]
        self.root, self.keys_file = isolate_keys(self, *auth_envs, "OPENAI_API_KEY",
                                                 initial='# my keys\nopenai_api_key = "sk-x"  # keep me\n')
        _, self.st = temp_store(self)
        runtime.set_store(self.st)
        self.addCleanup(runtime.set_store, None)
        with open(os.path.join(self.root, "config.toml"), "w", encoding="utf-8") as f:
            f.write("[links.zhihu]\nenabled = true\n")

    def save(self, **body):
        with patch("panel.api.shared.chat_name_map", return_value={}), \
             patch.object(shared, "get_store", return_value=self.st):
            return credentials.save_secret(body, root=self.root)

    def test_switch_follows_where_a_link_leads(self):
        self.assertEqual(sites.for_url("https://www.xiaohongshu.com/explore/abc").id, "xhs")
        self.assertIsNone(sites.for_url("https://t.cn/abc"))  # Sina's general shortener: no source of its own
        self.assertEqual(sites.for_url("https://b23.tv/abc").id, "bili")  # B站's own
        self.assertIn("哔哩哔哩", sites.blocked("https://b23.tv/abc", {"links": {"bili": {"enabled": False}}}))
        off = {"links": {"zhihu": {"enabled": False}, "weibo": {"enabled": False}}}
        self.assertIn("知乎", sites.blocked("https://www.zhihu.com/question/1", off))
        self.assertEqual(sites.blocked("https://t.cn/abc", off), "")
        self.assertFalse(sources.get("video").enabled({"video": {"enabled": False}}))
        self.assertFalse(sources.get("finder").enabled({"links": {"finder": {"enabled": False}}}))
        self.assertTrue(sources.get("video").enabled({"links": {"finder": {"enabled": False}}}))
        with patch.object(links, "_platform_fetch", side_effect=AssertionError), \
             patch.object(web, "get_page", side_effect=AssertionError):
            self.assertIn("已在「媒体与内容」里关闭", links.fetch("https://www.zhihu.com/question/42", off)["error"])
        # a t.cn link that lands on 知乎 is stopped there, and nothing is cached or blamed on 微博
        with patch.object(net, "resolve_url", return_value="https://www.zhihu.com/question/7"), \
             patch.object(links, "_platform_fetch", side_effect=AssertionError):
            self.assertIn("知乎", links.fetch("https://t.cn/xyz", off)["error"])
        self.assertIsNone(links._pages.get("https://t.cn/xyz", 3600))
        self.assertIsNone(self.st.get_state(runtime.HEALTH_KEY + "weibo"))
        # a page read before its site was switched off is not served from the cache afterwards
        with patch.object(net, "resolve_url", return_value="https://www.zhihu.com/question/9"), \
             patch.object(links, "_platform_fetch", return_value={
                 "url": "https://www.zhihu.com/question/9", "title": "t", "text": "答案", "description": ""}):
            self.assertEqual(links.fetch("https://t.cn/cached", {})["text"], "答案")
        self.assertIn("知乎", links.fetch("https://t.cn/cached", off)["error"])
        self.assertEqual(links.fetch("https://t.cn/cached", {})["text"], "答案")  # still cached for when it's back on
        # a failure after the redirect counts for the site it landed on
        with patch.object(net, "resolve_url", return_value="https://www.zhihu.com/question/8"), \
             patch.object(links, "_platform_fetch", side_effect=RuntimeError("知乎触发访问限制")):
            links.fetch("https://t.cn/abc8", {})
        self.assertIn("访问限制", self.st.get_state(runtime.HEALTH_KEY + "zhihu")["error"])
        self.assertIsNone(self.st.get_state(runtime.HEALTH_KEY + "weibo"))

    def test_set_value_keeps_the_file_and_is_read_without_restart(self):
        keys.set_value("zhihu_cookie", "z_c0=abc")
        self.assertEqual(keys.get("zhihu_cookie"), "z_c0=abc")
        raw = open(self.keys_file, encoding="utf-8").read()
        self.assertIn("# my keys", raw)
        self.assertIn("keep me", raw)
        self.assertEqual(stat.S_IMODE(os.stat(self.keys_file).st_mode), 0o600)
        keys.set_value("zhihu_cookie", "")
        self.assertEqual((keys.get("zhihu_cookie"), keys.get("openai_api_key")), ("", "sk-x"))

    def test_panel_save_secret_rejects_qr_sites_and_accepts_zhihu_and_provider_keys(self):
        # Bilibili, Weibo & Douyin stay QR-only: save_secret refuses both save and remove
        for key in ("bilibili_cookie", "bilibili_refresh_token", "weibo_cookie", "douyin_cookie"):
            with self.assertRaisesRegex(ValueError, "扫码登录"):
                self.save(key=key, value="SESSDATA=secret123")
            with self.assertRaisesRegex(ValueError, "扫码登录"):
                self.save(key=key, remove=True)
        with self.assertRaisesRegex(ValueError, "未知的密钥"):
            self.save(key="unknown_secret_key", value="x")

        # Zhihu is the manual-paste exception: accepts full cookie or bare z_c0, cleans Cookie: prefix, clears errors
        zh = sources.get("zhihu")
        runtime.record(zh.id, "知乎触发访问限制")
        self.st.set_state(sources.CHECK_KEY + "zhihu", {"ok": False, "detail": "登录已失效", "at": 100})
        res_zh = self.save(key="zhihu_cookie", value=f"  Cookie: z_c0={ZC0}\n")
        self.assertEqual(keys.get("zhihu_cookie"), f"z_c0={ZC0}")
        self.assertNotIn("Mi4x", json.dumps(res_zh, ensure_ascii=False))
        self.assertIsNone(self.st.get_state(sources.CHECK_KEY + "zhihu"))
        self.assertFalse(sources.descriptor(zh, {}, self.st)["attention"])
        # Bare z_c0 value is stored and wrapped by zhihu._user_cookie()
        self.save(key="zhihu_cookie", value=ZC0)
        self.assertEqual(keys.get("zhihu_cookie"), ZC0)
        self.assertEqual(zhihu._user_cookie(), f"z_c0={ZC0}")
        with self.assertRaisesRegex(ValueError, "没有可保存"):
            self.save(key="zhihu_cookie", value="Cookie:   ")
        with patch.dict(os.environ, {"ZHIHU_COOKIE": "z_c0=from_env"}), self.assertRaisesRegex(ValueError, "环境变量"):
            self.save(key="zhihu_cookie", value="z_c0=other")
        self.save(key="zhihu_cookie", remove=True)
        self.assertEqual(keys.get("zhihu_cookie"), "")

        res = self.save(key="openai_api_key", value="  sk-new-secret  ")
        self.assertEqual(keys.get("openai_api_key"), "sk-new-secret")
        self.assertNotIn("sk-new-secret", repr(res))
        with self.assertRaisesRegex(ValueError, "没有可保存"):
            self.save(key="openai_api_key", value="   ")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-env"}), self.assertRaisesRegex(ValueError, "环境变量"):
            self.save(key="openai_api_key", value="sk-other")
        self.save(key="openai_api_key", remove=True)
        self.assertEqual(keys.get("openai_api_key"), "")

    def test_attention_goes_by_the_newest_signal(self):
        zh = sources.get("zhihu")
        att = lambda: sources.descriptor(zh, {}, self.st)["attention"]  # noqa: E731
        with patch("panel.api.sources.time.time", return_value=100):
            runtime.record(zh.id, "知乎触发访问限制")
        self.assertTrue(att())                                   # needs a cookie, latest read failed
        with patch("panel.api.sources.time.time", return_value=200), \
             patch.object(zh.auth, "check", return_value={"ok": True, "detail": "已登录"}):
            sources.check(zh, self.st)
        self.assertFalse(att())                                  # a new cookie that logs in clears it
        with patch("panel.api.sources.time.time", return_value=300), \
             patch.object(zh.auth, "check", side_effect=TimeoutError("slow")):
            self.assertIn("TimeoutError", sources.check(zh, self.st)["detail"])
        self.assertTrue(att())
        with patch("panel.api.sources.time.time", return_value=400):
            runtime.record(zh.id)
        self.assertFalse(att())                                  # ... and so does a later good read
        self.assertFalse(sources.descriptor(zh, {"links": {"zhihu": {"enabled": False}}}, self.st)["attention"])

    def test_bili_expired_cookie_and_ark_failures_are_recorded(self):
        res = {"url": "https://www.bilibili.com/video/BV1", "title": "t", "text": "", "description": "d",
               "bili": {"kind": "video", "need_login_subtitle": True, "has_cookie": True, "has_subtitles": False}}
        with patch.object(links, "_platform_fetch", return_value=res):
            links.fetch("https://www.bilibili.com/video/BV1", {})
        self.assertIn("B站登录已失效", self.st.get_state(runtime.HEALTH_KEY + "bili")["error"])
        self.assertEqual(bili.cookie_error({"bili": {**res["bili"], "has_cookie": False}}), "")

        @runtime.tracking("video")
        def ark():
            raise RuntimeError("Ark HTTP 401")
        with self.assertRaises(RuntimeError):
            ark()
        self.assertIn("401", self.st.get_state(runtime.HEALTH_KEY + "video")["error"])
        self.assertTrue(sources.descriptor(sources.get("video"), {}, self.st)["attention"])  # the Ark key is its

        @runtime.tracking("video")
        def openrouter_broke():  # out of credit: the 视频理解 source asks for the user too
            raise RuntimeError("OpenRouter HTTP 402: This request requires at least $1.00 in balance for video.")
        with self.assertRaises(RuntimeError):
            openrouter_broke()
        self.assertTrue(sources.descriptor(sources.get("video"), {}, self.st)["attention"])

    def test_each_plugin_shows_its_own_settings(self):
        from wxbot.core.config import load_config
        cfg = load_config(os.path.join(ROOT, "config.toml"))
        keys_of = {sid: sources.setting_keys(src, cfg) for sid, src in sources.all_sources().items()}
        self.assertEqual(keys_of["finder"], ["enabled"])  # [links.finder]
        self.assertEqual(keys_of["video"][:2], ["enabled", "chat_videos"])  # a chat's own videos: 视频理解, not 视频号
        self.assertEqual(keys_of["douyin"][:3], ["enabled", "video", "images"])
        self.assertCountEqual(keys_of["video"], cfg["video"])
        self.assertCountEqual(keys_of["files"], cfg["files"])
        # [links]' own settings are the 链接解析 card's; each site's table is its own card, all of it
        self.assertCountEqual(keys_of["web"], [k for k, v in cfg["links"].items() if not isinstance(v, dict)])
        for site, tbl in cfg["links"].items():
            if isinstance(tbl, dict):
                self.assertEqual(sources.get(site).section, f"links.{site}")
                self.assertCountEqual(keys_of[site], tbl, site)

    def test_a_settings_condition_names_a_setting_of_that_table(self):
        # a label's `when` ("show this while <path> is …") must point at a real setting, else the panel hides or
        # shows the row by a key nobody writes (it once read links.zhihu_.images)
        from wxbot.core.config import load_config
        cfg = load_config(os.path.join(ROOT, "config.toml"))
        for src in sources.all_sources().values():
            for key, meta in src.labels.items():
                for path in (meta.get("when") or {}):
                    table, _, name = path.rpartition(".")
                    self.assertEqual(table, src.section, f"{src.id}.{key}: {path}")
                    self.assertIn(name, src.table(cfg), f"{src.id}.{key}: {path}")

    def test_readers_table_covers_every_site_source(self):
        # every links source with hosts (other than inline 公众号 `mp`) has a site reader in sites.readers()
        expected = {s.id for s in sources.all_sources().values() if s.section.startswith("links.") and s.hosts and s.id != "mp"}
        self.assertEqual({r.id for r in sites.readers()}, expected)
        seen_appids = set()
        for r in sites.readers():
            src = sources.get(r.id)
            self.assertIs(src.reader, r)
            self.assertEqual(src.hosts, r.hosts)
            self.assertTrue(r.hosts and r.ua)
            self.assertTrue(hasattr(r.mod, "fetch") or hasattr(r.mod, "extract"), r.id)
            for h in (*r.hosts, *r.short_hosts):
                self.assertIs(sites.reader_for_host(h), r, h)
            if r.post:
                self.assertTrue(r.waits, r.id)
                for attr in ("needs_image_summary", "summarize_images", "body_length", "SHORT_CAPTION", "media_keys"):
                    self.assertTrue(hasattr(r.mod, attr), f"{r.id}.{attr}")
            if r.weapp:
                for aid in r.weapp.appids:
                    self.assertNotIn(aid, seen_appids)
                    seen_appids.add(aid)
        # general shortener t.cn routes to weibo's reader (UA, short-link resolve) without belonging to 微博 in for_url
        self.assertEqual(sites.reader_for_host("t.cn").id, "weibo")

    def test_finder_switch_leaves_other_videos_alone(self):
        from wxbot.readers import channels
        finder = {"object_id": "1", "nonce_id": "2"}
        self.assertIsNone(channels.describe(object(), "c", 1, finder, {"links": {"finder": {"enabled": False}}}, None))
        with patch.object(videos, "_in_background", return_value="started"):
            self.assertEqual(channels.describe(object(), "c", 1, finder, {}, None), "started")
            video = {"cdn_url": "https://cdn.example/v", "aes_key": "k"}  # chat videos don't ask the 视频号 switch
            self.assertEqual(videos.describe_video(object(), "c", 1, video, {"links": {"finder": {"enabled": False}}}, None),
                             "started")

    def test_sources_view_renders(self):
        keys.set_value("zhihu_cookie", f"z_c0={ZC0}")
        runtime.record("zhihu", "知乎触发访问限制")
        bili.save_session("SESSDATA=bili_secret; bili_jct=bili_jct_secret", "bili_rt_SECRET")
        keys.set_value("openrouter_api_key", "sk-or-SECRET-1234")
        with patch("panel.api.shared.chat_name_map", return_value={}), \
             patch.object(shared, "get_store", return_value=self.st):
            cfg = config_api.config_view(root=ROOT)
        cfg_dump = json.dumps(cfg, ensure_ascii=False)
        for secret in ("bili_rt_SECRET", "bilibili_refresh_token", "bili_secret"):
            self.assertNotIn(secret, cfg_dump)
        run_ui_js(self, f"""
state.config = {cfg_dump};
const list = viewSystemMedia(state.config);
for (const want of ["图片与表情包", "小红书", "抖音", "豆瓣", "今日头条", "腾讯新闻", "视频号", "视频理解", "链接解析", "文件",
                    'data-sub="source:files"', 'data-sub="source:zhihu"', "需要处理"])
  must(list.includes(want), "media list: missing " + want);
const page = id => {{ state.sub = `source:${{id}}`; _folds.clear(); const h = viewSystemMedia(state.config);
  return h + [..._folds.values()].map(f => f.body).join(""); }};
const out = ["xhs", "douyin", "douban", "toutiao", "tencent", "finder", "video", "web", "files", "zhihu", "bili", "weibo"].map(page).join("");
for (const want of ["links.xhs.video", "links.douban.topic_replies", "links.toutiao.images", "links.tencent.images",
                    "video.chat_videos", 'data-path="video.summary_prompt"', "links.max_chars",
                    "files.summary", "files.kinds", "检测登录", "账号登录", "重新扫码", "扫码登录", "退出登录",
                    "ios-switch", "高级设置", "视频时长上限", '<span class="unit">MB</span>'])
  must(out.includes(want), "missing " + want);
must(!/undefined|NaN/.test(out) && !/data-path="links\\.xhs_enabled"/.test(out), "bad render or duplicate switch");
const dyPage = page("douyin");
must(dyPage.includes("links.douyin.video") && dyPage.includes("links.douyin.images"), "douyin page missing media switches");
// Bilibili, Weibo and Douyin stay QR-only (no paste inputs or secrets); Zhihu offers window QR + manual z_c0 fallback
const qrPages = ["bili", "weibo", "douyin"].map(page).join("");
for (const bad of ['data-key="bilibili_cookie"', 'data-key="weibo_cookie"', 'data-key="douyin_cookie"', 'class="set-row secret"',
                   "bilibili_refresh_token", "bili_rt_SECRET", "bili_secret"])
  must(!qrPages.includes(bad), "unexpected paste/secret in QR-only pages: " + bad);
must(!out.includes("Mi4x"), "secret leaked into source pages");
const zhPage = page("zhihu");
for (const want of ["startSourceQr('zhihu')", "重新扫码", "手动粘贴 Cookie（备用）", 'data-key="zhihu_cookie"',
                    "saveSecret(this)", "checkSource('zhihu', this)", "logoutSource('zhihu', this)"])
  must(zhPage.includes(want), "zhihu page missing " + want);
// Window QR (weibo) renders without inline <img>; inline SVG QR (bili) renders <img> + relogin todo
state.sub = "source:weibo";
for (const [st, want] of [["loading", "正在打开微博登录窗口"], ["error", "重新打开"]]) {{
  Object.assign(_sourceQr, {{ open: true, source: "weibo", mode: "window", state: st, image: "", detail: "" }});
  const qh = viewSystemMedia(state.config);
  must(qh.includes(want) && !qh.includes('<img class="qr-img"'), "weibo window QR " + st);
}}
stopSourceQr(false, {{ notify: false }});
// Env-provided credentials hide paste field and disable QR + 退出登录
const zhSrc = state.config.sources.find(s => s.id === "zhihu");
zhSrc.auth = {{ ...zhSrc.auth, set: true, env: true }};
const zhEnv = page("zhihu");
must(zhEnv.includes("环境变量") && !zhEnv.includes('data-key="zhihu_cookie"')
     && zhEnv.includes(`startSourceQr('zhihu')" disabled`) && zhEnv.includes(`logoutSource('zhihu', this)" disabled`), "zhihu env");
zhSrc.auth = {{ ...zhSrc.auth, env: false }};
const biliSrc = state.config.sources.find(s => s.id === "bili");
biliSrc.last_check = {{ ok: true, detail: "已登录：测试UP主", at: 1700000000 }};
biliSrc.relogin = "需要重新扫码登录（B站登录已失效）";
biliSrc.attention = true;
state.sub = "source:bili";
const biliRelogin = viewSystemMedia(state.config);
must(biliRelogin.includes("已登录：测试UP主") && biliRelogin.includes("需要重新扫码登录"), "bili card");
must(setupTodo().some(t => t.detail.includes("需要重新扫码登录")), "overview missing bili relogin todo");
const imgUri = "data:image/svg+xml;charset=utf-8,%3Csvg%3E%3C/svg%3E";
for (const [st, want] of [["waiting", "等待扫码"], ["expired", "重新生成"]]) {{
  Object.assign(_sourceQr, {{ open: true, source: "bili", state: st, image: imgUri, detail: "" }});
  const qh = viewSystemMedia(state.config);
  must(qh.includes(want) && qh.includes(imgUri.slice(0, 20)), "bili QR " + st);
}}
stopSourceQr();
delete biliSrc.relogin;
biliSrc.attention = false;
state.sub = null;
// Models & provider sub-pages
const mv = viewSystemModels(state.config);
for (const want of ["主力模型", "专用模型", "按用途单独指定", "正在使用的供应商", 'data-sub="role:reply"',
                    'data-sub="role:video"'])
  must(mv.includes(want), "模型: missing " + want);
must(!mv.includes("SECRET") && !/undefined|NaN/.test(mv), "模型: secret or undefined");
// providers the shipped config uses are listed up front, the rest (whichever they are) in the 其他可用供应商 fold
const provs = state.config.models.providers;
const usedIds = provs.filter(p => p.used_by.length).map(p => p.id);
must(usedIds.length && usedIds.length < provs.length, "模型: expected used and idle providers");
_folds.clear(); viewSystemModels(state.config);
const idleFold = [..._folds.values()].map(f => f.body).join("");
for (const p of provs)
  must((usedIds.includes(p.id) ? mv : idleFold).includes(`data-sub="provider:${{p.id}}"`), "模型: provider row " + p.id);
state.sub = "role:video";
const rVideo = viewSystemModels(state.config);
must(rVideo.includes("models.video.use") && rVideo.includes("models.video.thinking") && !rVideo.includes("跟随主力模型"), "role:video");
state.sub = "role:vision";
must(viewSystemModels(state.config).includes("跟随主力模型"), "role:vision");
state.sub = "provider:openrouter";
_folds.clear();
const pv = viewSystemModels(state.config) + [..._folds.values()].map(f => f.body).join("");
must(pv.includes("providers.openrouter.base_url") && pv.includes('data-key="openrouter_api_key"') && !pv.includes("SECRET"), "provider:openrouter");
// 高级… group is a drill-in row, not an inline <details>
state.sub = null; _folds.clear();
const chatPg = viewSysPage("chat");
must(chatPg.includes('data-fold="chat|高级回复策略"') && !chatPg.includes("<details"), "高级回复策略 drill-in");
state.fold = "chat|高级回复策略";
const foldPg = foldPane(chatPg, "对话与人设");
must(foldPg.includes('onclick="closeFold()"') && foldPg.includes('subnav-title">高级回复策略') && !foldPg.includes('data-fold='), "foldPane");
state.fold = null;
for (const [name, html] of [["chat", viewSysPage("chat")], ["group", viewSysPage("group")],
                            ["memory", viewSysPage("memory")], ["proactive", viewSysPage("proactive")], ["red_packet", viewSysPage("red_packet")], ["plugins", viewSystemPlugins(state.config)],
                            ["storage", viewSystemStorage(state.config)]])
  must(!/undefined|NaN/.test(html) && !html.includes('data-path="models.'), name + " bad render");
// Overview shows fetch error instead of "一切就绪", system nav renders, goKey doesn't loop on cancel
const fakeBody = {{ innerHTML: "", classList: {{ toggle() {{}} }} }};
const fakeHdr = {{ innerHTML: "" }};
document.querySelector = s => s === "#body" ? fakeBody : s === "#hdr" ? fakeHdr : null;
const goodCfg = state.config;
state.config = {{ fetchError: "HTTP 502" }};
Object.assign(state, {{ view: "system", sysTab: "overview", sub: null }});
renderOverview();
must(fakeBody.innerHTML.includes("读取失败") && !fakeBody.innerHTML.includes("一切就绪"), "overview fetchError");
state.config = goodCfg;
renderSystemTab();
must(fakeBody.innerHTML.includes("运行状态") && SYS_VIEWS.stickers().includes('id="stkCatalog"') && SYS_VIEWS.stats().includes('id="statsPane"'), "system panes");
(async () => {{
  let confirms = 0;
  confirmLeaveDirty = () => {{ confirms++; return false; }};
  state.view = "chat";
  await goKey("openai");
  must(confirms === 1, "goKey looped on cancel: " + confirms);
}})().catch(e => {{ console.error(e); process.exit(1); }});
""")


if __name__ == "__main__":
    unittest.main()
