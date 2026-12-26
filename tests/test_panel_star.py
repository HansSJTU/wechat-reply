"""Star invitations: isolated bot.db, no real gh calls."""
import json
import subprocess
import unittest
from unittest.mock import patch

from fake_http import request
from helpers import run_ui_js, temp_store
from panel import server
from panel.api import shared, star
from wxbot.core.store import Store


class PanelStarTest(unittest.TestCase):
    def setUp(self):
        self.root, self.st = temp_store(self)
        self.get_store = self.enterContext(patch.object(shared, "get_store", return_value=self.st))
        self.gh = self.enterContext(patch.object(star, "_gh", return_value=None))
        self.now = 1_800_000_000.0
        self.enterContext(patch.object(star.time, "time", side_effect=lambda: self.now))

    def add(self, n):
        for i in range(n):
            self.st.add(str(i % 2), "assistant", "reply")

    @staticmethod
    def account(login="demo", starred=False):
        return json.dumps({"data": {"viewer": {"login": login}, "repository": {"viewerHasStarred": starred}}}).encode()

    def post(self, stage, action=None, login=None):
        path = "/api/agent/star" + ("" if action else "/status")
        body = json.dumps(dict(stage=stage, action=action, login=login)).encode()
        code, raw, _ = request(server.Handler, "POST", path, body)
        self.assertEqual(code, 200, raw)
        return json.loads(raw)

    def test_counts_across_chats_refresh_and_persist_dismissals(self):
        self.add(9)
        self.st.add("x", "user", "incoming")
        for meta in ({"manual": True}, {"uncertain": True}, {"type": "emoji"},
                     {"paired": True, "type": "image"}, {"proactive": "reminder"}):
            self.st.add("x", "assistant", "skip", **meta)
        self.assertIsNone(star.invitation())
        self.assertEqual(self.post("sidebar"), {"mode": "hidden"})
        self.gh.assert_not_called()
        self.st.add("x", "assistant", "picture", type="image")
        with patch.object(server.chat_view, "chats", return_value=[]):
            code, raw, _ = request(server.Handler, "GET", "/api/chats")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["star"], {"stage": "sidebar", "replies": 10})
        self.assertEqual(self.post("sidebar", "dismiss")["result"], "dismissed")
        self.now += 5 * 86400
        self.add(89)
        self.assertIsNone(star.invitation())
        self.add(1)
        self.assertEqual(star.invitation(), {"stage": "overview", "replies": 100})
        self.assertEqual(self.post("sidebar", "dismiss")["result"], "hidden")
        self.add(12)
        self.assertEqual(star.invitation(), {"stage": "overview", "replies": 112})
        self.post("overview", "dismiss")
        self.add(40)
        reopened = Store(self.root + "/bot.db")
        self.addCleanup(reopened.db.close)
        self.get_store.return_value = reopened
        self.assertIsNone(star.invitation())
        self.gh.assert_not_called()

    def test_second_invitation_waits_five_days(self):
        self.add(140)
        self.assertEqual(star.invitation(), {"stage": "sidebar", "replies": 140})
        self.post("sidebar", "dismiss")
        self.now += 5 * 86400 - 1
        self.assertIsNone(star.invitation())
        self.now += 1
        self.assertEqual(star.invitation(), {"stage": "overview", "replies": 140})

    def test_unknown_decision_keeps_the_chat_list(self):
        self.add(140)
        for value in ("later", {}, {"closed_at": None}, [], 1):
            self.st.set_state(star._KEY, value)
            with patch.object(server.chat_view, "chats", return_value=[{"chat": "x"}]):
                code, raw, _ = request(server.Handler, "GET", "/api/chats")
            self.assertEqual((code, json.loads(raw)), (200, {"chats": [{"chat": "x"}], "star": None}), value)

    def test_first_open_over_100_and_already_starred(self):
        self.add(140)
        self.gh.return_value = self.account(starred=True)
        self.assertEqual(self.post("overview"), {"mode": "hidden"})
        self.assertEqual(self.post("sidebar"), {"mode": "starred"})
        self.assertIsNone(star.invitation())
        self.assertEqual(self.gh.call_count, 1)
        self.assertEqual(self.gh.call_args.args[0], "graphql")

    def test_web_unavailable_gh_and_click_suppresses_overview(self):
        self.add(10)
        for raw in (None, b"", b"not json", b'{"data":{"repository":null}}'):
            self.gh.return_value = raw
            self.assertEqual(self.post("sidebar"), {"mode": "web"})
        self.assertEqual(self.post("sidebar", "web"), {"result": "opened"})
        self.add(90)
        self.assertIsNone(star.invitation())
        self.assertEqual(self.gh.call_count, 4)

    def test_gh_status_only_reads_and_click_stars_fixed_repository(self):
        self.add(10)
        self.gh.side_effect = [self.account(), self.account(), b""]
        self.assertEqual(self.post("sidebar"), {"mode": "gh", "login": "demo"})
        self.assertEqual(self.gh.call_count, 1)
        self.assertEqual(self.post("sidebar", "star", "demo"), {"result": "starred"})
        self.gh.assert_called_with("-X", "PUT", "/user/starred/HansSJTU/wechat-reply", "--silent")
        self.add(110)
        self.assertIsNone(star.invitation())

    def test_failed_click_keeps_the_card_for_the_web_link(self):
        self.add(10)
        self.gh.side_effect = [self.account(), None]
        self.assertEqual(self.post("sidebar", "star", "demo"), {"result": "failed"})
        self.assertEqual(star.invitation()["stage"], "sidebar")
        self.assertEqual(self.post("sidebar", "web"), {"result": "opened"})
        self.assertIsNone(star.invitation())
        self.assertEqual(self.post("sidebar", "star", "demo"), {"result": "hidden"})
        self.assertEqual(self.gh.call_count, 2)

    def test_changed_login_or_invalid_request_never_runs_put(self):
        self.add(15)
        for data in ({}, {"stage": "sidebar", "action": "star"}, {"stage": "bad", "action": "web"}):
            code, _, _ = request(server.Handler, "POST", "/api/agent/star", json.dumps(data).encode())
            self.assertEqual(code, 400)
        self.assertEqual(request(server.Handler, "POST", "/api/agent/star", b"{}", host="example.org")[0], 403)
        self.gh.return_value = self.account("other")
        self.assertEqual(self.post("sidebar", "star", "demo"), {"result": "failed"})
        self.assertEqual(self.gh.call_count, 1)
        self.assertEqual(self.gh.call_args.args[0], "graphql")

    def test_card_states_and_async_refresh(self):
        run_ui_js(self, r"""
const node = () => ({
  dataset: {}, count: {textContent: ""}, html: "", firstElementChild: null,
  set innerHTML(v) { this.html = v; this.firstElementChild = {}; },
  replaceChildren() { this.html = ""; this.firstElementChild = null; },
  querySelector(sel) { return sel === ".star-count" ? this.count : null; }
});
const side = node(), ov = node();
let overviewOpen = false, checks = 0, clicks = 0, finishLookup;
document.querySelector = sel => sel === "#starSidebar" ? side : sel === "#starOverview" && overviewOpen ? ov : null;
const offer = n => ({stage: n < 100 ? "sidebar" : "overview", replies:n});
let alerts = [];
toast = t => alerts.push(t);
api = async (url, body) => {
  if (url.endsWith("/status")) {
    checks++;
    if (checks === 1) return new Promise(resolve => finishLookup = resolve);
    return {mode:"gh",login:"demo"};
  }
  clicks++;
  if (clicks === 2) { must(body.action === "web" && body.stage === "overview", "wrong web click"); return {result:"opened"}; }
  must(body.action === "star" && body.login === "demo" && body.stage === "overview", "wrong click");
  return {result:"failed"};
};
(async () => {
  const web = starInviteHtml({...offer(10), account:{mode:"web"}});
  must(web.includes("去 GitHub 点星") && web.includes("github.com/HansSJTU/wechat-reply")
    && web.includes("actOnStar('web')") && !web.includes("不再提示"), "sidebar web");
  const gh = starInviteHtml({...offer(10), account:{mode:"gh",login:"<demo>"}});
  must(gh.includes("一键 Star") && gh.includes("@&lt;demo&gt;") && !gh.includes("不再提示"), "sidebar gh");
  syncStarInvite(offer(10));
  syncStarInvite(offer(99));
  must(checks === 1 && !side.html, "rendered before lookup or repeated gh");
  syncStarInvite(offer(100));
  finishLookup({mode:"web"});
  await new Promise(r => setImmediate(r));
  must(checks === 1 && !side.html, "late status brought back the old milestone");
  overviewOpen = true;
  await renderStarInvite();
  must(ov.html.includes("100") && ov.html.includes("不再提示") && ov.html.includes("一键 Star"), "overview");
  const original = ov.firstElementChild;
  syncStarInvite(offer(107));
  must(ov.count.textContent === "107" && ov.firstElementChild === original && checks === 2, "live count");
  await Promise.all([actOnStar("star"), actOnStar("star")]);
  syncStarInvite(offer(110));
  must(clicks === 1 && !alerts.length && !side.html, "double click");
  must(ov.html.includes("一键点星暂时不可用") && ov.html.includes("去 GitHub 点星") && !ov.html.includes("@demo"), "failed star has no link");
  await actOnStar("web");
  syncStarInvite(offer(111));
  must(clicks === 2 && !ov.html && !side.html, "card revived");
})().catch(err => { console.error(err); process.exitCode = 1; });
""")


class GitHubCliTest(unittest.TestCase):
    def test_no_cli_or_timeout(self):
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("gh", 5), subprocess.CalledProcessError(1, "gh")):
            with patch.object(subprocess, "run", side_effect=error) as run:
                self.assertEqual(star._account(), {"mode": "web"})
                self.assertEqual(run.call_args.args[0][:4], ["gh", "api", "--hostname", "github.com"])
                self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
