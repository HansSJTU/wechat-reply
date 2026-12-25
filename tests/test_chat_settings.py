"""What a chat may change about its own pushes by asking: the stocks watched (manage_watchlist) and the place the
weather alerts are for (set_weather_place)."""
import dataclasses
import datetime
import os
import tomllib
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from helpers import close_panel_store, temp_store

from panel.api import config as config_api
from panel.api import reminders as reminders_api
from wxbot import features
from wxbot.app.scheduler import _DryRunStore
from wxbot.core.config import resolve_chat_profiles
from wxbot.features import maps, market, weather
from wxbot.features.maps import MapError

CHAT = "g1@chatroom"
QUOTES = {"sh600519": ("贵州茅台", 1500.0), "usNVDA": ("英伟达", 140.0), "hk00700": ("腾讯控股", 350.0)}


def _quotes(symbols):
    return {s: {"name": QUOTES[s][0], "price": QUOTES[s][1], "change_pct": 1.2, "prev_close": 1.0} for s in symbols if s in QUOTES}


class _Case(unittest.TestCase):
    def setUp(self):
        self.dir, self.store = temp_store(self)
        for p in (patch("ai.keys.get", return_value="k"), patch.object(market, "fetch_quotes", side_effect=_quotes)):
            p.start()
            self.addCleanup(p.stop)

    def ctx(self, plugins, **kw):
        prof = {"proactive": True, "plugins": plugins, **kw.pop("profile", {})}
        cfg = {"chat_profiles": {CHAT: prof}, "amap": {"enabled": True}, "google_maps": {"enabled": True}}
        return features.TurnContext(**{**dict(cfg=cfg, lcfg={}, chat=CHAT, profiles=resolve_chat_profiles(cfg), history=[],
                                              is_group=True, store=self.store), **kw})

    def turn(self, fid, ctx):
        return features.reply_feature(fid).prepare_turn(ctx)


class TestOffered(_Case):
    def test_offered_only_where_the_push_is_on_and_somebody_asks(self):
        for fid, plugin in (("watchlist", "market"), ("weather_place", "weather"), ("watch_page", "watch")):
            on = self.ctx({plugin: True})
            self.assertEqual(len(self.turn(fid, on).specs), 1, fid)
            cut_in = dataclasses.replace(on, addressed=False, unprompted=True)
            self.assertEqual(len(self.turn(fid, dataclasses.replace(cut_in, to_bot=True)).specs), 1)
            for ctx in (cut_in, dataclasses.replace(on, dry_run=True), self.ctx({}), self.ctx({plugin: False}),
                        self.ctx({plugin: True}, profile={"proactive": False})):
                self.assertEqual(self.turn(fid, ctx), features.TurnContribution(), fid)


class TestWatchlist(_Case):
    def call(self, ctx, action, symbol, **rules):
        return self.turn("watchlist", ctx).handlers["manage_watchlist"](action=action, symbol=symbol, **rules)

    def specs(self, ctx):
        return {s["symbol"]: {k: v for k, v in s["params"].items() if k != "armed"}
                for s in market._chat_watch_specs(self.store, CHAT)}

    def test_add_change_and_remove(self):
        ctx = self.ctx({"market": True})
        self.assertIn("还没加", market.PLUGIN.lacks(ctx.cfg, self.store, CHAT, ctx.profiles))
        res = self.call(ctx, "set", "600519", change_pct=5, target_above=1700)
        self.assertEqual((res["name"], res["symbol"], res["rule"]), ("贵州茅台", "sh600519", "涨跌 5%，涨到 1700"))
        self.assertEqual(market.PLUGIN.lacks(ctx.cfg, self.store, CHAT, ctx.profiles), "")
        self.assertIn("贵州茅台（sh600519）：涨跌 5%，涨到 1700", self.turn("watchlist", ctx).context)
        # null keeps a rule, 0 takes it away
        self.call(ctx, "set", "sh600519", target_above=0, target_below=1200)
        self.assertEqual(self.specs(ctx), {"sh600519": {"change_pct": 5.0, "target_below": 1200.0}})
        self.assertEqual(self.call(ctx, "remove", "600519.SS")["removed"], "贵州茅台")
        self.assertEqual(self.specs(ctx), {})
        self.assertFalse(self.call(ctx, "remove", "600519")["ok"])

    def test_a_price_alone_is_the_only_alert(self):
        ctx = self.ctx({"market": True})
        self.assertIn("个股 4%，指数、期货、汇率 2%", self.turn("watchlist", ctx).context)  # before the first one too
        mcfg = {"default_change_pct": 4.0, "index_change_pct": 2.0}
        def alerts(price, pct):
            spec = market._chat_watch_specs(self.store, CHAT)[0]
            return [e["payload"]["trigger"] for e in market.evaluate_quote(
                CHAT, spec, {"name": "x", "price": price, "prev_close": 1, "change_pct": pct}, mcfg, "2026-12-24")]
        self.assertEqual(self.call(ctx, "set", "NVDA", target_below=100)["rule"], "跌到 100")
        self.assertEqual(alerts(120, -9.0), [])
        self.assertEqual(len(alerts(99, -9.0)), 1)
        self.assertEqual(self.call(ctx, "set", "NVDA", target_below=0)["rule"], "涨跌 4%（默认幅度）")
        self.assertEqual(len(alerts(120, -9.0)), 1)
        # already watched by the default move: a price comes on top of it, unless the move is taken away
        self.assertEqual(self.call(ctx, "set", "NVDA", target_below=100)["rule"], "涨跌 4%，跌到 100")
        self.assertEqual(self.call(ctx, "set", "NVDA", change_pct=0)["rule"], "跌到 100")
        self.assertIn("个股 4%，指数、期货、汇率 2%", self.turn("watchlist", ctx).context)  # what to set to have both

    def test_a_code_without_a_quote_and_bad_numbers_change_nothing(self):
        ctx = self.ctx({"market": True})
        self.assertIn("查不到", self.call(ctx, "set", "sz999999")["error"])
        for bad in ({"change_pct": -1}, {"change_pct": 500}, {"target_above": float("nan")}, {"target_below": float("inf")}):
            self.assertFalse(self.call(ctx, "set", "NVDA", **bad)["ok"], bad)
        self.assertFalse(self.call(ctx, "set", " ")["ok"])
        with patch.object(market, "WATCH_MAX", 1):
            self.assertTrue(self.call(ctx, "set", "NVDA")["ok"])
            self.assertIn("最多", self.call(ctx, "set", "hk00700")["error"])
            self.assertTrue(self.call(ctx, "set", "NVDA", change_pct=8)["ok"])
        self.assertEqual(self.specs(ctx), {"usNVDA": {"change_pct": 8.0}})

    def test_the_upper_price_stays_above_the_lower_one(self):
        ctx = self.ctx({"market": True})
        self.assertIn("没有改", self.call(ctx, "set", "NVDA", target_above=100, target_below=120)["error"])
        self.assertTrue(self.call(ctx, "set", "NVDA", target_above=160)["ok"])
        self.assertFalse(self.call(ctx, "set", "NVDA", target_below=170)["ok"])  # against the one already set
        self.assertTrue(self.call(ctx, "set", "NVDA", target_above=0, target_below=170)["ok"])
        self.assertEqual(self.specs(ctx), {"usNVDA": {"target_below": 170.0}})

    def test_the_panel_takes_the_same_numbers_as_the_chat(self):
        save = lambda **params: market.PLUGIN.normalize_watch_item("NVDA", "英伟达", params)[2]
        for bad, why in (({"change_pct": -5}, "涨跌幅"), ({"change_pct": 101}, "涨跌幅"), ({"target_above": float("nan")}, "涨破价"),
                         ({"target_below": "一百"}, "跌破价"), ({"target_above": 100, "target_below": 120}, "上面的价")):
            with self.assertRaisesRegex(ValueError, why):
                save(**bad)
        self.assertEqual(save(change_pct=0), {})
        self.assertEqual({k: v for k, v in save(change_pct=3, target_above="160").items() if k != "armed"},
                         {"change_pct": 3.0, "target_above": 160.0})

    def test_the_panel_and_the_chat_change_the_same_list(self):
        ctx = self.ctx({"market": True})
        db = os.path.join(self.dir, "bot.db")
        panel = lambda **b: reminders_api.mutate_watch({"chat": CHAT, "watcher": "market", **b}, db_path=db)
        rows = lambda: [(i["item_key"], i["enabled"]) for i in self.store.list_watch_items(CHAT, "market")]
        self.addCleanup(close_panel_store)
        wid = panel(action="upsert", item_key="NVDA", label="英伟达", params={"change_pct": 6})["id"]
        self.assertIn("英伟达（usNVDA）：涨跌 6%", self.turn("watchlist", ctx).context)
        self.call(ctx, "set", "NVDA", change_pct=8)
        self.assertEqual(self.specs(ctx), {"usNVDA": {"change_pct": 8.0}})
        panel(action="upsert", item_key="usNVDA", label="英伟达", params={"change_pct": 3}, enabled=False)  # 编辑
        self.assertEqual((rows(), self.specs(ctx)), ([("usNVDA", False)], {}))
        self.assertFalse(self.call(ctx, "remove", "NVDA")["ok"])  # switched off in the panel: not watched, and it stays there
        panel(action="toggle", id=wid, enabled=True)
        self.assertEqual(self.specs(ctx), {"usNVDA": {"change_pct": 3}})
        self.assertTrue(self.call(ctx, "remove", "NVDA")["ok"])
        self.assertEqual(rows(), [])  # gone from the panel's table too, not a switched-off row in it
        self.call(ctx, "set", "hk00700")
        self.assertTrue(panel(action="delete", id=self.store.list_watch_items(CHAT, "market")[0]["id"])["ok"])
        self.assertEqual(self.specs(ctx), {})


class TestWeatherPlace(_Case):
    HOME = {"name": "北京", "lat": 39.9, "lon": 116.4}

    def move(self, ctx, place, region, lat, lon, in_china=True):
        return self.turn("weather_place", ctx).handlers["set_weather_place"](
            place=place, region=region, in_china=in_china, lat=lat, lon=lon)

    def where(self, ctx):
        return weather.place(ctx.cfg, self.store, CHAT, ctx.profiles)

    def test_without_a_map_the_models_coordinates_are_used(self):
        ctx = self.ctx({"weather": True})
        self.assertIn("还没设", weather.PLUGIN.lacks(ctx.cfg, self.store, CHAT, ctx.profiles))
        self.assertEqual(self.move(ctx, "杭州", "浙江", 30.27, 120.16), {"ok": True, "area": "浙江 杭州"})
        self.assertEqual(self.where(ctx), {"name": "杭州", "lat": 30.27, "lon": 120.16})
        self.assertEqual(weather.PLUGIN.lacks(ctx.cfg, self.store, CHAT, ctx.profiles), "")
        self.assertIn("杭州", self.turn("weather_place", ctx).context)
        self.assertFalse(self.move(ctx, "上海", "上海", 130.0, 120.16)["ok"])
        self.assertEqual(self.where(ctx)["name"], "杭州")

    def test_the_chats_map_gives_the_coordinates_when_it_knows_the_place(self):
        ctx = self.ctx({"weather": True, "amap": True})
        chaoyang = [{"area": "辽宁省朝阳市", "lat": 41.6, "lon": 120.49}, {"area": "北京市朝阳区", "lat": 39.92, "lon": 116.44}]
        with patch.object(maps.amap, "locate", return_value=chaoyang) as asked:
            self.assertEqual(self.move(ctx, "朝阳", "北京", 39.9, 116.5)["area"], "北京市朝阳区")
            self.assertEqual(self.where(ctx), {"name": "朝阳", "lat": 39.92, "lon": 116.44})
            # nowhere near what the model has in mind: nothing changes until it is clear which one is meant
            res = self.move(ctx, "朝阳", "广东", 23.1, 113.3)
            self.assertFalse(res["ok"])
            self.assertEqual(res["on_the_map"], chaoyang)
            self.assertEqual(self.where(ctx)["lat"], 39.92)
            # 高德 knows villages called 东京: it is not asked about places abroad
            asked.reset_mock()
            self.assertTrue(self.move(ctx, "东京", "日本", 35.68, 139.69, in_china=False)["ok"])
            asked.assert_not_called()
            self.assertEqual(self.where(ctx)["lat"], 35.68)
        for nothing in ({"return_value": []}, {"side_effect": MapError("高德接口连不上")}):
            with patch.object(maps.amap, "locate", **nothing):
                self.assertTrue(self.move(ctx, "诸暨", "浙江绍兴", 29.71, 120.24)["ok"])
            self.assertEqual(self.where(ctx)["name"], "诸暨")

    def test_map_answers_are_read_as_places(self):
        with patch.object(maps.amap, "_get", return_value={"geocodes": [
                {"formatted_address": "浙江省绍兴市诸暨市", "location": "120.246863,29.708692"}, {"location": []}]}) as get:
            self.assertEqual(maps.amap.locate("诸暨", "浙江"), [{"area": "浙江省绍兴市诸暨市", "lat": 29.708692, "lon": 120.246863}])
        self.assertEqual(get.call_args.args[1]["address"], "浙江诸暨")
        for region, place, said in (("上海", "上海", "上海"), ("上海市", "上海", "上海市"), ("", "杭州", "杭州"),
                                    ("浙江杭州", "杭州市西湖区", "浙江杭州市西湖区"), ("浙江", "浙江杭州", "浙江杭州")):
            self.assertEqual(maps.amap._address(region, place), said)
        springfields = [{"formattedAddress": a, "location": {"latitude": lat, "longitude": lon}}
                        for a, lat, lon in (("伊利诺伊州斯普林菲尔德", 39.78, -89.65), ("马萨诸塞州斯普林菲尔德", 42.10, -72.59))]
        with patch.object(maps.google, "_post", return_value={"places": [*springfields, {"formattedAddress": "没有坐标"}]}):
            self.assertEqual([h["area"] for h in maps.google.locate("Springfield")],
                             ["伊利诺伊州斯普林菲尔德", "马萨诸塞州斯普林菲尔德"])
            ctx = self.ctx({"weather": True, "google_maps": True})
            self.assertEqual(self.move(ctx, "Springfield", "Massachusetts", 42.1, -72.6, in_china=False)["area"],
                             "马萨诸塞州斯普林菲尔德")
        # both are in the city: the map's best match, not the shop next to the model's rough guess
        near = [{"area": "波士顿", "lat": 42.36, "lon": -71.06}, {"area": "波士顿披萨店", "lat": 42.40, "lon": -71.10}]
        with patch.object(maps.google, "locate", return_value=near):
            self.assertEqual(self.move(ctx, "Boston", "Massachusetts", 42.4, -71.1, in_china=False)["area"], "波士顿")

    def test_alerts_follow_at_once_and_a_new_place_in_the_config_wins(self):
        ctx = self.ctx({"weather": True}, profile={"location": self.HOME})
        asked = []

        def fetch(loc, include_forecast=True):
            asked.append((loc["name"], include_forecast))
            return {"location": loc["name"], "coord": weather._location_param(loc)[0], "warnings": [], "minutely": {},
                    "daily": [], "fetched_at": 0.0}

        def poll(ctx, t):
            with patch.object(weather, "_qweather_auth", return_value=("h", {})), \
                 patch.object(weather, "fetch_weather_snapshot", side_effect=fetch):
                weather.check_weather(ctx.cfg, self.store, ctx.profiles, lambda c: True, now=t)
        poll(ctx, 1001000.0)
        poll(ctx, 1001060.0)  # not due yet
        self.move(ctx, "杭州", "浙江", 30.27, 120.16)
        poll(ctx, 1001120.0)
        poll(ctx, 1001180.0)
        self.assertEqual(asked, [("北京", True), ("杭州", True)])
        moved = self.ctx({"weather": True}, profile={"location": {"name": "上海", "lat": 31.2, "lon": 121.5}})
        self.assertEqual(self.where(moved)["name"], "上海")
        poll(moved, 1001240.0)
        self.assertEqual(asked[-1], ("上海", True))

    # ---- what was scheduled for the old place
    T0 = datetime.datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()

    def poll(self, ctx, t, cold=True, rain=False, fail=False):
        """One tick of the weather thread; tomorrow is much colder wherever it asks. Returns the events said at once."""
        day = lambda d, lo, hi: {"fxDate": d, "tempMin": lo, "tempMax": hi, "textDay": "晴", "textNight": "晴",
                                 "windScaleDay": "1-3", "windScaleNight": "1-3"}

        def fetch(loc, include_forecast=True):
            if fail:
                raise RuntimeError("timeout")
            return {"location": loc["name"], "coord": weather._location_param(loc)[0], "warnings": [], "fetched_at": t,
                    "minutely": {"items": [{"precip": "0"}] * 2 + [{"precip": "2"}] * 6} if rain else {},
                    "daily": [day("2026-12-23", "15", "22"), day("2026-12-24", "2", "9")] if cold else []}
        with patch.object(weather, "_qweather_auth", return_value=("h", {})), \
             patch.object(weather, "make_timing_planner", return_value=None), \
             patch.object(weather, "fetch_weather_snapshot", side_effect=fetch):
            return weather.check_weather(ctx.cfg, self.store, ctx.profiles, lambda c: True, now=t)

    def rows(self):
        return [(r["title"].split()[0], r["status"]) for r in self.store.list_reminders(CHAT) if r["kind"] == "weather"]

    def test_moving_drops_the_old_places_reminder_and_schedules_the_new_ones(self):
        ctx = self.ctx({"weather": True}, profile={"location": self.HOME})
        self.poll(ctx, self.T0)
        self.assertEqual(self.rows(), [("天气：北京", "pending")])
        self.move(ctx, "杭州", "浙江", 30.27, 120.16)
        self.assertEqual(self.rows(), [])  # at once: it may be due before the next poll
        self.poll(ctx, self.T0 + 60)
        self.assertEqual(self.rows(), [("天气：杭州", "pending")])  # the same day's cold snap
        self.move(ctx, "北京", "北京", 39.9, 116.4)
        self.poll(ctx, self.T0 + 120)
        self.assertEqual(self.rows(), [("天气：北京", "pending")])

    def test_what_was_said_about_one_city_does_not_silence_another(self):
        ctx = self.ctx({"weather": True}, profile={"location": self.HOME})
        first = self.poll(ctx, self.T0, rain=True)
        self.store.update_reminder(self.store.list_reminders(CHAT)[0]["id"], status="sent")
        self.move(ctx, "杭州", "浙江", 30.27, 120.16)
        second = self.poll(ctx, self.T0 + 60, rain=True)
        self.assertEqual([e["dedup_key"] for e in first + second], ["rain", "rain:120.16,30.27"])
        self.assertCountEqual(self.rows(), [("天气：北京", "sent"), ("天气：杭州", "pending")])
        self.move(ctx, "北京", "北京", 39.9, 116.4)
        self.poll(ctx, self.T0 + 120)
        self.assertEqual(self.rows(), [("天气：北京", "sent")])  # said already: not again on coming back

    def test_a_place_changed_in_the_panel_drops_them_even_when_the_new_one_cannot_be_asked(self):
        self.poll(self.ctx({"weather": True}, profile={"location": self.HOME}), self.T0)
        moved = self.ctx({"weather": True}, profile={"location": {"name": "上海", "lat": 31.2, "lon": 121.5}})
        self.poll(moved, self.T0 + 60, fail=True)
        self.assertEqual(self.rows(), [])
        self.poll(moved, self.T0 + 120)
        self.assertEqual(self.rows(), [("天气：上海", "pending")])

    def test_a_state_saved_before_it_knew_its_place_moves_too_and_an_unmoved_chat_keeps_its_keys(self):
        ctx = self.ctx({"weather": True}, profile={"location": self.HOME})
        self.poll(ctx, self.T0)
        key = f"weather:state:{CHAT}"
        old = {k: v for k, v in self.store.get_state(key).items() if k not in ("coord", "home")}
        self.store.set_state(key, old)
        self.poll(ctx, self.T0 + 3600)
        self.assertEqual({r["source_key"] for r in self.store.list_reminders(CHAT)}, {"temp_drop:2026-12-24"})
        self.store.set_state(key, old)
        self.move(ctx, "杭州", "浙江", 30.27, 120.16)
        self.poll(ctx, self.T0 + 3660)  # not due for the old place, but this is another one
        self.assertEqual({r["source_key"] for r in self.store.list_reminders(CHAT)}, {"temp_drop:120.16,30.27:2026-12-24"})

    def test_the_old_places_forecast_is_not_shown_under_the_new_name(self):
        ctx = self.ctx({"weather": True}, profile={"location": self.HOME})
        self.poll(ctx, self.T0)
        self.move(ctx, "杭州", "浙江", 30.27, 120.16)
        self.poll(ctx, self.T0 + 60, cold=False)
        snap = self.store.get_state(f"weather:snapshot:{CHAT}")
        self.assertEqual((snap["location"], snap["daily"]), ("杭州", []))

    def test_a_dry_run_leaves_the_real_reminders_alone(self):
        ctx = self.ctx({"weather": True}, profile={"location": self.HOME})
        self.poll(ctx, self.T0)
        real, self.store = self.store, _DryRunStore(self.store)
        moved = self.ctx({"weather": True}, profile={"location": {"name": "上海", "lat": 31.2, "lon": 121.5}})
        self.poll(moved, self.T0 + 60)
        self.poll(ctx, self.T0 + 120)
        self.assertIn("temp_drop:121.50,31.20:2026-12-24", [r["dedup_key"] for r in self.store.list_proactive_log(CHAT)])
        self.assertEqual([(r["title"].split()[0], r["status"]) for r in real.list_reminders(CHAT)], [("天气：北京", "pending")])

    def test_a_place_taken_out_of_the_config_by_hand_takes_its_reminders_along(self):
        self.poll(self.ctx({"weather": True}, profile={"location": self.HOME}), self.T0)
        self.poll(self.ctx({"weather": True}), self.T0 + 60)
        self.assertEqual(self.rows(), [])

    def test_the_panel_drops_the_old_places_reminders_as_it_saves(self):
        shanghai = {"name": "上海", "lat": 31.2, "lon": 121.5}
        db, local = os.path.join(self.dir, "bot.db"), os.path.join(self.dir, "config.local.toml")
        open(os.path.join(self.dir, "config.toml"), "w").close()
        self.store.set_state("chat_names", {CHAT: "测试群"})
        for key in (CHAT, "测试群"):  # a profile may be keyed by the chat's name
            for edit, left in (({"updates": {"location": self.HOME}}, 1), ({"updates": {"location": shanghai}}, 0),
                               ({"updates": {"location": {}}}, 0), ({"resets": ["location"]}, 0)):
                with open(local, "w", encoding="utf-8") as f:
                    f.write(f'[chat_profiles."{key}"]\nproactive = true\nplugins = {{ weather = true }}\n'
                            'location = { name = "北京", lat = 39.9, lon = 116.4 }\n')
                self.store.set_state(f"weather:state:{CHAT}", None)
                self.poll(self.ctx({"weather": True}, profile={"location": self.HOME}), self.T0)
                self.assertEqual(self.rows(), [("天气：北京", "pending")])
                config_api.save_chat_config({"chat": CHAT, **edit}, root=self.dir, db_path=db)
                self.assertEqual(len(self.rows()), left, (key, edit))  # saved as it was: nothing to drop

    def test_saving_the_place_in_the_panel_ends_the_one_from_the_chat(self):
        ctx = self.ctx({"weather": True}, profile={"location": self.HOME})
        self.move(ctx, "杭州", "浙江", 30.27, 120.16)
        db = os.path.join(self.dir, "bot.db")
        for name in ("config.toml", "config.local.toml"):
            with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
                f.write("" if name == "config.toml" else
                        f'[chat_profiles."{CHAT}"]\nproactive = true\nplugins = {{ weather = true }}\n'
                        'location = { name = "北京", lat = 39.9, lon = 116.4 }\n')
        from panel.api import chats
        detail = chats.get_chat_detail(CHAT, cfg=ctx.cfg, db_path=db)
        self.assertEqual((detail["weather_place"]["name"], detail["profile"]["location"]["name"]), ("杭州", "北京"))
        config_api.save_chat_config({"chat": CHAT, "updates": {"location": self.HOME}}, root=self.dir, db_path=db)
        self.assertEqual(self.where(ctx), self.HOME)  # even when it is saved as it was
        with open(os.path.join(self.dir, "config.local.toml"), "rb") as f:
            self.assertEqual(tomllib.load(f)["chat_profiles"][CHAT]["location"], self.HOME)


if __name__ == "__main__":
    unittest.main()
