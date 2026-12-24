"""Map tools (wxbot/features/maps): 高德 and Google 地图 as per-chat plugins (reply tools, no 主动消息), the chat's 常用地点, trimmed answers, the keys never leaving
keys.toml, panel wiring. Every map call here is a fake `httpx.get` / `httpx.post`: tests never reach a map service."""
import json
import os
import shutil
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from fake_http import json_response
from fake_transport import fake_transport
from helpers import isolate_keys, run_ui_js, temp_store

from ai import keys
from panel import toml_edit
from panel.api import config as config_api
from panel.api import credentials, shared, sources
from wxbot import features
from wxbot.app.pipeline import Pipeline
from wxbot.core.config import validate_config
from wxbot.core.paths import ROOT
from wxbot.features import chat_plugin_cfg, maps
from wxbot.features.maps import amap, google
from wxbot.infra import runtime

KEY = "amapSECRETkey0123456789"
CHAT = "wxid_family"
AMAP, GMAP, BOTH = ({"plugins": {p: True for p in ps}} for ps in (("amap",), ("google_maps",), ("amap", "google_maps")))

POI_HONGQIAO = {"name": "上海虹桥站", "address": "申贵路1500号", "location": "121.320,31.194", "citycode": "021",
                "pname": "上海市", "cityname": "上海市", "adname": "闵行区", "type": "交通设施服务;火车站;火车站"}
POI_PEOPLE = {"name": "人民广场", "address": "人民大道", "location": "121.475,31.232", "citycode": "021",
              "pname": "上海市", "cityname": "上海市", "adname": "黄浦区", "type": "风景名胜;公园广场;城市广场"}
POI_HZ = {"name": "杭州东站", "address": "天城路1号", "location": "120.212,30.290", "citycode": "0571"}


def ok(**body):
    return json_response({"status": "1", "info": "OK", "infocode": "10000", **body})


class FakeAmap:
    """Answers `httpx.get` by path; records (path, params) of each call."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, url, params=None, timeout=None):
        u = urlsplit(url)
        assert u.scheme == "https" and u.hostname == "restapi.amap.com", url  # a fixed host, always
        self.calls.append((u.path, dict(params or {})))
        ans = self.routes[u.path]
        return ans(params) if callable(ans) else ans

    def paths(self):
        return [p for p, _ in self.calls]


def by_keyword(**answers):
    return lambda params: ok(count="1", pois=[answers[params["keywords"]]] if params["keywords"] in answers else [])


class TestAmapTools(unittest.TestCase):
    def setUp(self):
        _, self.keys_file = isolate_keys(self, "AMAP_KEY", initial=f'amap_key = "{KEY}"\n')
        _, self.st = temp_store(self)
        runtime.set_store(self.st)
        self.addCleanup(runtime.set_store, None)
        self.cfg = {"amap": {"enabled": True}}
        self.profiles = {CHAT: AMAP}

    def fake(self, routes):
        f = FakeAmap(routes)
        p = patch.object(amap.httpx, "get", side_effect=f)
        p.start()
        self.addCleanup(p.stop)
        return f

    def handlers(self):
        specs, handlers, _ = maps.tools(self.cfg, CHAT, resolved=self.profiles)
        self.assertEqual([s["name"] for s in specs], ["map_search", "map_route"])
        self.assertNotIn("in_china", specs[0]["parameters"]["properties"])  # one provider: nothing to pick
        return handlers

    def test_offered_only_where_chosen_with_a_key(self):
        self.assertTrue(maps.tools(self.cfg, CHAT, resolved=self.profiles)[0])
        self.assertEqual(maps.tools(self.cfg, "wxid_other", resolved=self.profiles), ([], {}, ""))  # default none
        self.assertEqual(maps.tools(self.cfg, CHAT, resolved={CHAT: {}}), ([], {}, ""))
        self.assertEqual(maps.tools(self.cfg, CHAT, resolved={CHAT: {"plugins": {"amap": False}}}), ([], {}, ""))  # paused
        self.assertEqual(maps.tools(self.cfg, CHAT, resolved={CHAT: GMAP}), ([], {}, ""))  # no Google key
        self.assertEqual(maps.tools({"amap": {"enabled": False}}, CHAT, resolved=self.profiles), ([], {}, ""))
        keys.set_value("amap_key", "")
        self.assertEqual(maps.tools(self.cfg, CHAT, resolved=self.profiles), ([], {}, ""))

    def test_specs_are_strict_with_every_property_required(self):
        for spec in maps.tools(self.cfg, CHAT, resolved=self.profiles)[0]:
            params = spec["parameters"]
            self.assertTrue(spec["strict"])
            self.assertEqual(sorted(params["required"]), sorted(params["properties"]), spec["name"])
            self.assertNotIn(KEY, json.dumps(spec, ensure_ascii=False))

    def test_search_in_a_city_trims_each_place(self):
        poi = {**POI_PEOPLE, "name": "老吉士酒家", "type": "餐饮服务;中餐厅;上海菜", "tel": "021-12345678",
               "biz_ext": {"rating": "4.6", "cost": "180.00"}, "id": "B00", "photos": [{"url": "x"}]}
        f = self.fake({"/v3/place/text": ok(count="1", pois=[poi, {**poi, "name": "无评分店", "tel": [], "biz_ext": []}])})
        res = self.handlers()["map_search"]("本帮菜", "上海", None)
        path, params = f.calls[0]
        self.assertEqual(path, "/v3/place/text")
        self.assertEqual((params["keywords"], params["city"], params["citylimit"], params["key"]),
                         ("本帮菜", "上海", "true", KEY))
        self.assertEqual(res["places"][0], {"name": "老吉士酒家", "address": "人民大道", "area": "上海市黄浦区",
                                            "type": "上海菜", "rating": "4.6", "avg_cost_yuan": "180.00",
                                            "tel": "021-12345678"})
        self.assertNotIn("tel", res["places"][1])  # AMap's empty [] is no value, not "[]"
        self.assertNotIn(KEY, json.dumps(res, ensure_ascii=False))

    def test_search_near_a_place_goes_by_distance(self):
        f = self.fake({"/v3/place/text": by_keyword(**{"上海虹桥站": POI_HONGQIAO}),
                       "/v3/place/around": ok(count="1", pois=[{"name": "全家便利店", "address": "虹桥站B1",
                                                                "distance": "120", "location": "1,1"}])})
        res = self.handlers()["map_search"]("便利店", "上海", "上海虹桥站")
        self.assertEqual(f.paths(), ["/v3/place/text", "/v3/place/around"])
        around = f.calls[1][1]
        self.assertEqual((around["location"], around["sortrule"], around["radius"]), ("121.320,31.194", "distance", 3000))
        self.assertEqual(res["near"], {"name": "上海虹桥站", "address": "申贵路1500号"})
        self.assertEqual(res["places"][0]["distance_m"], 120)

    def test_nothing_found_is_said_not_invented(self):
        self.fake({"/v3/place/text": ok(count="0", pois=[]), "/v3/geocode/geo": ok(count="0", geocodes=[])})
        h = self.handlers()
        self.assertIn("没有找到", h["map_search"]("火星餐厅", "上海", None)["note"])
        self.assertIn("找不到", h["map_route"]("火星基地", "人民广场", "driving", "上海")["error"])

    def test_driving_route(self):
        f = self.fake({"/v3/place/text": by_keyword(**{"人民广场": POI_PEOPLE, "上海虹桥站": POI_HONGQIAO}),
                       "/v3/direction/driving": ok(route={"taxi_cost": "78", "paths": [{
                           "distance": "18234", "duration": "2460", "tolls": "0", "traffic_lights": "9",
                           "steps": [{"road": "延安高架路"}, {"road": "延安高架路"}, {"road": []}, {"road": "沪渝高速"}]}]})})
        res = self.handlers()["map_route"]("人民广场", "上海虹桥站", "driving", "上海")
        self.assertEqual(f.calls[-1][1]["origin"], "121.475,31.232")
        self.assertEqual(f.calls[-1][1]["extensions"], "all")  # base drops taxi_cost
        self.assertEqual(res, {"from": {"name": "人民广场", "address": "人民大道"},
                               "to": {"name": "上海虹桥站", "address": "申贵路1500号"}, "mode": "driving",
                               "distance_km": 18.2, "minutes": 41, "taxi_cost_yuan": "78", "traffic_lights": "9",
                               "main_roads": ["延安高架路", "沪渝高速"]})

    def test_transit_route_names_lines_stops_and_trains(self):
        transit = {"cost": "73", "duration": "5400", "walking_distance": "650", "segments": [
            {"walking": {"distance": "300", "duration": "240"},
             "bus": {"buslines": [{"name": "地铁2号线(徐泾东--浦东国际机场)", "departure_stop": {"name": "人民广场"},
                                   "arrival_stop": {"name": "虹桥火车站"}, "via_num": "9"},
                                  {"name": "地铁10号线(虹桥火车站--新江湾城)"}]},
             "railway": []},
            {"walking": [], "bus": {"buslines": []},
             "railway": {"name": "G7311", "trip": "G7311", "departure_stop": {"name": "上海虹桥", "time": "1405"},
                         "arrival_stop": {"name": "杭州东", "time": "1502"}}},
        ]}
        f = self.fake({"/v3/place/text": by_keyword(**{"人民广场": POI_PEOPLE, "杭州东站": POI_HZ}),
                       "/v3/direction/transit/integrated": ok(route={"distance": "175000", "taxi_cost": "600",
                                                                    "transits": [transit] * 4})})
        res = self.handlers()["map_route"]("人民广场", "杭州东站", "transit", None)
        params = f.calls[-1][1]
        self.assertEqual((params["city"], params["cityd"]), ("021", "0571"))
        self.assertEqual(len(res["plans"]), 3)
        self.assertEqual(res["plans"][0], {"minutes": 90, "cost_yuan": "73", "walk_m": 650, "steps": [
            "步行 300 米", "地铁2号线：人民广场 上车 → 虹桥火车站 下车（10 站），也可坐 地铁10号线",
            "G7311：上海虹桥 1405 开 → 杭州东 1502 到"]})

    def test_transit_from_coordinates_asks_amap_for_the_city(self):
        f = self.fake({"/v3/place/text": by_keyword(**{"人民广场": POI_PEOPLE}),
                       "/v3/geocode/regeo": ok(regeocode={"addressComponent": {"citycode": "021"}}),
                       "/v3/direction/transit/integrated": ok(route={"transits": []})})
        res = self.handlers()["map_route"]("121.40, 31.20", "人民广场", "transit", None)
        self.assertEqual(f.calls[0][0], "/v3/place/text")  # coordinates are not looked up
        self.assertIn("/v3/geocode/regeo", f.paths())
        self.assertIn("没有给出公交方案", res["note"])

    def test_a_bad_key_is_worded_for_the_panel_and_never_echoed(self):
        self.fake({"/v3/place/text": json_response({"status": "0", "info": "INVALID_USER_KEY", "infocode": "10001"})})
        res = self.handlers()["map_search"]("咖啡", "上海", None)
        self.assertIn("API Key", res["error"])
        self.assertIn("INVALID_USER_KEY", res["error"])
        desc = sources.descriptor(sources.get("amap"), self.cfg, self.st)
        self.assertTrue(desc["attention"])  # 系统插件 shows 需要处理 until a read works again
        self.assertEqual(desc["auth"]["kind"], "key")
        # an info that quotes the key back is scrubbed
        self.fake({"/v3/place/text": json_response({"status": "0", "info": f"BAD {KEY}"})})
        self.assertNotIn(KEY, self.handlers()["map_search"]("咖啡", "上海", None)["error"])

    def test_network_errors_never_carry_the_request_url(self):
        def boom(url, params=None, timeout=None):
            raise httpx.ConnectTimeout(f"timed out: {url}?key={params['key']}")
        with patch.object(amap.httpx, "get", side_effect=boom), patch.object(maps, "log") as lg:
            res = self.handlers()["map_route"]("人民广场", "上海虹桥站", "driving", "上海")
        self.assertIn("ConnectTimeout", res["error"])
        self.assertNotIn(KEY, res["error"])
        self.assertNotIn(KEY, " ".join(str(c) for c in lg.call_args_list))

    def test_bad_mode_and_empty_query_are_refused_before_any_call(self):
        f = self.fake({})
        h = self.handlers()
        self.assertIn("出行方式", h["map_route"]("a", "b", "flying", None)["error"])
        self.assertIn("不能为空", h["map_search"]("  ", None, None)["error"])
        self.assertEqual(f.calls, [])

    def test_config_validation(self):
        validate_config({"amap": {"enabled": False, "max_results": 8, "radius_meters": 500},
                         "google_maps": {"language": "en", "details": True},
                         "chat_profiles": {CHAT: {**BOTH, "places": "家 = XX市"}}})
        for bad in ({"amap": {"max_results": 0}}, {"amap": {"radius_meters": 60000}}, {"amap": {"enabled": "yes"}},
                    {"amap": []}, {"google_maps": {"details": "yes"}}, {"google_maps": {"max_results": 30}},
                    {"chat_profiles": {CHAT: {"plugins": {"amap": "yes"}}}},
                    {"chat_profiles": {CHAT: {"places": ["家"]}}}):
            with self.assertRaises(ValueError, msg=bad):
                validate_config(bad)

    def test_panel_check_uses_the_stored_key(self):
        f = self.fake({"/v3/geocode/geo": ok(geocodes=[{"location": "116.39,39.90"}])})
        self.assertEqual(sources.get("amap").auth.check(), {"ok": True, "detail": "Key 可用"})
        self.assertEqual(f.calls[0][1]["key"], KEY)
        keys.set_value("amap_key", "")
        self.assertEqual(sources.get("amap").auth.check(), {"ok": False, "detail": "还没填 Key"})


GKEY = "AIzaGOOGLEsecret0123456789"


class FakeGoogle:
    """Answers `httpx.post` by URL; records (url, json body, field mask) of each call."""

    def __init__(self, places=None, routes=None):
        self.places, self.routes, self.calls = places, routes, []

    def __call__(self, url, json=None, headers=None, timeout=None):
        u = urlsplit(url)
        assert u.scheme == "https" and u.hostname in ("places.googleapis.com", "routes.googleapis.com"), url
        assert GKEY not in url and headers["X-Goog-Api-Key"] == GKEY  # the key goes in a header, never the URL
        self.calls.append((u.hostname, json, headers["X-Goog-FieldMask"]))
        ans = self.places if u.hostname.startswith("places") else self.routes
        return ans(json) if callable(ans) else ans


def gplace(name, lat, lng, **more):
    return {"displayName": {"text": name, "languageCode": "zh"}, "formattedAddress": f"{name}地址",
            "location": {"latitude": lat, "longitude": lng}, "primaryTypeDisplayName": {"text": "餐厅"}, **more}


class TestGoogleMaps(unittest.TestCase):
    def setUp(self):
        _, self.keys_file = isolate_keys(self, "GOOGLE_MAPS_API_KEY", "AMAP_KEY",
                                         initial=f'google_maps_key = "{GKEY}"\n')
        _, self.st = temp_store(self)
        runtime.set_store(self.st)
        self.addCleanup(runtime.set_store, None)
        self.cfg = {"google_maps": {"enabled": True}}
        self.profiles = {CHAT: GMAP}

    def fake(self, **kw):
        f = FakeGoogle(**kw)
        p = patch.object(google.httpx, "post", side_effect=f)
        p.start()
        self.addCleanup(p.stop)
        return f

    def handlers(self):
        specs, handlers, guide = maps.tools(self.cfg, CHAT, resolved=self.profiles)
        self.assertIn("Google", guide)
        return handlers

    def test_search_asks_only_pro_fields_unless_details_is_on(self):
        f = self.fake(places=json_response({"places": [gplace("Dishoom", 51.51, -0.12, rating=4.7,
                                                                businessStatus="CLOSED_TEMPORARILY")]}))
        res = self.handlers()["map_search"]("Indian food", "London", None)
        _, body, mask = f.calls[0]
        self.assertEqual((body["textQuery"], body["pageSize"], body["languageCode"]), ("Indian food London", 5, "zh-CN"))
        self.assertNotIn("rating", mask)  # Text Search Pro: 5,000 free a month, not Enterprise's 1,000
        self.assertEqual(res["places"][0], {"name": "Dishoom", "address": "Dishoom地址", "type": "餐厅",
                                            "status": "暂时停业", "rating": 4.7})
        self.cfg["google_maps"]["details"] = True
        self.handlers()["map_search"]("Indian food", "London", None)
        self.assertIn("places.rating", f.calls[-1][2])

    def test_search_near_a_place_stays_in_the_radius_nearest_first(self):
        def places(body):
            if body["pageSize"] == 1:  # finding the center
                return json_response({"places": [gplace("King's Cross", 51.5308, -0.1238)]})
            self.assertIn("locationRestriction", body)
            self.assertEqual(body["rankPreference"], "DISTANCE")
            return json_response({"places": [gplace("Far", 51.60, -0.12), gplace("Mid", 51.5330, -0.1238),
                                              gplace("Near", 51.5310, -0.1238)]})
        f = self.fake(places=places)
        res = self.handlers()["map_search"]("coffee", None, "King's Cross")
        self.assertEqual([p["name"] for p in res["places"]], ["Near", "Mid"])  # Far is ~8 km away: dropped
        self.assertEqual(res["near"], {"name": "King's Cross", "address": "King's Cross地址"})
        self.assertLess(res["places"][0]["distance_m"], res["places"][1]["distance_m"])
        self.assertEqual(len(f.calls), 2)

    def test_driving_route(self):
        f = self.fake(routes=json_response({"routes": [{"distanceMeters": 25300, "duration": "1980s",
                                                        "description": "M4"}]}))
        res = self.handlers()["map_route"]("Heathrow Airport", "Big Ben", "driving", "London")
        _, body, mask = f.calls[0]
        self.assertEqual((body["travelMode"], body["origin"], body["destination"]),
                         ("DRIVE", {"address": "Heathrow Airport London"}, {"address": "Big Ben London"}))
        self.assertNotIn("routingPreference", body)  # traffic-aware routing is a dearer SKU
        self.assertNotIn("toll", mask)
        self.assertEqual(res, {"from": "Heathrow Airport", "to": "Big Ben", "mode": "driving",
                               "distance_km": 25.3, "minutes": 33, "via": "M4"})

    def test_transit_route_names_lines_and_stops(self):
        steps = [{"travelMode": "WALK", "distanceMeters": 200}, {"travelMode": "WALK", "distanceMeters": 150},
                 {"travelMode": "TRANSIT", "distanceMeters": 9000, "transitDetails": {
                     "stopDetails": {"departureStop": {"name": "Shinjuku"}, "arrivalStop": {"name": "Tokyo"}},
                     "localizedValues": {"departureTime": {"time": {"text": "10:05"}},
                                         "arrivalTime": {"time": {"text": "10:20"}}},
                     "headsign": "Tokyo", "stopCount": 4,
                     "transitLine": {"nameShort": "JC", "name": "Chuo Line", "vehicle": {"type": "SUBWAY"}}}},
                 {"travelMode": "WALK", "distanceMeters": 80}]
        route = {"distanceMeters": 9430, "duration": "1500s", "legs": [{"steps": steps}],
                 "localizedValues": {"transitFare": {"text": "¥210"}}}
        self.fake(routes=json_response({"routes": [route] * 4}))
        res = self.handlers()["map_route"]("Shinjuku Station", "Tokyo Station", "transit", "Tokyo")
        self.assertEqual(len(res["plans"]), 3)
        self.assertEqual(res["plans"][0], {"minutes": 25, "distance_km": 9.4, "fare": "¥210", "steps": [
            "步行 350 米", "地铁 JC：Shinjuku 10:05 上车 → Tokyo 10:20 下车（4 站，往 Tokyo）", "步行 80 米"]})

    def test_key_problems_are_worded_and_flag_the_panel(self):
        err = {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "Places API (New) has not been used",
                         "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SERVICE_DISABLED"}]}}
        self.fake(places=json_response(err, status=403))
        res = self.handlers()["map_search"]("cafe", "Paris", None)
        self.assertIn("没启用", res["error"])
        self.assertTrue(sources.descriptor(sources.get("google_maps"), self.cfg, self.st)["attention"])
        self.fake(places=json_response({"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": f"bad {GKEY}"}},
                                       status=400))
        res = self.handlers()["map_search"]("cafe", "Paris", None)
        self.assertIn("INVALID_ARGUMENT", res["error"])
        self.assertNotIn(GKEY, res["error"])

    def test_unreachable_google_says_proxy_and_never_leaks_the_key(self):
        def boom(url, json=None, headers=None, timeout=None):
            raise httpx.ConnectError(f"refused {headers['X-Goog-Api-Key']}")
        with patch.object(google.httpx, "post", side_effect=boom), patch.object(maps, "log") as lg:
            res = self.handlers()["map_route"]("A", "B", "walking", None)
        self.assertIn("代理", res["error"])
        self.assertNotIn(GKEY, res["error"] + " ".join(str(c) for c in lg.call_args_list))

    def test_no_route_is_a_note(self):
        self.fake(routes=json_response({}))
        self.assertIn("没有给出路线", self.handlers()["map_route"]("A", "B", "transit", None)["note"])

    def test_panel_check_asks_ids_only_then_one_route(self):
        f = self.fake(places=json_response({"places": [{"id": "x"}]}), routes=json_response({"routes": [{}]}))
        self.assertTrue(sources.get("google_maps").auth.check()["ok"])
        self.assertEqual([(h, m) for h, _, m in f.calls],
                         [("places.googleapis.com", "places.id"), ("routes.googleapis.com", "routes.duration")])


class TestBothAndPlaces(unittest.TestCase):
    def setUp(self):
        isolate_keys(self, "GOOGLE_MAPS_API_KEY", "AMAP_KEY",
                     initial=f'google_maps_key = "{GKEY}"\namap_key = "{KEY}"\n')
        self.cfg = {"amap": {"enabled": True}, "google_maps": {"enabled": True}}
        self.places = "家（爸妈）= XX市XX区幸福小区\n- 外婆家：XX县梅花镇\n随便写的一行\n家（小明）= London NW1 2DB"
        self.profiles = {CHAT: {**BOTH, "places": self.places}}

    def test_parse_places(self):
        self.assertEqual(maps.parse_places(self.places), {"家（爸妈）": "XX市XX区幸福小区", "外婆家": "XX县梅花镇",
                                                          "家（小明）": "London NW1 2DB"})

    def test_both_lets_the_model_pick_by_china_and_places_become_addresses(self):
        specs, h, guide = maps.tools(self.cfg, CHAT, resolved=self.profiles)
        for spec in specs:
            self.assertEqual(spec["parameters"]["properties"]["in_china"]["type"], "boolean")
            self.assertIn("in_china", spec["parameters"]["required"])
        self.assertIn("外婆家：XX县梅花镇", guide)
        self.assertIn("in_china", guide)
        with patch.object(amap, "route", return_value={"ok": "amap"}) as a, \
             patch.object(google, "route", return_value={"ok": "google"}) as g:
            self.assertEqual(h["map_route"]("家（爸妈）", "外婆家", "driving", None, True), {"ok": "amap"})
            self.assertEqual(a.call_args.args[:2], ("XX市XX区幸福小区", "XX县梅花镇"))
            self.assertEqual(h["map_route"]("家（小明）", "Big Ben", "transit", "London", False), {"ok": "google"})
            self.assertEqual(g.call_args.args[:2], ("London NW1 2DB", "Big Ben"))
            h["map_route"]("家", "外婆家", "driving", None, True)  # two 家: passed on as it is
            self.assertEqual(a.call_args.args[0], "家")
        with patch.object(amap, "search", return_value={}) as a:
            h["map_search"]("超市", None, "外婆家", True)
            self.assertEqual(a.call_args.args[:3], ("超市", "", "XX县梅花镇"))

    def test_a_bare_name_finds_its_one_bracketed_place(self):
        self.assertEqual(maps._lookup({"家（爸妈）": "x", "外婆家": "y"}, "家"), "x")
        self.assertEqual(maps._lookup({"家（爸妈）": "x", "家（小明）": "z"}, "家"), "家")

    def test_both_with_one_key_is_that_one_alone(self):
        keys.set_value("google_maps_key", "")
        specs, _, guide = maps.tools(self.cfg, CHAT, resolved=self.profiles)
        self.assertNotIn("in_china", specs[0]["parameters"]["properties"])
        self.assertIn("高德", guide)

    def test_both_providers_are_off_by_default(self):
        self.assertEqual(maps.tools({}, CHAT, resolved=self.profiles), ([], {}, ""))  # keys set, plugins attached
        for sid in ("amap", "google_maps"):
            self.assertFalse(sources.get(sid).enabled({}))
            self.assertTrue(sources.get(sid).enabled({sid: {"enabled": True}}))

    def test_map_plugins_are_reply_tools_that_need_no_proactive(self):
        self.assertEqual([(p.id, p.name, p.category) for p in features.attachables().values() if p.category == "回复工具"],
                         [("amap", "高德地图", "回复工具"), ("google_maps", "Google 地图", "回复工具"),
                          ("svg", "SVG 画图", "回复工具"), ("deep_analysis", "深度分析", "回复工具"),
                          ("fortune", "赛博算命", "回复工具")])
        prof = {CHAT: {"plugins": {"amap": True, "weather": True}}}  # 主动消息 off
        self.assertTrue(chat_plugin_cfg(self.cfg, CHAT, "amap", resolved=prof)["enabled"])
        self.assertFalse(chat_plugin_cfg(self.cfg, CHAT, "weather", resolved=prof)["enabled"])
        self.assertTrue(features.attachable("amap").secrets_ready())
        keys.set_value("amap_key", "")
        self.assertFalse(features.attachable("amap").descriptor()["secrets_ready"])
        self.assertEqual(features.attachable("google_maps").descriptor()["settings_page"], "proactive|source:google_maps")

    def test_the_scheduler_never_polls_a_map_plugin(self):
        from wxbot.app.scheduler import ProactiveScheduler as Scheduler
        sch = Scheduler.__new__(Scheduler)
        sch.cfg, sch.store, sch.profiles, sch.cap_statuses, sch.is_chat_on = {}, None, {}, ("sent",), lambda c: True
        # a map provider is attachable but no Pusher: the scheduler only ever polls the pushers
        self.assertIsNotNone(features.attachable("amap"))
        self.assertNotIn("amap", features.pushers())
        self.assertTrue(features.attachable("amap").descriptor()["reply_tool"])
        with patch.object(sch, "_stopped", return_value=False), patch.object(features, "pushers", return_value={}):
            sch.tick_watchers(now=0)

    def test_places_are_said_only_with_map_tools(self):
        self.assertEqual(maps.tools(self.cfg, CHAT, resolved={CHAT: {"places": self.places}}), ([], {}, ""))


class TestMapsPanel(unittest.TestCase):
    def setUp(self):
        auth_envs = [keys.NAMES[k] for s in sources.all_sources().values() for k in s.auth.keys]
        self.root, _ = isolate_keys(self, *auth_envs)
        _, self.st = temp_store(self)
        with open(os.path.join(self.root, "config.toml"), "w", encoding="utf-8") as f:
            f.write("[amap]\nenabled = true\n[google_maps]\nenabled = true\n")

    def call(self, fn, **body):
        with patch("panel.api.shared.chat_name_map", return_value={}), \
             patch.object(shared, "get_store", return_value=self.st):
            return fn(body, root=self.root)

    def test_keys_are_saved_masked_and_deleted_from_the_panel(self):
        for sid, k, v in (("amap", "amap_key", KEY), ("google_maps", "google_maps_key", GKEY)):
            res = self.call(credentials.save_secret, key=k, value=f"  {v}\n")
            self.assertEqual(keys.get(k), v)
            self.assertNotIn(v, json.dumps(res, ensure_ascii=False))
            desc = next(s for s in res["config"]["sources"] if s["id"] == sid)
            self.assertEqual((desc["auth"]["set"], desc["auth"]["paste"]["key"], desc["qr_login"]), (True, k, False))
            self.call(credentials.logout_source, source=sid)
            self.assertEqual(keys.get(k), "")

    def test_map_plugins_are_added_without_proactive_and_places_saved(self):
        res = self.call(config_api.mutate_chat_plugin, action="add", chat=CHAT, plugin="google_maps")
        self.assertTrue(res["detail"]["plugins"]["google_maps"]["enabled"])
        self.assertFalse(res["detail"]["proactive_enabled"])
        self.call(config_api.save_chat_config, chat=CHAT, updates={"places": " 家 = XX市 \n"})
        prof = toml_edit.read_local_and_base(self.root)[2]["chat_profiles"][CHAT]
        self.assertEqual((prof["plugins"], prof["places"], "proactive" in prof), ({"google_maps": True}, "家 = XX市", False))
        self.call(config_api.save_chat_config, chat=CHAT, updates={"places": ""})
        self.assertNotIn("places", toml_edit.read_local_and_base(self.root)[2]["chat_profiles"][CHAT])

    def test_media_page_and_chat_page_render(self):
        keys.set_value("amap_key", KEY)
        with patch("panel.api.shared.chat_name_map", return_value={}), \
             patch.object(shared, "get_store", return_value=self.st):
            shutil.copy(os.path.join(ROOT, "config.toml"), self.root)  # the shipped defaults, not this machine's local
            cfg = config_api.config_view(root=self.root)
        run_ui_js(self, f"""
state.config = {json.dumps(cfg, ensure_ascii=False)};
const src = state.config.sources.find(s => s.id === "amap");
must(src && src.auth.kind === "key", "amap source with a key credential");
const page = sourcePage(src);
for (const want of ["API Key", "Key 状态", "删除 Key", "检测 Key", "已填写", 'data-key="amap_key"', 'data-path="amap.max_results"'])
  must(page.includes(want), "source page missing " + want);
for (const no of ["登录状态", "退出登录", "扫码"]) must(!page.includes(no), "login wording on the key page: " + no);
must(!page.includes({json.dumps(KEY)}), "the key itself is never in the page");
const g = sourcePage(state.config.sources.find(s => s.id === "google_maps"));
for (const want of ["未填写", 'data-key="google_maps_key"', 'data-path="google_maps.language"', "Routes API"])
  must(g.includes(want), "google page missing " + want);
const media = viewSystemMedia(state.config);
must(!media.includes("高德地图") && !media.includes("Google 地图") && !media.includes("回复工具"), "no maps in 媒体与内容");
let pro = viewSystemProactive(state.config);
must(pro.includes("回复工具") && pro.includes("Google 地图") && pro.includes("高德地图"), "both under 提醒与插件 → 回复工具");
must(pro.includes("#0085FE") && pro.includes("#EA4335") && pro.includes("sq md light off"), "both wear their own brand icons");
must(SOURCE_STYLE.amap === BRAND.amap && PLUGIN_STYLE.amap === BRAND.amap
  && SOURCE_STYLE.google_maps === BRAND.google_maps && PLUGIN_STYLE.google_maps === BRAND.google_maps, "same brand icon in settings and chat plugins");
must(pro.includes('data-sub="source:amap"') && pro.includes("已关闭") && !pro.includes("未填 Key"), "a row per map, off by default");
state.config.sources.find(s => s.id === "google_maps").enabled = true;
must(viewSystemProactive(state.config).includes("未填 Key"), "Google on without a key says so");
must(pro.indexOf("推送插件") < pro.indexOf("回复工具"), "推送插件 first");
state.view = "system"; state.sysTab = "proactive"; state.sub = "source:google_maps";
must(viewSystemProactive(state.config).includes('data-key="google_maps_key"'), "the map's key page opens in 提醒与插件");
state.sysTab = "media";
must(!viewSystemMedia(state.config).includes('data-key="google_maps_key"'), "not from 媒体与内容");
state.sub = null;
must(sourceTab("amap") === "proactive" && sourceTab("xhs") === "media", "the 去处理 links go to the right category");
state.chats = [{{ chat: "{CHAT}", name: "家人", plugins: ["amap"], plugins_active: ["amap"] }}];
state.config.sources.find(s => s.id === "amap").enabled = true;
must(viewSystemProactive(state.config).includes("已开启 · 1 个会话"), "高德 on says how many chats use it");
state.chats = [];
must(viewSystemProactive(state.config).includes("已开启 · 还没有会话添加"), "on with no chat still reads as on");
state.chats = [{{ chat: "{CHAT}", name: "家人", plugins: ["amap"], plugins_active: ["amap"] }}];
const chat = viewChatConfig({{ chat: "{CHAT}", name: "家人", is_group: true, on: true, profile: {{}}, bot_names: [] }}, state.config);
must(!chat.includes('data-path="maps"') && !chat.includes('data-path="places"'), "no map rows in 配置 any more");
pro = viewSystemProactive(state.config);
must(!pro.includes('data-sub="plugin:amap"'), "the maps aren't 推送插件");
const plug = id => ({{ ...state.config.available_plugins.find(p => p.id === id), raw_enabled: true, enabled: true,
                       params: {{}}, overrides: {{}} }});
const d = {{ chat: "{CHAT}", name: "家人", is_group: true, proactive_enabled: false, profile: {{ places: "外婆家 = XX县梅花镇" }},
            available_plugins: state.config.available_plugins, plugins: {{ amap: plug("amap") }} }};
const cat = viewPluginCatalog(d);
must(cat.includes("addChatPlugin('google_maps'") && cat.includes("回复工具"), "Google 地图 in the catalog");
let pg = viewPluginPage(d, "amap");
must(pg.includes('data-path="places"') && pg.includes("外婆家 = XX县梅花镇"), "the plugin page holds 常用地点");
must(!pg.includes("主动消息"), "a map plugin never asks for 主动消息: " + pg);
must(pg.includes("goSub('proactive', 'source:amap')") && pg.includes("提醒与插件 → 回复工具"), "links to its key page");
must(!pg.includes("还没填"), "高德 has its key");
must(!pg.includes("在系统设定里关着"), "高德 is on");
state.config.sources.find(s => s.id === "amap").enabled = false;
must(viewPluginPage(d, "amap").includes("「高德地图」在系统设定里关着"), "a chat says when its map is off globally");
state.config.sources.find(s => s.id === "amap").enabled = true;
d.plugins.google_maps = plug("google_maps");
pg = viewPluginPage(d, "google_maps");
must(pg.includes("还没填「Google 地图」的 Key") && pg.includes("国内的地点查高德"), "Google: no key, and both are on");
must(!viewPluginPage(d, "amap").includes("国内的地点查高德"), "a keyless Google doesn't count as both");
state.config.available_plugins.find(p => p.id === "google_maps").secrets_ready = true;
must(viewPluginPage(d, "amap").includes("国内的地点查高德"), "Google with a key: both");
d.plugins.google_maps.raw_enabled = false;
must(!viewPluginPage(d, "amap").includes("国内的地点查高德"), "a paused Google doesn't count as both");
d.plugins.google_maps.raw_enabled = true;
state.config.sources.find(s => s.id === "google_maps").enabled = false;
must(!viewPluginPage(d, "amap").includes("国内的地点查高德"), "Google off in 系统设定 doesn't count as both");
must(!/undefined|NaN/.test(page + g + chat + cat + pg), "undefined in the page");
""")


class TestMapsInReplies(unittest.TestCase):
    def test_reply_model_gets_map_tools_only_in_the_chosen_chat(self):
        isolate_keys(self, "AMAP_KEY", initial=f'amap_key = "{KEY}"\n')
        td, st = temp_store(self)
        cfg = {"reply": {"debounce_seconds": 0.05, "history_hours": 12, "max_age_seconds": 600, "max_per_minute": 6,
                         "stop_file": os.path.join(td, "STOP")},
               "group": {"auto": False}, "summary": {"auto": False}, "llm": {"system_prompt": "sys"},
               "stt": {"provider": "openai"}, "amap": {"enabled": True}}
        sent, seen = [], {}
        sender = fake_transport(send_text=lambda to, text: (
            sent.append((to, text)) or {"client_msg_id": len(sent), "task_id": len(sent), "detail": "ok"}))
        pipe = Pipeline(cfg, st, sender, profiles={CHAT: {**AMAP, "places": "外婆家 = XX县梅花镇"},
                                                   "wxid_other": {"places": "外婆家 = XX县梅花镇"}})

        def fake_reply(lcfg, history, **kw):
            seen[history[-1]["text"]] = ([t["name"] for t in kw.get("tools") or []], kw.get("extra") or "",
                                         set(kw.get("tool_handlers") or {}))
            return "好的"

        now = int(time.time())
        with patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply):
            for i, chat in enumerate((CHAT, "wxid_other"), 1):
                pipe.on_message({"chat": chat, "local_id": i, "time": now, "type": "text", "text": f"回外婆家多久 {i}",
                                 "is_group": False, "sender": chat, "sender_name": "甲", "reply": "always", "is_self": False})
            end = time.time() + 5
            while len(sent) < 2 and time.time() < end:
                time.sleep(0.03)
        tools_on, extra_on, handlers_on = seen["回外婆家多久 1"]
        self.assertEqual([n for n in tools_on if n.startswith("map_")], ["map_search", "map_route"])
        self.assertIn("map_route", extra_on)
        self.assertIn("外婆家：XX县梅花镇", extra_on)
        self.assertLessEqual({"map_search", "map_route"}, handlers_on)
        tools_off, extra_off, _ = seen["回外婆家多久 2"]
        self.assertFalse([n for n in tools_off if n.startswith("map_")])
        self.assertNotIn("梅花镇", extra_off)  # an address goes to the model only with the map tools


if __name__ == "__main__":
    unittest.main()
