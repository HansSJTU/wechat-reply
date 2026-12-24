"""What a chat may change about its own pushes by asking: the stocks watched (manage_watchlist) and the place the
weather alerts are for (set_weather_place)."""
import dataclasses
import os
import tomllib
import unittest
from unittest.mock import patch

from helpers import temp_store

from panel.api import config as config_api
from wxbot import features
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
        for fid, plugin in (("watchlist", "market"), ("weather_place", "weather")):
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
        mcfg = features.chat_plugin_cfg(ctx.cfg, CHAT, "market", resolved=ctx.profiles)
        return {s["symbol"]: s["params"] for s in market._chat_watch_specs(self.store, CHAT, mcfg)}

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

    def test_a_code_without_a_quote_and_bad_numbers_change_nothing(self):
        ctx = self.ctx({"market": True})
        self.assertIn("查不到", self.call(ctx, "set", "sz999999")["error"])
        for bad in ({"change_pct": -1}, {"change_pct": 500}, {"target_above": float("nan")}, {"target_below": float("inf")}):
            with self.assertRaises(ValueError):
                self.call(ctx, "set", "NVDA", **bad)
        with patch.object(market, "WATCH_MAX", 1):
            self.assertTrue(self.call(ctx, "set", "NVDA")["ok"])
            self.assertIn("最多", self.call(ctx, "set", "hk00700")["error"])
            self.assertTrue(self.call(ctx, "set", "NVDA", change_pct=8)["ok"])
        self.assertEqual(self.specs(ctx), {"usNVDA": {"change_pct": 8.0}})

    def test_a_stock_from_the_config_can_be_dropped_and_taken_back(self):
        ctx = self.ctx({"market": {"symbols": ["NVDA", "hk00700"]}})
        self.assertTrue(self.call(ctx, "remove", "NVDA")["ok"])
        self.assertEqual(set(self.specs(ctx)), {"hk00700"})
        self.assertTrue(self.call(ctx, "set", "NVDA")["ok"])
        self.assertEqual(set(self.specs(ctx)), {"hk00700", "usNVDA"})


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
        with self.assertRaises(ValueError):
            self.move(ctx, "杭州", "浙江", 130.0, 120.16)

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
        with patch.object(maps.google, "_post", return_value={"places": [
                {"formattedAddress": "美国马萨诸塞州剑桥", "location": {"latitude": 42.37, "longitude": -71.11}}]}):
            self.assertEqual(maps.google.locate("Cambridge", "Massachusetts"),
                             [{"area": "美国马萨诸塞州剑桥", "lat": 42.37, "lon": -71.11}])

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
