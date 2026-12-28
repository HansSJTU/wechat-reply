"""Comprehensive offline unit tests for the `fortune` (赛博算命) reply-tool plugin."""
from __future__ import annotations

import datetime
import json
import os
import random
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fake_history import record
from fake_transport import fake_transport
from helpers import close_panel_store, run_ui_js, temp_store
from lunar_python import Solar
from lunar_python.util import LunarUtil

from panel import chat_view
from panel.api import chats as chats_api
from panel.api import config as config_api
from panel.api import plugins as plugins_api
from panel.api import reminders as reminders_api
from panel.api import shared, sources
from wxbot import features
from wxbot.app.delivery import Delivery
from wxbot.app.pipeline import Pipeline
from wxbot.core import config, paths
from wxbot.core.paths import ROOT
from wxbot.features import TurnContext, TurnOutcome, chat_plugin_cfg, fortune, plugin_global_cfg
from wxbot.features.fortune import almanac, bazi, cards, iching, places, profiles, quota, tarot
from wxbot.infra import native_helper, reply_steps, webrender
from wxbot.transport import NotReady, Unsupported

_VALID_PNG = (
    b"\x89PNG\r\n\x1a\n"
    + struct.pack(">I", 13)
    + b"IHDR"
    + struct.pack(">IIBBBBB", 840, 1200, 8, 2, 0, 0, 0)
    + b"\x00" * 16
)

_CHAT_1V1 = "wxid_alice"
_CHAT_GRP = "1234567890@chatroom"
_TZ_SH = ZoneInfo("Asia/Shanghai")
_TZ_NY = ZoneInfo("America/New_York")


def _fake_rendered(html_doc: str, *, title: str = "", width: int = 420, scale: float = 2.0, **_kw) -> webrender.RenderedImage:
    return webrender.RenderedImage(
        png=_VALID_PNG,
        width=int(width * scale),
        height=1200,
        title=title or "card",
        sha256="a" * 64,
        logical_width=width,
        logical_height=600,
        tiles=1,
    )


def _default_config() -> dict:
    with open(os.path.join(ROOT, "config.toml"), "rb") as f:
        return tomllib.load(f)


def _base_cfg(chat: str = _CHAT_1V1, *, fortune_global: dict | None = None, chat_override: dict | bool = True) -> dict:
    cfg = {
        "fortune": {**fortune.DEFAULTS, **(fortune_global or {})},
        "chat_profiles": {chat: {"plugins": {"fortune": chat_override}}},
    }
    return cfg


def _make_ctx(
    store,
    *,
    chat: str = _CHAT_1V1,
    cfg: dict | None = None,
    is_group: bool = False,
    unprompted: bool = False,
    to_bot: bool = False,
    now: float | None = None,
    tz: ZoneInfo = _TZ_SH,
    dry_run: bool = False,
    can_send_images: bool = True,
    live_batch: list[dict] | None = None,
    reply_to: str | None = None,
    member_names=None,
    bot_names: tuple[str, ...] = (),
) -> TurnContext:
    cfg = cfg if cfg is not None else _base_cfg(chat)
    profs = config.resolve_chat_profiles(cfg)
    if now is None:
        now = datetime.datetime(2026, 12, 19, 14, 0, tzinfo=tz).timestamp()
    if live_batch is None:
        if is_group:
            live_batch = [{"sender": "wxid_alice", "sender_name": "爱丽丝", "text": "@小助 帮我算一下", "mentions_me": True}]
        else:
            live_batch = [{"sender": chat, "sender_name": "爱丽丝", "text": "帮我算一下"}]
    return TurnContext(
        cfg=cfg,
        lcfg={},
        chat=chat,
        profiles=profs,
        history=[],
        live_batch=live_batch,
        is_group=is_group,
        addressed=not unprompted,
        unprompted=unprompted,
        to_bot=to_bot,
        now=now,
        tz=tz,
        dry_run=dry_run,
        store=store,
        can_send_images=can_send_images,
        reply_to=reply_to,
        member_names=member_names,
        bot_names=bot_names,
    )


def _call_fortune(handlers: dict, kind: str, **kw) -> dict:
    args = {
        "kind": kind,
        "who": None,
        "question": None,
        "spread": None,
        "year": None,
        "calendar": None,
        "birth_date": None,
        "birth_time": None,
        "is_leap": None,
        "gender": None,
        "birth_place": None,
    }
    args.update(kw)
    return handlers["fortune"](**args)


def _call_profile(handlers: dict, action: str, **kw) -> dict:
    args = {
        "action": action,
        "name": None,
        "calendar": None,
        "birth_date": None,
        "birth_time": None,
        "is_leap": None,
        "gender": None,
        "birth_place": None,
    }
    args.update(kw)
    return handlers["birth_profile"](**args)


_READING = {
    "summary": "先稳后进，下半年更顺",
    "sections": [{"title": "过去", "text": "之前铺的路开始见效。"}, {"title": "现在", "text": "先把手上的事收好尾。"}],
    "advice": "这周先定下一件最重要的事。",
}


def _call_card(handlers: dict, **kw) -> dict:
    return handlers["fortune_card"](**{**_READING, **kw})


class TestBaziBenchmarks(unittest.TestCase):
    """All 10 authoritative Bazi benchmark cases from design_doc.md Section 9.1."""

    def test_01_overseas_ny_across_lichun_split_pillars_and_recomputed_shishen(self):
        res = bazi.compute_bazi(
            {
                "name": "纽约测试",
                "calendar": "solar",
                "year": 1990,
                "month": 2,
                "day": 3,
                "hour": 22,
                "minute": 0,
                "time_known": True,
                "gender": "male",
                "birth_place": "纽约",
            },
            target_year=2026,
        )
        self.assertTrue(res["is_overseas"])
        self.assertEqual(res["birth_tz"], "America/New_York")
        pillars = {p["key"]: p for p in res["pillars"]}
        # 1990-02-03 22:00 EST -> 1990-02-04 11:00 Beijing time (past 10:14 立春) -> 庚午 戊寅
        self.assertEqual(pillars["year"]["gz"], "庚午")
        self.assertEqual(pillars["month"]["gz"], "戊寅")

        # Day & time pillars come from NY local standard time (1990-02-03 22:00)
        ec_local = Solar.fromYmdHms(1990, 2, 3, 22, 0, 0).getLunar().getEightChar()
        ec_local.setSect(2)
        self.assertEqual(pillars["day"]["gz"], ec_local.getDay())
        self.assertEqual(pillars["time"]["gz"], ec_local.getTime())

        # Verify Ten Gods on EVERY pillar & hidden stems are recomputed from final day_gan
        day_gan = pillars["day"]["gan"]
        self.assertEqual(pillars["day"]["shishen_gan"], "日主")
        for key in ("year", "month", "time"):
            p = pillars[key]
            self.assertEqual(p["shishen_gan"], LunarUtil.SHI_SHEN[day_gan + p["gan"]])
        for p in res["pillars"]:
            for cg in p["canggan"]:
                self.assertEqual(cg["shishen"], LunarUtil.SHI_SHEN[day_gan + cg["gan"]])
        self.assertIn("未做真太阳时校正", res["notes"])
        self.assertIsNotNone(res["dayun"])

    def test_02_and_03_late_zi_same_day_vs_next_day(self):
        prof = {
            "name": "晚子时",
            "calendar": "solar",
            "year": 1995,
            "month": 8,
            "day": 15,
            "hour": 23,
            "minute": 30,
            "time_known": True,
            "gender": "male",
            "birth_place": "上海",
        }
        same_day = bazi.compute_bazi(prof, target_year=2026, late_zi_next_day=False)
        next_day = bazi.compute_bazi(prof, target_year=2026, late_zi_next_day=True)

        d15 = Solar.fromYmdHms(1995, 8, 15, 12, 0, 0).getLunar().getEightChar().getDay()
        d16 = Solar.fromYmdHms(1995, 8, 16, 12, 0, 0).getLunar().getEightChar().getDay()
        self.assertNotEqual(d15, d16)
        self.assertEqual(same_day["pillars"][2]["gz"], d15)
        self.assertEqual(next_day["pillars"][2]["gz"], d16)
        self.assertTrue(any("当日日柱" in n for n in same_day["notes"]))
        self.assertTrue(any("次日日柱" in n for n in next_day["notes"]))

    def test_04_mainland_1986_dst_rolls_back_to_prev_day(self):
        res = bazi.compute_bazi(
            {
                "name": "1986夏令时",
                "calendar": "solar",
                "year": 1986,
                "month": 6,
                "day": 1,
                "hour": 0,
                "minute": 30,
                "time_known": True,
                "gender": "female",
                "birth_place": "北京",
            },
            target_year=2026,
        )
        self.assertTrue(res["dst_adjusted"])
        self.assertIn("夏令时", res["dst_note"])
        self.assertIn("1986-05-31 23:30", res["dst_note"])
        self.assertIn("1986-05-31 23:30", res["solar_str"])
        expected_day = Solar.fromYmdHms(1986, 5, 31, 12, 0, 0).getLunar().getEightChar().getDay()
        self.assertEqual(res["pillars"][2]["gz"], expected_day)

    def test_05_mainland_1948_dst(self):
        res = bazi.compute_bazi(
            {
                "name": "1948夏令时",
                "calendar": "solar",
                "year": 1948,
                "month": 7,
                "day": 1,
                "hour": 12,
                "minute": 30,
                "time_known": True,
                "gender": "male",
                "birth_place": "上海",
            },
            target_year=2026,
        )
        self.assertTrue(res["dst_adjusted"])
        self.assertIn("夏令时", res["dst_note"])
        self.assertIn("1948-07-01 11:30", res["dst_note"])
        self.assertEqual(res["birth_tz"], "Asia/Shanghai")

    def test_06_hk_and_taipei_1975_dst(self):
        for place, exp_tz in (("香港", "Asia/Hong_Kong"), ("中国香港", "Asia/Hong_Kong"),
                              ("台北", "Asia/Taipei"), ("中国台湾", "Asia/Taipei")):
            res = bazi.compute_bazi(
                {
                    "name": place,
                    "calendar": "solar",
                    "year": 1975,
                    "month": 7,
                    "day": 1,
                    "hour": 12,
                    "minute": 30,
                    "time_known": True,
                    "gender": "male",
                    "birth_place": place,
                },
                target_year=2026,
            )
            self.assertEqual(res["birth_tz"], exp_tz, place)
            self.assertTrue(res["dst_adjusted"], place)
            self.assertIn("夏令时", res["dst_note"], place)
            self.assertIn("1975-07-01 11:30", res["dst_note"], place)

    def test_07_jie_day_unknown_time_marks_ambiguous_and_skips_dayun(self):
        res = bazi.compute_bazi(
            {
                "name": "立春缺时",
                "calendar": "solar",
                "year": 1990,
                "month": 2,
                "day": 4,
                "time_known": False,
                "gender": "male",
                "birth_place": "北京",
            },
            target_year=2026,
        )
        self.assertTrue(res["jie_ambiguous"])
        self.assertIsNotNone(res["jie_alternatives"])
        self.assertEqual(res["jie_alternatives"]["jie_name"], "立春")
        self.assertIn("10:14", res["jie_alternatives"]["jie_bj_time"])
        self.assertEqual(res["jie_alternatives"]["before"], {"year": "己巳", "month": "丁丑"})
        self.assertEqual(res["jie_alternatives"]["after"], {"year": "庚午", "month": "戊寅"})
        self.assertIsNone(res["dayun"])
        self.assertFalse(res["pillars"][0]["known"])
        self.assertFalse(res["pillars"][1]["known"])
        self.assertTrue(res["pillars"][2]["known"])
        self.assertFalse(res["pillars"][3]["known"])

    def test_08_unknown_overseas_near_jie_triggers_plus_minus_1d_warning(self):
        res = bazi.compute_bazi(
            {
                "name": "未知海外",
                "calendar": "solar",
                "year": 1990,
                "month": 2,
                "day": 3,
                "hour": 22,
                "minute": 0,
                "time_known": True,
                "gender": "male",
                "birth_place": "小众小镇 Nowhereville",
            },
            target_year=2026,
        )
        self.assertIsNone(res["birth_tz"])
        self.assertTrue(res["is_overseas"])
        self.assertTrue(res["jie_ambiguous"])
        self.assertIn("未知出生地时区", res["jie_warning"])
        self.assertEqual(res["jie_alternatives"]["jie_name"], "立春")
        self.assertIsNone(res["dayun"])
        # Uncertain year/month pillars must be marked known=False and uncertain extras blanked
        self.assertFalse(res["pillars"][0]["known"])
        self.assertFalse(res["pillars"][1]["known"])
        self.assertTrue(res["pillars"][2]["known"])
        self.assertTrue(res["pillars"][3]["known"])
        self.assertEqual(res["extras"]["taiyuan"], "")
        self.assertEqual(res["extras"]["minggong"], "")
        self.assertEqual(res["extras"]["shengong"], "")
        html_doc = cards.build_bazi_html(res)
        self.assertIn("临近交节 · 年月柱待定", html_doc)
        self.assertNotIn("四柱完整", html_doc)

    def test_birth_places_resolve_by_the_widest_place_named(self):
        cases = {
            "cn_east8": {"Asia/Shanghai": "德州 山东德州 常州市新北区 江苏常州新北区 重庆九龙坡区 浙江义乌 中国普宁 内蒙古赤峰 上海印度街",
                         "Asia/Taipei": "新北市 台北中山区 中国台北", "Asia/Hong_Kong": "中国香港 九龙"},
            "cn_assumed": {"Asia/Shanghai": "海宁 诸暨 奉化 嵊州市"},
            "overseas": {"America/Chicago": "美国德州 美国德州达拉斯", "America/Los_Angeles": "美国华盛顿州西雅图 华盛顿州 洛杉矶，美国",
                         "America/New_York": "华盛顿 美国乔治亚州", "Asia/Jakarta": "印度尼西亚雅加达", "Asia/Kolkata": "印度",
                         "Asia/Damascus": "大马士革", "Asia/Tbilisi": "格鲁吉亚", "Africa/Tunis": "突尼斯", "Europe/Paris": "尼斯",
                         "Europe/Minsk": "白俄罗斯", "Asia/Ulaanbaatar": "蒙古"},
            "unknown_overseas": {None: "美国 加拿大 印度尼西亚 俄罗斯 美国剑桥 帕罗奥图"},
        }
        for region, zones in cases.items():
            for zone, names in zones.items():
                for name in names.split():
                    tz, got = places.resolve_birth_tz(name)
                    self.assertEqual((name, tz and tz.key, got), (name, zone, region))
        for name, zone in (("圣地亚哥 智利", "America/Santiago"), ("Paris, Texas", "America/Chicago"),
                           ("Spokane, Washington", "America/Los_Angeles"), ("Seattle Washington", "America/Los_Angeles"),
                           ("Washington DC", "America/New_York"), ("London, Ontario", "America/Toronto"),
                           ("Georgia, USA", "America/New_York"), ("US Georgia", "America/New_York"),
                           ("Suzhou, China", "Asia/Shanghai")):
            self.assertEqual((name, places.resolve_birth_tz(name)[0].key), (name, zone))

    def test_us_only_names_are_overseas_in_either_word_order(self):
        birth = {"calendar": "solar", "year": 1995, "month": 8, "day": 15, "hour": 14, "minute": 30, "time_known": True, "gender": "male"}
        want = bazi.compute_bazi({**birth, "birth_place": "美国乔治亚州"}, target_year=2026)
        for place in ("US Georgia", "USA Georgia", "Georgia, USA"):
            self.assertEqual(places.resolve_birth_tz(place)[1], "overseas", place)
            got = bazi.compute_bazi({**birth, "birth_place": place}, target_year=2026)
            self.assertEqual([p["gz"] for p in got["pillars"]], [p["gz"] for p in want["pillars"]], place)
            self.assertTrue(got["is_overseas"])

    def test_unlisted_mainland_town_gets_summer_time_and_a_note(self):
        birth = {"calendar": "solar", "year": 1988, "month": 7, "day": 10, "hour": 9, "minute": 30, "time_known": True,
                 "gender": "male"}
        listed = bazi.compute_bazi({**birth, "birth_place": "杭州"}, target_year=2026)
        for place in ("海宁", "常州新北区"):
            res = bazi.compute_bazi({**birth, "birth_place": place}, target_year=2026)
            self.assertEqual([p["gz"] for p in res["pillars"]], [p["gz"] for p in listed["pillars"]])
            self.assertTrue(res["dst_adjusted"] and not res["is_overseas"])
            self.assertEqual("未收录" in res["place_note"], place == "海宁")

    def test_missing_elements_are_only_told_from_a_whole_chart(self):
        birth = {"calendar": "solar", "year": 1990, "month": 2, "day": 4, "time_known": False, "gender": "male", "birth_place": "上海"}
        res = bazi.compute_bazi(birth, target_year=2026)  # 立春 falls on that day: only the day pillar is sure
        self.assertEqual((res["wuxing_complete"], res["wuxing_missing"]), (False, []))
        for text in (cards.build_bazi_html(res), cards.bazi_history_text(res)):
            self.assertIn("仅计已确定的1柱", text)
            self.assertNotIn("五行俱全", text)
            self.assertNotIn("缺木", text)
        for day in ("2026-12-18", "2026-12-20", "2026-12-24"):
            impact = bazi.compute_daily_fortune(birth, day)["element_impact"]
            self.assertEqual((impact["natal_missing"], impact["supplements_missing"], impact["reinforces_weakest"]), ([], [], []))
            self.assertNotIn("所缺", impact["summary"])
        whole = bazi.compute_bazi({**birth, "year": 1995, "month": 8, "day": 15, "hour": 14, "minute": 30, "time_known": True},
                                  target_year=2026)
        self.assertEqual((whole["wuxing_complete"], whole["wuxing_missing"]), (True, ["火"]))
        self.assertIn("缺火", cards.build_bazi_html(whole))

    def test_11_historical_east8_non_utc8_offsets_and_dst_fold_warning(self):
        # HK 1943-02-05 00:10 (JST +9, dst=0) -> UTC+8 1943-02-04 23:10 -> 壬午 癸丑 癸巳 甲子
        hk = bazi.compute_bazi(
            {
                "name": "香港1943",
                "calendar": "solar",
                "year": 1943,
                "month": 2,
                "day": 5,
                "hour": 0,
                "minute": 10,
                "time_known": True,
                "gender": "male",
                "birth_place": "香港",
            },
            target_year=2026,
        )
        self.assertEqual([p["gz"] for p in hk["pillars"]], ["壬午", "癸丑", "癸巳", "甲子"])
        self.assertTrue(hk["dst_adjusted"])
        self.assertIn("1943-02-04 23:10", hk["dst_note"])

        # Taipei 1940-07-01 00:30 (JST +9) -> UTC+8 1940-06-30 23:30 -> day pillar 甲辰
        tw = bazi.compute_bazi(
            {
                "name": "台北1940",
                "calendar": "solar",
                "year": 1940,
                "month": 7,
                "day": 1,
                "hour": 0,
                "minute": 30,
                "time_known": True,
                "gender": "male",
                "birth_place": "台北",
            },
            target_year=2026,
        )
        self.assertEqual(tw["pillars"][2]["gz"], "甲辰")
        self.assertTrue(tw["dst_adjusted"])

        # Ambiguous DST fall-back fold hours (NY 2021-11-07 01:30 & Shanghai 1988-09-11 01:30)
        for place, y, m, d in (("纽约", 2021, 11, 7), ("上海", 1988, 9, 11)):
            fold_res = bazi.compute_bazi(
                {
                    "name": f"回拨{place}",
                    "calendar": "solar",
                    "year": y,
                    "month": m,
                    "day": d,
                    "hour": 1,
                    "minute": 30,
                    "time_known": True,
                    "gender": "male",
                    "birth_place": place,
                },
                target_year=2026,
            )
            self.assertTrue(
                any("处于夏令时回拨重叠时段，时柱可能为" in n for n in fold_res["notes"]),
                f"{place}: {fold_res['notes']}",
            )

    def test_09_non_jie_unknown_time_with_gender_produces_approx_dayun(self):
        res = bazi.compute_bazi(
            {
                "name": "缺时有性别",
                "calendar": "solar",
                "year": 1995,
                "month": 8,
                "day": 15,
                "time_known": False,
                "gender": "male",
                "birth_place": "上海",
            },
            target_year=2026,
        )
        self.assertFalse(res["jie_ambiguous"])
        self.assertTrue(res["pillars"][0]["known"])
        self.assertTrue(res["pillars"][1]["known"])
        self.assertTrue(res["pillars"][2]["known"])
        self.assertFalse(res["pillars"][3]["known"])
        self.assertEqual(res["pillars"][3]["gz"], "未知")
        self.assertIsNotNone(res["dayun"])
        self.assertTrue(res["dayun"]["approx"])
        self.assertGreaterEqual(len(res["dayun"]["items"]), 8)
        self.assertTrue(any("起运岁数为估算" in n for n in res["notes"]))

    def test_10_unknown_gender_skips_dayun_and_daily_fortune_still_works(self):
        prof = {
            "name": "缺性别",
            "calendar": "solar",
            "year": 1995,
            "month": 8,
            "day": 15,
            "hour": 14,
            "minute": 30,
            "time_known": True,
            "gender": "unknown",
            "birth_place": "上海",
        }
        res = bazi.compute_bazi(prof, target_year=2026)
        self.assertTrue(all(p["known"] for p in res["pillars"]))
        self.assertIsNone(res["dayun"])
        self.assertTrue(any("未提供性别" in n for n in res["notes"]))

        daily = bazi.compute_daily_fortune(prof, "2026-12-19")
        self.assertEqual(daily["date"], "2026-12-19")
        self.assertEqual(daily["gender"], "unknown")
        self.assertEqual(daily["day_master"]["gan"], res["day_master"]["gan"])
        self.assertTrue(daily["flow"]["day_gz"])
        self.assertIn("summary", daily["element_impact"])
        self.assertIn("yi", daily["almanac"])

    def test_lunar_conversion_and_invalid_leap_month(self):
        # 2025 has a leap 6th month; leap 5th month does not exist.
        res = bazi.compute_bazi(
            {
                "name": "闰六月",
                "calendar": "lunar",
                "year": 2025,
                "month": 6,
                "day": 10,
                "is_leap": True,
                "hour": 10,
                "minute": 0,
                "time_known": True,
                "gender": "female",
            },
            target_year=2026,
        )
        self.assertTrue(res["input_birth"].startswith("农历 2025年闰6月10日"))
        with self.assertRaisesRegex(ValueError, "没有闰5月"):
            bazi.compute_bazi(
                {
                    "calendar": "lunar",
                    "year": 2025,
                    "month": 5,
                    "day": 10,
                    "is_leap": True,
                    "time_known": False,
                }
            )


class TestAlmanacIChingTarot(unittest.TestCase):
    def test_almanac_extraction_timezone_and_validation(self):
        data = almanac.get_almanac("2026-12-19")
        self.assertEqual(data["date"], "2026-12-19")
        self.assertEqual(data["weekday"], "星期六")
        self.assertEqual(len(data["shichen"]), 12)
        self.assertEqual([s["name"] for s in data["shichen"]], list("子丑寅卯辰巳午未申酉戌亥"))
        self.assertTrue(data["lunar_text"])
        self.assertTrue(data["chong"])
        self.assertTrue(data["zhi_xing"])
        self.assertEqual(set(data["positions"]), {"cai", "xi", "fu"})

        # Timezone-aware "today": 2026-12-19 01:00 Asia/Shanghai == 2026-12-18 12:00 America/New_York
        ts = datetime.datetime(2026, 12, 19, 1, 0, tzinfo=_TZ_SH).timestamp()
        self.assertEqual(almanac.get_almanac(None, tz=_TZ_SH, now=ts)["date"], "2026-12-19")
        self.assertEqual(almanac.get_almanac(None, tz=_TZ_NY, now=ts)["date"], "2026-12-18")

        for bad in ("2026/12/19", "2026-02-30", "1899-12-31", "2101-01-01", "not-a-date"):
            with self.assertRaises(ValueError, msg=bad):
                almanac.get_almanac(bad)

    def test_iching_64_hexagrams_384_yao_and_three_coin_cast(self):
        self.assertEqual(len(iching.HEXAGRAMS), 64)
        self.assertEqual(set(iching.HEXAGRAMS.keys()), set(range(64)))
        self.assertEqual(len(iching.HEXAGRAMS_BY_NUMBER), 64)
        self.assertEqual(set(iching.HEXAGRAMS_BY_NUMBER.keys()), set(range(1, 65)))

        total_yao = 0
        for code, h in iching.HEXAGRAMS.items():
            self.assertEqual(h["code"], code)
            self.assertTrue(h["name"] and h["full_name"] and h["guaci"] and h["xiang"])
            self.assertEqual(len(h["yaoci"]), 6)
            for y in h["yaoci"]:
                self.assertTrue(isinstance(y, str) and y.strip())
                total_yao += 1
        self.assertEqual(total_yao, 384)
        self.assertIn("用九", iching.HEXAGRAMS[0b111111]["yong"])
        self.assertIn("用六", iching.HEXAGRAMS[0b000000]["yong"])

        # Deterministic cast: 2 changing lines (pos 2 = 老阳 9, pos 5 = 老阴 6)
        # Coins: 1 -> 3 (yang), 0 -> 2 (yin).
        # pos1: 7=[1,0,0], pos2: 9=[1,1,1], pos3: 8=[0,0,1]? wait sum([2,2,3])=7, sum([2,2,2])=6, sum([3,3,2])=8, sum([3,3,3])=9
        # Careful: 1->3, 0->2:
        # 6 = [0,0,0] (2+2+2), 7 = [1,0,0] (3+2+2), 8 = [1,1,0] (3+3+2), 9 = [1,1,1] (3+3+3)
        seq = iter([
            1, 0, 0,  # pos 1 -> 7 少阳 (static yang)
            1, 1, 1,  # pos 2 -> 9 老阳 (changing yang -> yin)
            1, 1, 0,  # pos 3 -> 8 少阴 (static yin)
            1, 0, 0,  # pos 4 -> 7 少阳 (static yang)
            0, 0, 0,  # pos 5 -> 6 老阴 (changing yin -> yang)
            1, 1, 0,  # pos 6 -> 8 少阴 (static yin)
        ])
        res = iching.cast_hexagram("测试问题", rng=lambda: next(seq))
        self.assertEqual(res["changing_positions"], [2, 5])
        self.assertEqual(res["ben_gua"]["code"], 0b001011)
        self.assertIsNotNone(res["bian_gua"])
        self.assertEqual(res["bian_gua"]["code"], 0b011001)
        self.assertEqual(len(res["focus_yaoci"]), 2)
        self.assertEqual(res["focus_yaoci"][0]["pos"], 5)  # upper changing line primary

        # Static hexagram (0 changing lines)
        static_seq = iter([1, 0, 0] * 6)
        res0 = iching.cast_hexagram("静卦", rng=lambda: next(static_seq))
        self.assertEqual(res0["changing_positions"], [])
        self.assertIsNone(res0["bian_gua"])
        self.assertEqual(res0["ben_gua"]["code"], 0b111111)

        # 乾 all 6 changing -> 用九; 坤 all 6 changing -> 用六
        qian6 = iching.cast_hexagram("用九", rng=lambda: 1)
        self.assertEqual(qian6["focus_yaoci"][0]["label"], "用九")
        kun6 = iching.cast_hexagram("用六", rng=lambda: 0)
        self.assertEqual(kun6["focus_yaoci"][0]["label"], "用六")

    def test_tarot_78_cards_no_replacement_and_reversed_toggle(self):
        self.assertEqual(len(tarot.DECK), 78)
        self.assertEqual({c["id"] for c in tarot.DECK}, set(range(78)))
        self.assertEqual(len({c["name_zh"] for c in tarot.DECK}), 78)
        self.assertEqual(len({c["name_en"] for c in tarot.DECK}), 78)
        self.assertEqual(sum(1 for c in tarot.DECK if c["arcana"] == "major"), 22)
        self.assertEqual(sum(1 for c in tarot.DECK if c["arcana"] == "minor"), 56)

        single = tarot.draw_tarot("今天怎么选", spread="single", allow_reversed=False, rng=random.Random(7))
        self.assertEqual(len(single["cards"]), 1)
        self.assertFalse(single["cards"][0]["reversed"])
        self.assertEqual(single["cards"][0]["orientation"], "正位")

        three = tarot.draw_tarot("跳槽", spread="three_card", allow_reversed=False, rng=random.Random(42))
        self.assertEqual(len(three["cards"]), 3)
        self.assertEqual(len({c["id"] for c in three["cards"]}), 3)
        self.assertTrue(all(not c["reversed"] for c in three["cards"]))

        # With allow_reversed=True across multiple draws, both orientations appear
        oris = set()
        rng = random.Random(123)
        for _ in range(10):
            draw = tarot.draw_tarot("测试", spread="three_card", allow_reversed=True, rng=rng)
            self.assertEqual(len({c["id"] for c in draw["cards"]}), 3)
            for c in draw["cards"]:
                oris.add(c["reversed"])
        self.assertEqual(oris, {False, True})

        with self.assertRaises(ValueError):
            tarot.draw_tarot("坏阵", spread="celtic_cross")


class TestFortuneCardLayout(unittest.TestCase):
    def test_bazi_name_only_shows_known_gender(self):
        for name in ("小明", "小明的很长名字"):
            with self.subTest(name=name):
                data = {"subject_name": name, "gender": "unknown", "gender_zh": "未知"}
                doc = cards.build_bazi_html(data)
                self.assertIn(f">{name}</", doc)
                self.assertIn("未提供性别，暂未排大运", doc)
                for gender, label in (("male", "男"), ("female", "女")):
                    doc = cards.build_bazi_html({"subject_name": name, "gender": gender})
                    suffix = f"<small>{label}</small>" if len(name) <= 5 else f"（{label}）"
                    self.assertIn(name + suffix, doc)

    def test_reading_wraps_without_inserting_breaks_into_the_text(self):
        summary = "让好奇心带路，也给自己一点试错的空间。"
        short = "你已经花了不少心力打磨本领，这些经验换个环境也能派上用场。"
        long = short * 4
        advice = "为手头的计划设一个能交出初稿的日期。"
        reading = cards.Reading(summary, (("积累", short), ("机会", long)), advice)
        doc = cards.build_tarot_html(tarot.draw_tarot(spread="single", rng=random.Random(1)), reading)
        self.assertIn(f'short">{summary}</div>', doc)
        self.assertIn(f'<p class="short">{short}</p>', doc)
        self.assertIn(f'<p class="prose">{long}</p>', doc)
        self.assertIn(f'<span class="balanced">{advice}</span>', doc)

    def test_iching_prints_each_focus_once_and_keeps_the_rule(self):
        for changing in range(7):
            with self.subTest(changing=changing):
                seq = iter([1, 1, 1] * changing + [1, 0, 0] * (6 - changing))
                result = iching.cast_hexagram(rng=lambda: next(seq))
                doc = cards.build_iching_html(result)
                self.assertIn(result["reading_rule"], doc)
                self.assertEqual(doc.count('class="yao"'), 12 if changing else 6)
                self.assertEqual(doc.count('class="gua-line is-changing"'), changing)
                self.assertEqual(doc.count('class="mark">○</span>'), changing)
                for verse in result["focus_yaoci"]:
                    self.assertEqual(doc.count(verse["text"]), 1)

    def test_almanac_keeps_the_exact_hour_boundaries(self):
        data = almanac.get_almanac("2026-12-22")
        doc = cards.build_almanac_html(data)
        for hour in data["shichen"]:
            self.assertIn(hour["range"], doc)
        self.assertIn(data["jieqi"], doc)
        self.assertIn(data["next_jieqi"]["name"], doc)


class TestPrivacyAndProfiles(unittest.TestCase):
    def setUp(self):
        _, self.store = temp_store(self)

    def _add_profile(self, chat: str, key: str, label: str, **overrides) -> int:
        params = {
            "name": label,
            "sender_id": key[7:] if key.startswith("sender:") else "",
            "calendar": "solar",
            "year": 1995,
            "month": 8,
            "day": 15,
            "is_leap": False,
            "hour": 14,
            "minute": 30,
            "time_known": True,
            "gender": "male",
            "birth_place": "上海",
            "source": "panel",
            **overrides,
        }
        k, lbl, clean = fortune.FortunePlugin().normalize_watch_item(key, label, params)
        return self.store.upsert_watch_item(chat, profiles.WATCHER, k, label=lbl, params=clean, enabled=True)

    def test_default_allow_lookup_false_and_uniform_non_leakage_1v1_and_group(self):
        # Default allow_lookup is False even if omitted
        _, _, clean = fortune.FortunePlugin().normalize_watch_item(
            "name:小红", "小红", {"name": "小红", "calendar": "solar", "year": 1996, "month": 3, "day": 10},
        )
        self.assertIs(clean["allow_lookup"], False)

        for chat, is_group in ((_CHAT_1V1, False), (_CHAT_GRP, True)):
            self._add_profile(chat, "name:小红", "小红", allow_lookup=False)
            self._add_profile(chat, "name:小刚", "小刚", allow_lookup=True)

            ctx = _make_ctx(self.store, chat=chat, is_group=is_group, can_send_images=False)
            contrib = fortune.build_turn(ctx)

            for kind in ("bazi", "daily"):
                r_disallowed = _call_fortune(contrib.handlers, kind, who="小红")
                r_missing = _call_fortune(contrib.handlers, kind, who="根本不存在的人")
                # Exact bit-for-bit equality guarantees zero existence side-channel
                self.assertEqual(r_disallowed, r_missing, f"{chat}/{kind}")
                self.assertFalse(r_disallowed["ok"])
                self.assertEqual(r_disallowed["code"], "no_profile")
                self.assertEqual(r_disallowed["error"], "没有可用的生辰")
                self.assertEqual("引用我这条消息" in r_disallowed["note"], is_group)

            # Tarot/IChing with disallowed vs missing `who` also return identical uniform profile_note
            with patch.object(tarot, "draw_tarot", return_value={"question": "", "spread": "single", "spread_zh": "单张指引", "cards": []}):
                t_dis = _call_fortune(contrib.handlers, "tarot", who="小红", spread="single")
                t_mis = _call_fortune(contrib.handlers, "tarot", who="根本不存在的人", spread="single")
                self.assertEqual(t_dis.get("profile_note"), "没有可用的生辰")
                self.assertEqual(t_mis.get("profile_note"), "没有可用的生辰")
                self.assertNotIn("profile_context", t_dis)
                self.assertNotIn("profile_context", t_mis)

            # Allowed profile succeeds
            r_ok = _call_fortune(contrib.handlers, "bazi", who="小刚")
            self.assertTrue(r_ok["ok"])
            self.assertEqual(r_ok["data"]["subject_name"], "小刚")

    def test_group_nickname_change_never_matches_another_profile(self):
        # Add both an unbound profile "小明" and a bound profile for wxid_alice named "小明"
        self._add_profile(_CHAT_GRP, "name:小明", "小明", allow_lookup=False)
        self._add_profile(_CHAT_GRP, "sender:wxid_alice", "小明", allow_lookup=False)

        # Attacker wxid_bob changes their group display name to "小明"
        ctx = _make_ctx(
            self.store,
            chat=_CHAT_GRP,
            is_group=True,
            can_send_images=False,
            live_batch=[{"sender": "wxid_bob", "sender_name": "小明", "text": "@小助 算我的八字", "mentions_me": True}],
        )
        contrib = fortune.build_turn(ctx)
        self.assertIsNone(_call_profile(contrib.handlers, "get")["profile"])
        r = _call_fortune(contrib.handlers, "bazi")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "没有可用的生辰")

    def test_ambiguous_actor_refuses_fortune_and_profile_but_allows_almanac(self):
        self._add_profile(_CHAT_GRP, "sender:wxid_alice", "爱丽丝", allow_lookup=True)
        ambiguous_batch = [
            {"sender": "wxid_alice", "sender_name": "爱丽丝", "text": "帮我抽张塔罗"},
            {"sender": "wxid_bob", "sender_name": "鲍勃", "text": "顺便也帮我算一下"},
        ]
        ctx = _make_ctx(
            self.store,
            chat=_CHAT_GRP,
            is_group=True,
            can_send_images=False,
            live_batch=ambiguous_batch,
        )
        self.assertIsNone(profiles.resolve_actor(ctx))
        contrib = fortune.build_turn(ctx)

        for kind in ("daily", "bazi", "iching", "tarot"):
            res = _call_fortune(contrib.handlers, kind, who="爱丽丝")
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "ambiguous_actor")
            self.assertEqual(res["error"], profiles.AMBIGUOUS_ACTOR_MSG)

        for act in ("get", "save", "delete"):
            res = _call_profile(contrib.handlers, act, birth_date="1995-08-15", calendar="solar")
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "ambiguous_actor")

        # Almanac does NOT depend on personal actor -> works!
        alm = contrib.handlers["almanac"](date="2026-12-19")
        self.assertTrue(alm["ok"])
        self.assertEqual(alm["data"]["date"], "2026-12-19")

        # When one speaker explicitly @-mentions the bot in a multi-speaker batch, actor resolves uniquely
        ctx_at = _make_ctx(
            self.store,
            chat=_CHAT_GRP,
            is_group=True,
            can_send_images=False,
            live_batch=[
                {"sender": "wxid_bob", "sender_name": "鲍勃", "text": "哈哈"},
                {"sender": "wxid_alice", "sender_name": "爱丽丝", "text": "@小助 看我八字", "mentions_me": True},
            ],
        )
        actor = profiles.resolve_actor(ctx_at)
        self.assertIsNotNone(actor)
        self.assertEqual(actor.sender_id, "wxid_alice")

    def test_chat_save_preserves_allow_lookup_and_temp_birth_never_persists(self):
        # Panel creates self profile with allow_lookup=True
        self._add_profile(_CHAT_GRP, "sender:wxid_alice", "爱丽丝", allow_lookup=True)

        ctx = _make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False)
        contrib = fortune.build_turn(ctx)

        # Chat updates own birth date -> must preserve allow_lookup=True!
        saved = _call_profile(
            contrib.handlers,
            "save",
            calendar="solar",
            birth_date="1994-03-20",
            birth_time="09:15",
            gender="female",
            birth_place="杭州",
        )
        self.assertTrue(saved["ok"])
        self.assertIn("忘掉我的八字", saved["note"])
        self.assertIs(saved["profile"]["allow_lookup"], True)
        rows = self.store.list_watch_items(_CHAT_GRP, watcher="fortune")
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0]["params"]["allow_lookup"], True)
        self.assertEqual(rows[0]["params"]["year"], 1994)

        # Temp birth calculation for someone else must NEVER write to watch_items!
        res = _call_fortune(
            contrib.handlers,
            "bazi",
            who="朋友小李",
            calendar="solar",
            birth_date="1992-05-05",
            birth_time="10:00",
            gender="male",
            birth_place="深圳",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["subject_name"], "朋友小李")
        rows_after = self.store.list_watch_items(_CHAT_GRP, watcher="fortune")
        self.assertEqual(len(rows_after), 1)
        self.assertEqual(rows_after[0]["item_key"], "sender:wxid_alice")

        # Delete removes only self profile
        self._add_profile(_CHAT_GRP, "sender:wxid_bob", "鲍勃", allow_lookup=False)
        deleted = _call_profile(contrib.handlers, "delete")
        self.assertTrue(deleted["ok"])
        self.assertTrue(deleted["deleted"])
        rem = self.store.list_watch_items(_CHAT_GRP, watcher="fortune")
        self.assertEqual([r["item_key"] for r in rem], ["sender:wxid_bob"])

    def test_chat_save_preserves_birth_time_enabled_allow_lookup_and_delete_purges_cache(self):
        # Admin creates a disabled profile with allow_lookup=True and stored time 14:30
        wid = self._add_profile(_CHAT_GRP, "sender:wxid_alice", "爱丽丝", allow_lookup=True, hour=14, minute=30, time_known=True)
        self.store.update_watch_item(wid, enabled=False)

        ctx = _make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False)
        contrib = fortune.build_turn(ctx)

        # Updating birth_date with birth_time=None preserves stored 14:30, allow_lookup=True, AND enabled=False!
        saved = _call_profile(
            contrib.handlers,
            "save",
            calendar="solar",
            birth_date="1995-08-16",
            birth_time=None,
        )
        self.assertTrue(saved["ok"])
        self.assertTrue(saved["profile"]["time_known"])
        self.assertEqual((saved["profile"]["hour"], saved["profile"]["minute"]), (14, 30))
        self.assertIs(saved["profile"]["allow_lookup"], True)
        row = self.store.list_watch_items(_CHAT_GRP, watcher="fortune", enabled_only=False)[0]
        self.assertFalse(row["enabled"])
        self.assertIs(row["params"]["allow_lookup"], True)

        # Explicitly passing birth_time="未知" clears time_known to False
        cleared = _call_profile(contrib.handlers, "save", birth_time="未知")
        self.assertTrue(cleared["ok"])
        self.assertFalse(cleared["profile"]["time_known"])
        self.assertIsNone(cleared["profile"]["hour"])

        # An update of a switched-off profile says it can't be used yet, rather than that all is well
        self.assertIs(saved["usable"], False)
        self.assertIn("停用", saved["note"])
        self.assertNotIn("已记住", saved["note"])

    def _deliver_bazi(self, sender: str, *, day: int = 19, **kw):
        """`sender` asks for a chart in the group; the reply and its card go out and are indexed. Returns the result."""
        now = datetime.datetime(2026, 12, day, 14, 0, tzinfo=_TZ_SH).timestamp()
        ctx = _make_ctx(self.store, chat=_CHAT_GRP, is_group=True, now=now, live_batch=[
            {"sender": sender, "sender_name": sender, "text": "@小助 算八字", "mentions_me": True}])
        c = fortune.build_turn(ctx)
        res = _call_fortune(c.handlers, "bazi", **kw)
        self.assertTrue(res["ok"], res)
        _call_card(c.handlers)
        out = TurnOutcome(text="看卡片")
        c.finish(out, False)
        Delivery(self.store, fake_transport(), lambda: {}, lambda: False,
                 lambda chat, rid, at, role, text, is_on: self.store.add_memory_raw(rid, chat, at, role, text),
                 ).deliver(_CHAT_GRP, out.text, images=out.images, on_sent=out.on_delivered)
        return res

    def _db_dump(self) -> str:
        rows = []
        for table in ("messages", "memory_raw_docs", "watcher_state", "watch_items"):
            rows += self.store.db.execute(f"select * from {table}").fetchall()
        return json.dumps(rows, ensure_ascii=False)

    def test_delete_forgets_every_copy_of_the_chart(self):
        wid = self._add_profile(_CHAT_GRP, "sender:wxid_alice", "爱丽丝", allow_lookup=True)
        self._add_profile(_CHAT_GRP, "sender:wxid_bob", "鲍勃", year=1990, month=6, day=6)
        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            for day, asker, kw in ((18, "wxid_alice", {}), (19, "wxid_alice", {}), (19, "wxid_bob", {"who": "爱丽丝"}),
                                   (19, "wxid_bob", {})):
                self._deliver_bazi(asker, day=day, **kw)
        alice = bazi.compute_bazi(profiles.get_self_profile(self.store, _CHAT_GRP, "wxid_alice"), target_year=2026)
        chart = " · ".join(f"{p['label']} {p['gz']}" for p in alice["pillars"][:1])
        before = self._db_dump()
        self.assertIn(chart, before)
        paths = [p for (p,) in self.store.db.execute("select image_path from messages where image_path is not null")]
        self.assertTrue(len(paths) == 4 and all(os.path.exists(p) for p in paths))

        # a dry run changes nothing
        dry = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True, dry_run=True))
        self.assertTrue(_call_profile(dry.handlers, "delete")["deleted"])
        self.assertEqual(self._db_dump(), before)

        c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True))
        self.assertTrue(_call_profile(c.handlers, "delete")["deleted"])
        after = self._db_dump()
        self.assertNotIn(chart, after)
        self.assertNotIn(f"profile:{wid}", self.store.get_state(quota.day_key(_CHAT_GRP, "2026-12-19")).__repr__())
        self.assertIn("已按本人要求删除", after)
        self.assertEqual(sum(os.path.exists(p) for p in paths), 1)  # Bob's own card stays
        self.assertIn("鲍勃", after)
        # the count stays, so deleting buys no extra readings
        self.assertEqual(quota.TurnQuotaTracker(self.store, _CHAT_GRP, "2026-12-19").count_used("wxid_alice", "bazi"), 1)

    def test_panel_delete_forgets_the_chart_too(self):
        wid = self._add_profile(_CHAT_GRP, "sender:wxid_alice", "爱丽丝")
        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            self._deliver_bazi("wxid_alice")
        with patch.object(shared, "get_store", return_value=self.store):
            self.assertEqual(reminders_api.mutate_watch({"action": "delete", "id": wid}), {"ok": True})
            self.assertEqual(reminders_api.mutate_watch({"action": "delete", "id": wid}), {"ok": False})
        self.assertNotIn("四柱：", self._db_dump())

    def test_one_off_birth_never_reaches_the_disk(self):
        with patch.object(webrender, "render_html", side_effect=_fake_rendered) as render:
            self._deliver_bazi("wxid_bob", who="小李", calendar="solar", birth_date="1988-07-10", birth_time="09:30",
                               gender="male", birth_place="深圳南山")
        self.assertIn("1988-07-10", render.call_args.args[0])  # the picture itself shows it
        dump = self._db_dump()
        for leak in ("1988-07-10", "1988", "09:30", "深圳"):
            self.assertNotIn(leak, dump)
        self.assertEqual(self.store.db.execute("select count(*) from messages where image_path is not null").fetchone()[0], 0)
        self.assertIn('\\"unsaved\\": true', dump)  # the chat view says why there is no picture

    def test_a_saved_birth_typed_in_again_is_the_saved_profile(self):
        """The model may read the profile and pass its birth on as if it were a one-off: the card must still carry the
        profile's name and be kept."""
        wid = self._add_profile(_CHAT_GRP, "sender:wxid_alice", "爱丽丝", birth_place="浙江杭州")
        typed = dict(calendar="solar", birth_date="1995-08-15", birth_time="14:30", gender="male", birth_place="杭州")
        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            res = self._deliver_bazi("wxid_alice", **typed)
        self.assertEqual(res["data"]["subject_name"], "爱丽丝")
        path, meta = self.store.db.execute("select image_path, meta from messages where text like '%八字命盘%'").fetchone()
        self.assertTrue(os.path.exists(path))
        self.assertEqual((json.loads(meta)["fortune_subject"], "unsaved" in meta), (f"profile:{wid}", False))

        saved = profiles.get_self_profile(self.store, _CHAT_GRP, "wxid_alice")
        given = lambda **kw: profiles.build_temp_profile(**{**typed, **kw})
        self.assertTrue(profiles.same_birth(given(birth_time=None, gender=None, birth_place=None), saved))
        for other in ({"birth_date": "1995-08-16"}, {"birth_time": "15:30"}, {"gender": "female"}, {"birth_place": "纽约"},
                      {"calendar": "lunar"}):
            self.assertFalse(profiles.same_birth(given(**other), saved), other)

    def test_an_unsaved_birth_of_ones_own_goes_by_the_askers_name(self):
        birth = dict(calendar="solar", birth_date="1990-06-06")
        c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True, live_batch=[
            {"sender": "wxid_bob", "sender_name": "鲍勃", "text": "@小助 算八字", "mentions_me": True}]))
        self.assertEqual(_call_fortune(c.handlers, "bazi", **birth)["data"]["subject_name"], "鲍勃")
        self.assertEqual(_call_fortune(c.handlers, "bazi", who="小李", **birth)["data"]["subject_name"], "小李")

    def test_new_birth_date_needs_its_calendar(self):
        self._add_profile(_CHAT_GRP, "sender:wxid_alice", "爱丽丝", calendar="lunar", month=5, day=6)
        c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True))
        res = _call_profile(c.handlers, "save", birth_date="1990-05-06")
        self.assertEqual((res["ok"], res["code"]), (False, "need_calendar"))
        self.assertEqual(profiles.get_self_profile(self.store, _CHAT_GRP, "wxid_alice")["year"], 1995)
        self.assertTrue(_call_profile(c.handlers, "save", calendar="solar", birth_date="1990-05-06")["profile"]["calendar"] == "solar")

    def test_birth_tools_are_logged_without_arguments(self):
        c = fortune.build_turn(_make_ctx(self.store))
        wrapped = reply_steps.ReplySteps("c").wrap(c.handlers)
        self.assertEqual({n for n, fn in wrapped.items() if fn.private}, {"fortune", "birth_profile", "fortune_card"})

    def test_duplicate_rename_raises_readable_value_error(self):
        id1 = self._add_profile(_CHAT_GRP, "name:小明", "小明")
        id2 = self._add_profile(_CHAT_GRP, "name:小红", "小红")
        self.assertNotEqual(id1, id2)
        with self.assertRaisesRegex(ValueError, "该成员或姓名的记录已存在"):
            self.store.update_watch_item(id2, item_key="name:小明", label="小明")

    def test_lookup_by_at_mention_and_member_aliases_in_group(self):
        self._add_profile(_CHAT_GRP, "sender:wxid_guyuan", "顾远舟", allow_lookup=False, year=1991, month=3, day=14)
        self._add_profile(_CHAT_GRP, "sender:wxid_tang", "林小满", allow_lookup=True, year=1993, month=11, day=8,
                          gender="female", birth_place="江苏苏州")

        aliases = {
            "wxid_guyuan": ("阿远",),
            "wxid_tang": ("汤圆圆子（圆🍡）", "汤圆圆子", "圆🍡"),
        }
        member_names = lambda uid: aliases.get(uid, ())

        # 1. A batch of two messages with @汤圆圆子 in msg 1 and @小助手 in msg 2
        batch = [
            {"sender": "wxid_guyuan", "sender_name": "阿远", "text": "算算@汤圆圆子\u2005的 2027 运势",
             "mentioned_ids": ["wxid_tang"], "at_others": True},
            {"sender": "wxid_guyuan", "sender_name": "阿远", "text": "@小助手\u2005", "mentions_me": True},
        ]
        # Works both WITH member_names and WITHOUT member_names (pure mentioned_ids)
        for mn in (member_names, None):
            ctx = _make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False,
                            live_batch=batch, member_names=mn, bot_names=("小助手",))
            contrib = fortune.build_turn(ctx)
            for who_q in ("汤圆圆子", "@汤圆圆子", "＠汤圆圆子"):
                r = _call_fortune(contrib.handlers, "bazi", who=who_q)
                self.assertTrue(r["ok"], f"mn={mn is not None} who={who_q}: {r}")
                self.assertEqual(r["data"]["subject_name"], "林小满")
            d = _call_fortune(contrib.handlers, "daily", who="@汤圆圆子")
            self.assertTrue(d["ok"])
            with patch.object(tarot, "draw_tarot", return_value={"question": "", "spread": "single", "spread_zh": "单张指引", "cards": []}):
                t = _call_fortune(contrib.handlers, "tarot", who="汤圆圆子", spread="single")
                self.assertEqual(t["profile_context"]["name"], "林小满")

        # 2. Without @-mention: matches bound member WeChat nickname, group nickname, combined label, and self nickname
        plain_batch = [{"sender": "wxid_guyuan", "sender_name": "阿远", "text": "@小助手 算算运势", "mentions_me": True}]
        ctx_plain = _make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False,
                              live_batch=plain_batch, member_names=member_names, bot_names=("小助手",))
        c_plain = fortune.build_turn(ctx_plain)
        for who_q in ("林小满", "汤圆圆子", "圆🍡", "汤圆圆子（圆🍡）"):
            r = _call_fortune(c_plain.handlers, "daily", who=who_q)
            self.assertTrue(r["ok"], who_q)
            self.assertEqual(r["data"]["subject_name"], "林小满")
        # Caller's own profile matches by own WeChat nickname even when allow_lookup=False
        self_r = _call_fortune(c_plain.handlers, "daily", who="阿远")
        self.assertTrue(self_r["ok"])
        self.assertEqual(self_r["data"]["subject_name"], "顾远舟")

        # 3. Sender's private remark in @-mention (unknown to bot contacts) still resolves via mentioned_ids
        remark_batch = [
            {"sender": "wxid_guyuan", "sender_name": "阿远", "text": "算算@饭搭子\u2005的运势 @小助手\u2005",
             "mentioned_ids": ["wxid_tang"], "mentions_me": True, "at_others": True},
        ]
        c_remark = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False,
                                                live_batch=remark_batch, member_names=member_names,
                                                bot_names=("小助手",)))
        r_remark = _call_fortune(c_remark.handlers, "daily", who="饭搭子")
        self.assertTrue(r_remark["ok"])
        self.assertEqual(r_remark["data"]["subject_name"], "林小满")

        # 4. Bare '@' and bot name must never falsely match self or mentioned member
        for bad_who in ("@", "＠", "小助手", "@小助手"):
            r_bad = _call_fortune(c_remark.handlers, "daily", who=bad_who)
            self.assertFalse(r_bad["ok"], bad_who)
            self.assertEqual(r_bad["error"], profiles.NO_PROFILE_MSG)

    def test_at_mention_privacy_disambiguation_and_no_hijack(self):
        self._add_profile(_CHAT_GRP, "sender:wxid_priv", "秘名", allow_lookup=False, year=1994, month=1, day=1)
        self._add_profile(_CHAT_GRP, "sender:wxid_pub1", "公甲", allow_lookup=True, year=1995, month=2, day=2)
        self._add_profile(_CHAT_GRP, "sender:wxid_pub2", "公乙", allow_lookup=True, year=1996, month=3, day=3)

        aliases = {
            "wxid_priv": ("同名",),
            "wxid_pub1": ("同名", "汤圆圆子"),
            "wxid_pub2": ("同名",),
        }
        member_names = lambda uid: aliases.get(uid, ())

        # 1. @-mentioning private wxid_priv must NOT leak existence and must NOT fall through to public wxid_pub1/2
        priv_batch = [{"sender": "wxid_asker", "sender_name": "提问人", "text": "@小助手\u2005 算算@同名\u2005",
                       "mentioned_ids": ["wxid_priv"], "mentions_me": True, "at_others": True}]
        c_priv = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False,
                                              live_batch=priv_batch, member_names=member_names, bot_names=("小助手",)))
        r_priv = _call_fortune(c_priv.handlers, "daily", who="同名")

        ghost_batch = [{"sender": "wxid_asker", "sender_name": "提问人", "text": "@小助手\u2005 算算@同名\u2005",
                        "mentioned_ids": ["wxid_nonexistent"], "mentions_me": True, "at_others": True}]
        c_ghost = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False,
                                               live_batch=ghost_batch, member_names=member_names, bot_names=("小助手",)))
        r_ghost = _call_fortune(c_ghost.handlers, "daily", who="同名")
        self.assertEqual(r_priv, r_ghost)
        self.assertFalse(r_priv["ok"])
        self.assertEqual(r_priv["error"], profiles.NO_PROFILE_MSG)

        # 2. Duplicate public nickname without @-mention -> ambiguous; with @-mention -> uniquely resolved
        plain_batch = [{"sender": "wxid_asker", "sender_name": "提问人", "text": "@小助手 算算同名", "mentions_me": True}]
        c_amb = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False,
                                             live_batch=plain_batch, member_names=member_names, bot_names=("小助手",)))
        r_amb = _call_fortune(c_amb.handlers, "daily", who="同名")
        self.assertFalse(r_amb["ok"])
        self.assertEqual(r_amb["error"], profiles.AMBIGUOUS_PROFILE_MSG)

        disamb_batch = [{"sender": "wxid_asker", "sender_name": "提问人", "text": "@小助手\u2005 算算@同名\u2005",
                         "mentioned_ids": ["wxid_pub2"], "mentions_me": True, "at_others": True}]
        c_dis = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False,
                                             live_batch=disamb_batch, member_names=member_names, bot_names=("小助手",)))
        r_dis = _call_fortune(c_dis.handlers, "daily", who="同名")
        self.assertTrue(r_dis["ok"])
        self.assertEqual(r_dis["data"]["subject_name"], "公乙")

        # 3. Passing @-mention of wxid_pub1 in the same message must NOT hijack lookup for an unmentioned person
        hijack_batch = [
            {"sender": "wxid_asker", "sender_name": "提问人",
             "text": "@汤圆圆子\u2005 你看，@小助手\u2005 算算周宁和@手打周宁 的八字",
             "mentioned_ids": ["wxid_pub1"], "mentions_me": True, "at_others": True},
        ]
        c_hijack = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False,
                                                live_batch=hijack_batch, member_names=member_names, bot_names=("小助手",)))
        for who_other in ("周宁", "@手打周宁"):
            r_other = _call_fortune(c_hijack.handlers, "daily", who=who_other)
            self.assertFalse(r_other["ok"], who_other)
            self.assertEqual(r_other["error"], profiles.NO_PROFILE_MSG)

        # 4. Unbound allow_lookup=True profile still matches even when someone @-mentions a member with that name
        self._add_profile(_CHAT_GRP, "name:未绑定甲", "未绑定甲", allow_lookup=True, year=1997, month=4, day=4)
        unbound_batch = [{"sender": "wxid_asker", "sender_name": "提问人", "text": "@小助手\u2005 算算@未绑定甲\u2005",
                          "mentioned_ids": ["wxid_unbound_member"], "mentions_me": True, "at_others": True}]
        c_unb = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False,
                                             live_batch=unbound_batch, member_names=member_names, bot_names=("小助手",)))
        r_unb = _call_fortune(c_unb.handlers, "daily", who="未绑定甲")
        self.assertTrue(r_unb["ok"])
        self.assertEqual(r_unb["data"]["subject_name"], "未绑定甲")

    def _who(self, who, text, ids, aliases=None, **ev):
        """(subject name, error) of looking `who` up for one message of wxid_asker."""
        prof, err = profiles.lookup_profile(
            self.store, _CHAT_GRP, "wxid_asker", who, member_names=lambda u: (aliases or {}).get(u, ()), bot_names=("小助",),
            events=[{"sender": "wxid_asker", "text": text, "mentioned_ids": ids, "mentions_me": True, **ev}])
        return prof and prof["name"], err

    def test_mentions_the_bot_cannot_tell_apart_never_pick_someone_else(self):
        for sid, name in (("a", "甲档"), ("b", "乙档"), ("c", "备注甲")):
            self._add_profile(_CHAT_GRP, f"sender:{sid}", name, allow_lookup=True)
        unresolved = (None, profiles.UNRESOLVED_MENTION_MSG)
        # two remarks only the sender knows: asked again, never member c whose profile happens to have that name
        two = "@小助\u2005 算算@备注甲\u2005和@备注乙\u2005"
        self.assertEqual(self._who("备注甲", two, ["a", "b"]), unresolved)
        self.assertEqual(self._who("备注乙", two, ["a", "b"]), unresolved)
        # the answer is the same without any profile behind it
        self.assertEqual(self._who("备注甲", two, ["x", "y"]), unresolved)
        # one of the two known: the other one is who is left
        self.assertEqual(self._who("备注甲", two, ["a", "b"], {"b": ("备注乙",)}), ("甲档", ""))
        # the bot itself under a remark of the sender's
        self.assertEqual(self._who("备注甲", "@算命的\u2005 算算@备注甲\u2005", ["a"]), ("甲档", ""))
        # mentions that lost WeChat's U+2005
        self.assertEqual(self._who("备注甲", "@小助 算算@备注甲 和@备注乙 的", ["a", "b"]), unresolved)
        self.assertEqual(self._who("备注甲", "@小助 算算@备注甲 的", ["a"]), ("甲档", ""))

    def test_name_typed_after_an_at_sign_is_not_the_member_mentioned_beside_it(self):
        self._add_profile(_CHAT_GRP, "sender:red", "大红档", allow_lookup=True)
        text = "@小助\u2005算算@小明 的八字，@红红\u2005你也看看"
        self.assertEqual(self._who("小明", text, ["red"], {"red": ("大红",)}), (None, profiles.NO_PROFILE_MSG))
        self.assertEqual(self._who("红红", text, ["red"], {"red": ("大红",)}), ("大红档", ""))
        self.assertEqual(self._who("小明", text.replace("\u2005", " "), ["red"], {"red": ("大红",)}),
                         (None, profiles.UNRESOLVED_MENTION_MSG))
        self._add_profile(_CHAT_GRP, "name:小明", "小明", allow_lookup=True)
        self.assertEqual(self._who("小明", text, ["red"], {"red": ("大红",)}), ("小明", ""))

    def test_nickname_that_reads_as_myself_and_combined_labels(self):
        self._add_profile(_CHAT_GRP, "sender:wxid_asker", "提问人档")
        self._add_profile(_CHAT_GRP, "sender:a", "甲档", allow_lookup=True)
        self._add_profile(_CHAT_GRP, "sender:b", "乙档", allow_lookup=True)
        self.assertEqual(self._who("自己", "@小助\u2005算算@自己\u2005", ["a"], {"a": ("自己",)}), ("甲档", ""))
        for who, text in (("自己", "@小助\u2005算算我自己，@小红\u2005也来"), ("我", "@小助\u2005算算我和@小红\u2005"), (None, "@小红\u2005")):
            self.assertEqual(self._who(who, text, ["a"], {"a": ("小红",)}), ("提问人档", ""))
        # tarot looks the same person up
        c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True, can_send_images=False, bot_names=("小助",),
                                         member_names=lambda u: {"a": ("自己",)}.get(u, ()), live_batch=[
            {"sender": "wxid_asker", "text": "@小助\u2005算算@自己\u2005", "mentioned_ids": ["a"], "mentions_me": True}]))
        self.assertEqual(_call_fortune(c.handlers, "tarot", who="自己")["profile_context"]["name"], "甲档")
        self.assertEqual(_call_fortune(c.handlers, "tarot")["profile_context"]["name"], "提问人档")
        # who written the way the history names people: the @ still tells two of the same name apart
        same = {"a": ("王芳（小姨）", "王芳", "小姨"), "b": ("王芳（小姨）", "王芳", "小姨")}
        self.assertEqual(self._who("王芳（小姨）", "@小助\u2005算算@小姨\u2005", ["b"], same), ("乙档", ""))

    def test_slow_member_names_stop_at_the_budget(self):
        for i in range(5):
            self._add_profile(_CHAT_GRP, f"sender:m{i}", f"档{i}", allow_lookup=True)
        clock, asked = [100.0], []

        def slow(uid):
            asked.append(uid)
            clock[0] += 4
            return ()
        with patch.object(profiles.time, "monotonic", side_effect=lambda: clock[0]):
            prof, err = profiles.lookup_profile(self.store, _CHAT_GRP, "wxid_asker", "某人", member_names=slow)
        self.assertEqual((prof, err, len(asked)), (None, profiles.NO_PROFILE_MSG, 2))

    def test_long_member_label_still_saves_a_profile(self):
        own, nick = "很长的微信名字一二三四五六七八九", "很长的群里昵称一二三四五六七八九"
        for label, saved in ((f"{own}（{nick}）", own), ("长" * 40, "长" * 32), ("王芳（小姨）", "王芳（小姨）")):
            c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, is_group=True, live_batch=[
                {"sender": f"wxid_{len(label)}", "sender_name": label, "text": "@小助 记住我的生辰", "mentions_me": True}]))
            res = _call_profile(c.handlers, "save", calendar="solar", birth_date="1990-01-01")
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["profile"]["name"], saved)
            self.assertTrue(_call_fortune(c.handlers, "daily", who=label, calendar="solar", birth_date="1990-01-01")["ok"])
            with self.assertRaises(ValueError):  # a name they chose is never cut behind their back
                profiles.normalize_watch_item("", "长" * 33, {"calendar": "solar", "birth_date": "1990-01-01"})

    def test_forgetting_a_birth_clears_it_from_long_term_memory(self):
        st = self.store
        self._add_profile(_CHAT_GRP, "sender:wxid_alice", "爱丽丝", year=1990, month=1, day=1)  # 农历己巳年十二月初五
        said = "爱丽丝：记住我的生辰，1990年1月1日 10:00"
        mid = st.add(_CHAT_GRP, "user", said, at=1.0)
        st.add_memory_raw(mid, _CHAT_GRP, 1.0, "user", said)
        gone = [st.add_fact(_CHAT_GRP, "member", c, subject=s) for s, c in (
            ("爱丽丝", "生日是1月1日"), ("", "爱丽丝 1990-01-01 上午10点出生"), ("小艾", "农历1989年腊月初五出生"))]
        st.update_fact(gone[1], status="archived")
        kept = [st.add_fact(_CHAT_GRP, "member", c, subject=s) for s, c in (
            ("爱丽丝", "喜欢喝美式"), ("鲍勃", "生日是1月1日"), ("", "1990-01-10 建群"))]
        other = st.add_fact("other@chatroom", "member", "1990-01-01 出生", subject="爱丽丝")
        st.add_episode(_CHAT_GRP, 0, 1, "2026-12-18", "爱丽丝算八字", "爱丽丝1990/1/1 10:00出生，排了八字；鲍勃订了1月1日的票")
        st.add_episode(_CHAT_GRP, 1, 2, "2026-12-19", "订票", "鲍勃订了1月1日的票")

        dry = fortune.build_turn(_make_ctx(st, chat=_CHAT_GRP, is_group=True, dry_run=True))
        before = self._db_dump()
        _call_profile(dry.handlers, "delete")
        self.assertEqual(self._db_dump(), before)

        c = fortune.build_turn(_make_ctx(st, chat=_CHAT_GRP, is_group=True, member_names=lambda u: ("爱丽丝（小艾）",)))
        self.assertIn("长期记忆", _call_profile(c.handlers, "delete")["note"])
        self.assertEqual({f["id"] for f in st.list_facts(_CHAT_GRP, status=None)}, set(kept))
        self.assertEqual([f["id"] for f in st.list_facts("other@chatroom")], [other])
        late, early = st.list_episodes(_CHAT_GRP)
        self.assertEqual(late["summary"], "鲍勃订了1月1日的票")
        self.assertNotIn("1990", early["summary"])
        self.assertNotIn("10:00", early["summary"])
        self.assertIn("排了八字", early["summary"])
        raw = st.unextracted_raw(_CHAT_GRP)[0]["text"]  # a later extraction must not learn it again
        self.assertTrue(raw.startswith("爱丽丝：记住我的生辰") and "1990" not in raw and "10:00" not in raw, raw)
        self.assertEqual(st.db.execute("select text from messages where id = ?", (mid,)).fetchone()[0], said)

    def test_panel_delete_clears_long_term_memory_too(self):
        wid = self._add_profile(_CHAT_GRP, "sender:wxid_alice", "爱丽丝", calendar="lunar", year=1990, month=5, day=20,
                                is_leap=True)  # 公历 1990-07-12
        for c in ("农历1990年闰五月二十出生", "1990年7月12日出生", "生日五月二十"):
            self.store.add_fact(_CHAT_GRP, "member", c, subject="爱丽丝")
        with patch.object(shared, "get_store", return_value=self.store):
            reminders_api.mutate_watch({"action": "delete", "id": wid})
        self.assertEqual(self.store.list_facts(_CHAT_GRP, status=None), [])

    def test_pipeline_wires_member_aliases_into_fortune_turn(self):
        self._add_profile(_CHAT_GRP, "sender:wxid_tang", "林小满", allow_lookup=True, year=1993, month=11, day=8,
                          gender="female", birth_place="江苏苏州")
        contacts = SimpleNamespace(
            member_aliases=lambda room, uid: ("汤圆圆子",) if (room, uid) == (_CHAT_GRP, "wxid_tang") else (),
        )
        tr = fake_transport(contacts=contacts, my_names=lambda: {"小助手"})
        cfg = {
            **_default_config(),
            "fortune": {**fortune.DEFAULTS, "send_card": False},
            "chat_profiles": {_CHAT_GRP: {"plugins": {"fortune": True}}},
        }
        pipe = Pipeline(cfg, self.store, tr)
        seen: dict[str, dict] = {}

        def fake_reply(lcfg, history, **kw):
            handlers = kw["tool_handlers"]
            seen["res"] = _call_fortune(handlers, "daily", who="汤圆圆子")
            return "已算好"

        with patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply):
            sent = pipe._run_turn(
                _CHAT_GRP, cfg["llm"], config.resolve_chat_profiles(cfg), [],
                live=[{"sender": "wxid_guyuan", "sender_name": "阿远", "text": "@小助手 算算汤圆圆子今日运势",
                       "mentions_me": True}],
                group=True, addressed=True, now=datetime.datetime(2026, 12, 19, 14, 0, tzinfo=_TZ_SH).timestamp(),
                tz=_TZ_SH, providers=[p for p in features.reply_features() if p.id == "fortune"],
            )
        self.assertTrue(sent)
        self.assertTrue(seen["res"]["ok"])
        self.assertEqual(seen["res"]["data"]["subject_name"], "林小满")

    def test_a_reading_is_not_sent_when_the_model_backs_out(self):
        """Aimed at the bot without an @: it may draw and then answer [不回], in a chat that has no other plugin on."""
        cfg = {**_default_config(), "chat_profiles": {_CHAT_GRP: {"plugins": {"fortune": True}}}}
        sent = []
        pipe = Pipeline(cfg, self.store, fake_transport(
            can_send_images=True, send_text=lambda *a, **k: sent.append(a), send_image=lambda *a, **k: sent.append(a)))

        def generate(*_a, handlers=None, **_k):
            res = _call_fortune(handlers, "tarot", question="顺不顺")
            self.assertTrue(res["ok"], res)
            return SimpleNamespace(items=[], text="[不回]")

        with patch("wxbot.app.prompts.ai.generate", side_effect=generate), \
             patch.object(webrender, "render_html", side_effect=_fake_rendered) as drawn:
            said = pipe._run_turn(
                _CHAT_GRP, cfg["llm"], config.resolve_chat_profiles(cfg), [], group=True, addressed=False, auto="bot",
                live=[{"sender": "wxid_guyuan", "sender_name": "阿远", "text": "那再抽一张？算了"}],
                now=datetime.datetime(2026, 12, 19, 14, 0, tzinfo=_TZ_SH).timestamp(), tz=_TZ_SH,
                providers=[p for p in features.reply_features() if p.id == "fortune"])
        self.assertEqual((said, sent, drawn.call_count), (False, [], 0))


class TestQuotaAndDelivery(unittest.TestCase):
    def setUp(self):
        _, self.store = temp_store(self)
        self.self_prof_params = {
            "name": "爱丽丝",
            "sender_id": _CHAT_1V1,
            "allow_lookup": False,
            "calendar": "solar",
            "year": 1995,
            "month": 8,
            "day": 15,
            "is_leap": False,
            "hour": 14,
            "minute": 30,
            "time_known": True,
            "gender": "female",
            "birth_place": "上海",
            "source": "chat",
        }
        self.store.upsert_watch_item(
            _CHAT_1V1, profiles.WATCHER, f"sender:{_CHAT_1V1}",
            label="爱丽丝", params=self.self_prof_params, enabled=True,
        )

    def _delivery(self, transport=None, *, dry_run: bool = False) -> Delivery:
        t = transport or fake_transport()
        return Delivery(
            self.store,
            t,
            lambda: {"pending_ttl_seconds": 300},
            lambda: False,
            lambda *_a, **_k: None,
            dry_run=dry_run,
        )

    def test_multithreaded_update_state_loses_zero_draws(self):
        """Concurrent commits (e.g. flush_pending + new replies) under Store.lock lose zero updates."""
        n_threads = 8
        per_thread = 10
        errors: list[BaseException] = []
        barrier = threading.Barrier(n_threads)

        def worker(tid: int):
            try:
                barrier.wait()
                for i in range(per_thread):
                    tr = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19")
                    rid = tr.stage_draw("wxid_alice", "tarot", {"question": f"t{tid}-{i}", "payload": {}})
                    tr.commit_drawn()
                    if i % 2 == 0:
                        tr.mark_card_sent("wxid_alice", "tarot", rid)
            except BaseException as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        self.assertEqual(errors, [])
        tr_check = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19")
        draws = tr_check.existing_draws("wxid_alice", "tarot")
        self.assertEqual(len(draws), n_threads * per_thread)
        self.assertEqual(sum(1 for d in draws if d["card_sent"]), n_threads * (per_thread // 2))

    def test_same_turn_multi_draw_and_4th_draw_returns_existing(self):
        cfg = _base_cfg(_CHAT_1V1, fortune_global={"daily_limit": 3, "send_card": False})
        ctx = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=False)
        contrib = fortune.build_turn(ctx)

        r1 = _call_fortune(contrib.handlers, "tarot", question="q1", spread="single")
        r2 = _call_fortune(contrib.handlers, "tarot", question="q2", spread="single")
        r3 = _call_fortune(contrib.handlers, "tarot", question="q3", spread="single")
        self.assertEqual([r1["used_today"], r2["used_today"], r3["used_today"]], [1, 2, 3])
        self.assertFalse(r1.get("limit_reached"))
        self.assertFalse(r3.get("limit_reached"))

        # 4th draw in the SAME turn sees pending count == 3 and refuses to redraw!
        r4 = _call_fortune(contrib.handlers, "tarot", question="q4", spread="single")
        self.assertTrue(r4["ok"])
        self.assertTrue(r4["limit_reached"])
        self.assertEqual(len(r4["existing"]), 3)
        self.assertEqual([e["question"] for e in r4["existing"]], ["q1", "q2", "q3"])

        # Commit via finish + delivery, then verify next turn's 4th draw also returns existing
        outcome = TurnOutcome(text="解盘完成")
        contrib.finish(outcome, False)
        self._delivery().deliver(_CHAT_1V1, outcome.text, images=outcome.images, on_sent=outcome.on_delivered)

        ctx2 = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=False)
        contrib2 = fortune.build_turn(ctx2)
        r_next = _call_fortune(contrib2.handlers, "tarot", question="q5", spread="single")
        self.assertTrue(r_next["limit_reached"])
        self.assertEqual(len(r_next["existing"]), 3)

    def test_bazi_same_day_cache_hit_consumes_zero_extra_quota(self):
        cfg = _base_cfg(_CHAT_1V1, fortune_global={"daily_limit": 1, "send_card": True})
        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            ctx1 = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
            c1 = fortune.build_turn(ctx1)
            r1 = _call_fortune(c1.handlers, "bazi")
            self.assertTrue(r1["ok"])
            self.assertFalse(r1["cached"])
            self.assertTrue(r1["card_ready"])
            self.assertTrue(_call_card(c1.handlers)["card_attached"])
            out1 = TurnOutcome(text="你的八字如下")
            c1.finish(out1, False)
            self._delivery().deliver(_CHAT_1V1, out1.text, images=out1.images, on_sent=out1.on_delivered)

            # Turn 2: same person same day -> cache hit, card already sent, 0 extra quota, no card re-rendered!
            render_calls = []
            with patch.object(cards, "render_card", side_effect=lambda *a, **k: render_calls.append(a)):
                ctx2 = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
                c2 = fortune.build_turn(ctx2)
                r2 = _call_fortune(c2.handlers, "bazi")
                self.assertTrue(r2["ok"])
                self.assertTrue(r2["cached"])
                self.assertTrue(r2["card_already_sent"])
                self.assertFalse(r2["card_ready"])
                c2.finish(TurnOutcome(text="接着说"), False)
                self.assertEqual(render_calls, [])
                self.assertEqual(r2["data"]["pillars"], r1["data"]["pillars"])

            # Different birth (temp for 李四) exceeds daily_limit=1 -> limit_reached WITHOUT leaking Alice's full payload!
            ctx3 = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
            c3 = fortune.build_turn(ctx3)
            r3 = _call_fortune(c3.handlers, "bazi", who="李四", calendar="solar", birth_date="1990-01-01", birth_time="08:00")
            self.assertTrue(r3["limit_reached"])
            self.assertIs(r3["same_subject_found"], False)
            self.assertEqual(r3["requested_subject"], "李四")
            self.assertNotIn("existing", r3)
            self.assertFalse(r3["card_ready"])
            self.assertEqual(r3["existing_subjects"], ["爱丽丝"])
            self.assertNotIn("pillars", json.dumps(r3, ensure_ascii=False))
            self.assertIn("未为「李四」排盘", r3["note"])
            self.assertIn("切勿把今天给其他人排的盘套用到此人身上", r3["note"])

    def test_bazi_reads_the_year_asked_about(self):
        c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1, can_send_images=False))
        this_year = _call_fortune(c.handlers, "bazi")
        next_year = _call_fortune(c.handlers, "bazi", year=2027)
        self.assertEqual((this_year["data"]["liunian"]["year"], this_year["data"]["liunian"]["gz"]), (2026, "丙午"))
        self.assertEqual((next_year["data"]["liunian"]["year"], next_year["data"]["liunian"]["gz"]), (2027, "丁未"))
        self.assertTrue(next_year["cached"])  # the same chart, at no extra cost
        self.assertEqual(next_year["data"]["pillars"], this_year["data"]["pillars"])
        self.assertFalse(_call_fortune(c.handlers, "bazi", year=3000)["ok"])

    def test_bazi_cache_subject_key_isolation_for_identical_birth_data(self):
        cfg = _base_cfg(_CHAT_1V1, fortune_global={"daily_limit": 3, "send_card": False})
        ctx = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=False)
        c = fortune.build_turn(ctx)

        r_zs = _call_fortune(c.handlers, "bazi", who="张三", calendar="solar", birth_date="1995-08-15", birth_time="14:30", gender="male", birth_place="上海")
        r_ls = _call_fortune(c.handlers, "bazi", who="李四", calendar="solar", birth_date="1995-08-15", birth_time="14:30", gender="male", birth_place="上海")
        self.assertFalse(r_zs["cached"])
        self.assertFalse(r_ls["cached"])
        self.assertEqual(r_zs["data"]["subject_name"], "张三")
        self.assertEqual(r_ls["data"]["subject_name"], "李四")
        self.assertEqual(r_ls["used_today"], 2)

        # Re-querying 张三 hits 张三's cache without consuming a 3rd draw
        r_zs2 = _call_fortune(c.handlers, "bazi", who="张三", calendar="solar", birth_date="1995-08-15", birth_time="14:30", gender="male", birth_place="上海")
        self.assertTrue(r_zs2["cached"])
        self.assertEqual(r_zs2["data"]["subject_name"], "张三")

    def test_midnight_crossing_commit_never_deletes_newer_day_key(self):
        """A turn started on 12-19 committing after 12-20 already exists must NOT wipe 12-20."""
        tr_old = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19")
        tr_old.stage_draw(_CHAT_1V1, "tarot", {"question": "23:59 draw", "payload": {}})

        # Meanwhile 12-20 already committed a draw (and 12-18 existed earlier)
        self.store.set_state(quota.day_key(_CHAT_1V1, "2026-12-18"), {"date": "2026-12-18", "actors": {}})
        tr_new = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-20")
        tr_new.stage_draw(_CHAT_1V1, "tarot", {"question": "00:01 draw", "payload": {}})
        tr_new.commit_drawn()
        self.assertIsNone(self.store.get_state(quota.day_key(_CHAT_1V1, "2026-12-18")))

        # Now the late 12-19 turn finishes and commits after midnight!
        tr_old.commit_drawn()
        self.assertIsNotNone(self.store.get_state(quota.day_key(_CHAT_1V1, "2026-12-20")))
        self.assertEqual(
            quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-20").count_used(_CHAT_1V1, "tarot"),
            1,
        )

    def test_render_oserror_and_unexpected_exception_never_charge_phantom_draw(self):
        cfg = _base_cfg(_CHAT_1V1, fortune_global={"daily_limit": 3, "send_card": True})
        # A: the tool call finds no picture can be drawn, and tells the model to write the reading out
        with patch.object(webrender, "render_html", side_effect=OSError("disk full")):
            c1 = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg))
            self.assertTrue(_call_fortune(c1.handlers, "tarot", question="disk full", spread="single")["card_ready"])
            r1 = _call_card(c1.handlers)
            self.assertEqual((r1["ok"], r1["card_attached"]), (True, False))
            self.assertIn("写进文字回复", r1["note"])
            out1 = TurnOutcome(text="完整解读")
            c1.finish(out1, False)
            self.assertEqual((out1.text, out1.images), ("完整解读", []))

        # B: an unexpected crash while drawing in finish() costs the picture, never the reply
        with patch.object(cards, "render_card", side_effect=OSError("injected crash")):
            c2 = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg))
            _call_fortune(c2.handlers, "tarot", question="boom", spread="single")
            out2 = TurnOutcome(text="牌意如下")
            c2.finish(out2, False)
            self.assertEqual((out2.text, out2.images), ("牌意如下", []))
            # nothing but the picture's marker: the result goes out in words instead of an empty reply
            c3 = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg))
            _call_fortune(c3.handlers, "tarot", question="boom", spread="single")
            out3 = TurnOutcome(text="[图片]")
            c3.finish(out3, False)
            self.assertTrue(out3.text.startswith("【塔罗牌阵】"))
        self.assertEqual(quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").count_used(_CHAT_1V1, "tarot"), 0)

    def test_reading_is_on_the_card_and_in_the_history(self):
        cfg = _base_cfg(_CHAT_1V1)
        with patch.object(webrender, "render_html", side_effect=_fake_rendered) as render:
            # the model writes the reading through fortune_card
            c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg))
            self.assertIn("fortune_card", [s["name"] for s in c.specs])
            self.assertFalse(_call_card(c.handlers)["ok"])  # nothing computed yet
            _call_fortune(c.handlers, "tarot", question="换工作")
            render.assert_not_called()  # drawn only once there is a reading
            self.assertFalse(_call_card(c.handlers, sections=[])["ok"])
            self.assertTrue(_call_card(c.handlers)["card_attached"])
            self.assertFalse(_call_card(c.handlers)["ok"])  # one card a reply
            self.assertIn("之前铺的路开始见效。", render.call_args.args[0])
            self.assertIn("<b>指引</b>", render.call_args.args[0])
            out = TurnOutcome(text="抽好了")
            c.finish(out, False)
            self.assertEqual(render.call_count, 1)
            self.assertIn("指引：这周先定下一件最重要的事。", out.images[0].history_text)
            self.assertIn("指引：这周先定下一件最重要的事。", out.images[0].fallback_text)
            self.assertIn("之前铺的路开始见效。", out.images[0].fallback_text)

    def _skipped_card_call(self, text: str, compute, *, render=_fake_rendered):
        """A reply that never called fortune_card: (its outcome, the html drawn)."""
        with patch.object(webrender, "render_html", side_effect=render) as r:
            c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1))
            compute(c.handlers)
            out = TurnOutcome(text=text)
            c.finish(out, False)
        return out, r.call_args.args[0]

    _FULL = ("过去：权杖在你手里放了很久，有话想说却一直停在原地，怕一开口就改变关系。\n"
             "现在：情绪压着没讲，对方多半只觉得你变冷了，并不知道原因。\n"
             "建议：这周先发一条简单的问候。")

    def test_full_reading_in_the_text_moves_onto_the_card(self):
        tarot_draw = lambda h: _call_fortune(h, "tarot", question="和朋友")  # noqa: E731
        out, doc = self._skipped_card_call(self._FULL, tarot_draw)
        self.assertEqual(out.text, "牌抽好了，解读都在图里。")
        self.assertIn("<h3>过去</h3>", doc)
        self.assertIn("并不知道原因。", doc)
        self.assertIn("这周先发一条简单的问候。", doc)
        self.assertEqual(out.images[0].fallback_text, self._FULL)

        # the picture can't be drawn: the text stays whole
        out, _ = self._skipped_card_call(self._FULL, tarot_draw, render=webrender.RenderError("busy"))
        self.assertEqual((out.text, out.images), (self._FULL, []))

    def test_other_text_stays_text_beside_a_plain_chart(self):
        tarot_draw = lambda h: _call_fortune(h, "tarot", question="和朋友")  # noqa: E731

        def two_results(h):
            tarot_draw(h)
            _call_fortune(h, "iching", question="也起一卦")

        cases = {
            "a remark": ("抽好啦，看图～", tarot_draw),
            "more paragraphs than a card holds": ("\n".join(["这一段说的是眼下的处境和接下来可以怎么做。"] * 7), tarot_draw),
            "a paragraph a card would cut": ("这一段很长。" * 50, tarot_draw),
            "a link": (self._FULL + "\nhttps://example.com", tarot_draw),
            "about two results": (self._FULL, two_results),
        }
        for name, (text, compute) in cases.items():
            with self.subTest(name):
                out, doc = self._skipped_card_call(text, compute)
                self.assertEqual(out.text, text)
                self.assertEqual(len(out.images), 1)
                self.assertNotIn('class="reading"', doc)
                self.assertEqual(out.images[0].fallback_text, "")

    def test_reading_sent_instead_of_a_lone_picture_counts_once(self):
        """The reply was only the picture's marker, so the picture is all there is to send."""
        def used():
            return quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").existing_draws(_CHAT_1V1, "tarot")

        def reply():
            c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1, cfg=_base_cfg(_CHAT_1V1, fortune_global={"daily_limit": 20})))
            _call_fortune(c.handlers, "tarot", question="q")
            _call_card(c.handlers)
            out = TurnOutcome(text="[图片]")
            c.finish(out, False)
            self.assertEqual(out.text, "")
            return out

        state = {"image": None, "text": None, "texts": []}

        def send_image(*_a, **_k):
            if state["image"]:
                raise state["image"]
            return {"client_msg_id": "i", "new_msg_id": 1, "detail": "ok"}

        def send_text(_c, text, **_k):
            if state["text"]:
                raise state["text"]
            state["texts"].append(text)
            return {"client_msg_id": "m", "detail": "ok"}

        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            for n, err in enumerate((Unsupported("no img"), RuntimeError("net")), 1):
                d = self._delivery(fake_transport(send_text=send_text, send_image=send_image))
                out = reply()
                state["image"] = err
                d.deliver(_CHAT_1V1, "", images=out.images, on_sent=out.on_delivered)
                self.assertEqual((len(state["texts"]), len(used())), (n, n))
                self.assertFalse(used()[-1]["card_sent"])  # the picture itself may still follow

            # the words can't go either: nothing reached the chat, nothing counts
            out = reply()
            state["text"] = RuntimeError("net")
            d.deliver(_CHAT_1V1, "", images=out.images, on_sent=out.on_delivered)
            self.assertEqual(len(used()), 2)

            # held, then neither picture nor words until the next ready moment
            state.update(image=NotReady("no seed"), text=None)
            out = reply()
            d.deliver(_CHAT_1V1, "", images=out.images, on_sent=out.on_delivered)
            self.assertEqual(len(used()), 2)
            state["image"] = RuntimeError("net")
            d.flush_pending()
            self.assertEqual((len(state["texts"]), len(used())), (3, 3))

    def test_one_off_birth_needs_its_calendar_too(self):
        c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1))
        for kind in ("bazi", "daily", "tarot"):
            res = _call_fortune(c.handlers, kind, who="小李", birth_date="1990-05-06")
            self.assertEqual((res["ok"], res.get("code")), (False, "need_calendar"), kind)
        self.assertTrue(_call_fortune(c.handlers, "bazi", who="小李", birth_date="1990-05-06", calendar="lunar")["ok"])

    def test_reading_goes_out_as_text_when_the_picture_cannot(self):
        for err in (Unsupported("no img"), RuntimeError("upload fail")):
            sent = []
            with patch.object(webrender, "render_html", side_effect=_fake_rendered):
                c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1, cfg=_base_cfg(_CHAT_1V1)))
                _call_fortune(c.handlers, "iching", question="能成吗")
                _call_card(c.handlers)
                out = TurnOutcome(text="起好了")
                c.finish(out, False)
            t = fake_transport(send_text=lambda _c, text, **_k: (sent.append(text), {"client_msg_id": "m", "detail": "ok"})[1],
                               send_image=lambda *_a, _e=err, **_k: (_ for _ in ()).throw(_e))
            self._delivery(t).deliver(_CHAT_1V1, out.text, images=out.images, on_sent=out.on_delivered)
            self.assertEqual(sent[0], "起好了")
            self.assertIn("先把手上的事收好尾。", sent[1])

    def test_card_text_is_escaped_tidied_and_trimmed(self):
        r = cards.make_reading("**稳**" + "好" * 100, [{"title": "## 现在", "text": "<b>x</b> & `y`"},
                                                       {"title": "长", "text": "一句话。" * 100}, {"title": "空", "text": " "},
                                                       "坏的"], None)
        self.assertEqual(len(r.sections), 2)
        self.assertLessEqual(len(r.summary), cards.READING_LIMITS["summary"])
        self.assertTrue(r.summary.startswith("稳") and r.summary.endswith("…"))
        self.assertEqual(r.sections[0], ("现在", "<b>x</b> & y"))
        self.assertTrue(r.sections[1][1].endswith("。") and len(r.sections[1][1]) <= cards.READING_LIMITS["text"])
        html_doc = cards.build_tarot_html(tarot.draw_tarot("q", spread="single"), r)
        self.assertIn("&lt;b&gt;x&lt;/b&gt; &amp; y", html_doc)

    def test_per_kind_advice_labels_and_text_parsing(self):
        reading = cards.make_reading(_READING["summary"], _READING["sections"], _READING["advice"])
        bazi_data = bazi.compute_bazi(
            {"name": "测试", "calendar": "solar", "year": 1995, "month": 8, "day": 15, "time_known": False, "gender": "male"},
            target_year=2026,
        )
        cases = (
            ("iching", iching.cast_hexagram("能成吗"), cards.build_iching_html, "锦囊"),
            ("bazi", bazi_data, cards.build_bazi_html, "提点"),
            ("tarot", tarot.draw_tarot("换工作", spread="single"), cards.build_tarot_html, "指引"),
            ("almanac", almanac.get_almanac("2026-12-19"), cards.build_almanac_html, "提点"),
        )
        for kind, data, builder, label in cases:
            with self.subTest(kind=kind):
                self.assertIn(f"<b>{label}</b>", builder(data, reading))
                self.assertIn(f"{label}：{_READING['advice']}", cards.history_text(kind, data, reading))

        for label in ("锦囊", "提点", "指引", "建议"):
            text = (
                "本卦：这一步看似卡住，其实正好让你避开无谓的消耗，心里先稳住节奏。\n"
                "变卦：后半程的势头会慢慢回到你手里，不必急着在明面上硬碰硬。\n"
                f"{label}：先守住手上的局，顺势而行。"
            )
            parsed = cards.reading_from_text(text)
            self.assertIsNotNone(parsed, label)
            self.assertEqual(parsed.advice, "先守住手上的局，顺势而行。", label)
            self.assertEqual(len(parsed.sections), 2, label)

    def test_literal_image_marker_stripped_to_empty_string_not_sent_as_text(self):
        cfg = _base_cfg(_CHAT_1V1, fortune_global={"daily_limit": 3, "send_card": True})
        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            ctx = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
            c = fortune.build_turn(ctx)
            _call_fortune(c.handlers, "bazi")
            out = TurnOutcome(text="[图片]")
            c.finish(out, False)
            self.assertEqual(out.text, "")
            self.assertEqual(len(out.images), 1)

            # Card title echo line alone also strips to ""
            out2 = TurnOutcome(text=f"[图片] {out.images[0].title}")
            c.finish(out2, False)
            self.assertEqual(out2.text, "")

    def test_daily_fortune_follows_the_profile_and_the_chats_day_and_stores_nothing(self):
        cfg = _base_cfg(_CHAT_1V1, fortune_global={"send_card": False})

        def run_daily(*when, **kw):
            now = datetime.datetime(*when, tzinfo=_TZ_NY).timestamp()
            c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, now=now, tz=_TZ_NY, can_send_images=False))
            res = _call_fortune(c.handlers, "daily", **kw)
            out = TurnOutcome(text="运势")
            c.finish(out, False)
            self._delivery().deliver(_CHAT_1V1, out.text, images=out.images, on_sent=out.on_delivered)
            return res

        first = run_daily(2026, 12, 19, 23, 59)
        self.assertEqual(first["date"], "2026-12-19")
        self.assertEqual(run_daily(2026, 12, 19, 23, 59), first)  # the same all day
        other = run_daily(2026, 12, 19, 23, 59, who="表弟", calendar="solar", birth_date="2000-06-01")
        self.assertEqual(other["data"]["subject_name"], "表弟")
        c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=False))
        self.assertTrue(_call_profile(c.handlers, "save", calendar="solar", birth_date="1995-08-16", birth_time="14:30")["ok"])
        edited = run_daily(2026, 12, 19, 23, 59)
        self.assertNotEqual(edited["data"]["natal_pillars_summary"]["day"], first["data"]["natal_pillars_summary"]["day"])
        self.assertEqual(run_daily(2026, 12, 20, 0, 1)["date"], "2026-12-20")
        self.assertEqual(self.store.state_keys(quota.day_prefix(_CHAT_1V1)), [])

    def test_old_days_are_pruned_by_the_next_draw(self):
        for day in ("2026-12-18", "2026-12-19"):
            tr = quota.TurnQuotaTracker(self.store, _CHAT_1V1, day)
            tr.stage_draw(_CHAT_1V1, "tarot", {"question": day, "payload": {}})
            tr.commit_drawn()
        self.assertEqual(self.store.state_keys(quota.day_prefix(_CHAT_1V1)), [quota.day_key(_CHAT_1V1, "2026-12-19")])

    def test_failure_modes_consume_zero_quota_and_uncertain_commits(self):
        cfg = _base_cfg(_CHAT_1V1, fortune_global={"daily_limit": 3, "send_card": True})
        date_str = "2026-12-19"

        def used_now() -> int:
            return quota.TurnQuotaTracker(self.store, _CHAT_1V1, date_str).count_used(_CHAT_1V1, "tarot")

        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            # 1. LLM error (finish never runs) -> 0 quota
            ctx = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg)
            c = fortune.build_turn(ctx)
            _call_fortune(c.handlers, "tarot", question="llm fail")
            self.assertEqual(used_now(), 0)

            # 2. Model outputs [不回] (declined=True) -> 0 images, 0 callbacks, 0 quota
            ctx = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg)
            c = fortune.build_turn(ctx)
            _call_fortune(c.handlers, "tarot", question="declined")
            out = TurnOutcome(text="")
            c.finish(out, True)
            self.assertEqual(out.images, [])
            self.assertEqual(out.on_delivered, [])
            self.assertEqual(used_now(), 0)

            # 3. send_text raises exception -> 0 quota
            ctx = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg)
            c = fortune.build_turn(ctx)
            _call_fortune(c.handlers, "tarot", question="send boom")
            out = TurnOutcome(text="结果")
            c.finish(out, False)
            boom_t = fake_transport(send_text=lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("net err")))
            self._delivery(boom_t).deliver(_CHAT_1V1, out.text, images=out.images, on_sent=out.on_delivered)
            self.assertEqual(used_now(), 0)

            # 4. dry_run=True -> 0 quota AND birth_profile save does not persist
            ctx_dry = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, dry_run=True)
            c_dry = fortune.build_turn(ctx_dry)
            _call_fortune(c_dry.handlers, "tarot", question="dry")
            _call_profile(c_dry.handlers, "save", calendar="solar", birth_date="1999-01-01")
            out_dry = TurnOutcome(text="试运行")
            c_dry.finish(out_dry, False)
            self.assertEqual(out_dry.on_delivered, [])
            self._delivery(dry_run=True).deliver(_CHAT_1V1, out_dry.text, images=out_dry.images, on_sent=out_dry.on_delivered)
            self.assertEqual(used_now(), 0)
            self.assertEqual(profiles.get_self_profile(self.store, _CHAT_1V1, _CHAT_1V1)["year"], 1995)

            # 5. send_text returns uncertain -> counts as sent (commits drawn!)
            ctx_u = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg)
            c_u = fortune.build_turn(ctx_u)
            _call_fortune(c_u.handlers, "tarot", question="uncertain")
            out_u = TurnOutcome(text="可能发出了")
            c_u.finish(out_u, False)
            uncertain_t = fake_transport(
                send_text=lambda *_a, **_k: {"client_msg_id": "u1", "uncertain": True, "detail": "needs_review"},
            )
            self._delivery(uncertain_t).deliver(_CHAT_1V1, out_u.text, images=out_u.images, on_sent=out_u.on_delivered)
            self.assertEqual(used_now(), 1)

    def test_card_render_or_send_fail_allows_resend_without_extra_quota(self):
        # Part A: Bazi — text succeeds, render fails -> card_sent=False; retry resends card without extra quota
        cfg = _base_cfg(_CHAT_1V1, fortune_global={"daily_limit": 1, "send_card": True})
        with patch.object(webrender, "render_html", side_effect=webrender.RenderError("busy")):
            ctx1 = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
            c1 = fortune.build_turn(ctx1)
            r1 = _call_fortune(c1.handlers, "bazi")
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["card_ready"])
            out1 = TurnOutcome(text="文字排盘")
            c1.finish(out1, False)
            self.assertEqual(out1.images, [])
            self._delivery().deliver(_CHAT_1V1, out1.text, images=out1.images, on_sent=out1.on_delivered)

        draws = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").existing_draws(_CHAT_1V1, "bazi")
        self.assertEqual(len(draws), 1)
        self.assertFalse(draws[0]["card_sent"])

        # Retry bazi: render succeeds, send_image raises Exception -> STILL card_sent=False, still 1 draw!
        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            ctx2 = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
            c2 = fortune.build_turn(ctx2)
            r2 = _call_fortune(c2.handlers, "bazi")
            self.assertTrue(r2["cached"])
            self.assertTrue(r2["card_ready"])
            out2 = TurnOutcome(text="补发命盘图")
            c2.finish(out2, False)
            self.assertEqual(len(out2.images), 1)
            img_fail_t = fake_transport(send_image=lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("upload fail")))
            self._delivery(img_fail_t).deliver(_CHAT_1V1, out2.text, images=out2.images, on_sent=out2.on_delivered)

        draws = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").existing_draws(_CHAT_1V1, "bazi")
        self.assertEqual(len(draws), 1)
        self.assertFalse(draws[0]["card_sent"])

        # Third try: send_image succeeds -> card_sent becomes True, still 1 draw!
        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            ctx3 = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
            c3 = fortune.build_turn(ctx3)
            r3 = _call_fortune(c3.handlers, "bazi")
            self.assertTrue(r3["cached"])
            self.assertTrue(r3["card_ready"])
            out3 = TurnOutcome(text="再次补发")
            c3.finish(out3, False)
            self._delivery().deliver(_CHAT_1V1, out3.text, images=out3.images, on_sent=out3.on_delivered)

        draws = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").existing_draws(_CHAT_1V1, "bazi")
        self.assertEqual(len(draws), 1)
        self.assertTrue(draws[0]["card_sent"])

        # Part B: Tarot — draw #1 (daily_limit=1) text succeeds, image Unsupported -> card_sent=False;
        # next call hits limit_reached and resends missing card without extra quota!
        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            ctx_t1 = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
            ct1 = fortune.build_turn(ctx_t1)
            _call_fortune(ct1.handlers, "tarot", question="跳槽", spread="single")
            ot1 = TurnOutcome(text="塔罗文字解读")
            ct1.finish(ot1, False)
            unsup_t = fake_transport(send_image=lambda *_a, **_k: (_ for _ in ()).throw(Unsupported("no img")))
            self._delivery(unsup_t).deliver(_CHAT_1V1, ot1.text, images=ot1.images, on_sent=ot1.on_delivered)

            tdraws = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").existing_draws(_CHAT_1V1, "tarot")
            self.assertEqual(len(tdraws), 1)
            self.assertFalse(tdraws[0]["card_sent"])

            ctx_t2 = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
            ct2 = fortune.build_turn(ctx_t2)
            rt2 = _call_fortune(ct2.handlers, "tarot", question="跳槽", spread="single")
            self.assertTrue(rt2["limit_reached"])
            self.assertTrue(rt2["card_ready"])
            ot2 = TurnOutcome(text="补发今天的牌阵图")
            ct2.finish(ot2, False)
            self._delivery().deliver(_CHAT_1V1, ot2.text, images=ot2.images, on_sent=ot2.on_delivered)

            tdraws2 = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").existing_draws(_CHAT_1V1, "tarot")
            self.assertEqual(len(tdraws2), 1)
            self.assertTrue(tdraws2[0]["card_sent"])

    def test_not_ready_hold_and_flush_pending_and_ttl_drop(self):
        cfg = _base_cfg(_CHAT_1V1, fortune_global={"daily_limit": 3, "send_card": True})
        state = {"ready": False, "texts": [], "images": 0}

        def send_text(chat, text, **_kw):
            if not state["ready"]:
                raise NotReady("no send seed")
            state["texts"].append(text)
            return {"client_msg_id": f"m{len(state['texts'])}", "detail": "ok"}

        def send_image(chat, data, **_kw):
            state["images"] += 1
            return {"client_msg_id": f"i{state['images']}", "new_msg_id": state["images"], "detail": "ok"}

        d = self._delivery(fake_transport(send_text=send_text, send_image=send_image))

        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            ctx1 = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
            c1 = fortune.build_turn(ctx1)
            _call_fortune(c1.handlers, "iching", question="合作能成吗")
            out1 = TurnOutcome(text="卦象解读")
            c1.finish(out1, False)

            # Transport not ready -> held, 0 quota committed!
            d.deliver(_CHAT_1V1, out1.text, images=out1.images, on_sent=out1.on_delivered)
            self.assertIn(_CHAT_1V1, d.pending)
            self.assertEqual(quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").count_used(_CHAT_1V1, "iching"), 0)

            # Transport becomes ready -> flush_pending commits both drawn AND card_sent!
            state["ready"] = True
            d.flush_pending()
            self.assertEqual(state["texts"], ["卦象解读"])
            self.assertEqual(state["images"], 1)
            draws = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").existing_draws(_CHAT_1V1, "iching")
            self.assertEqual(len(draws), 1)
            self.assertTrue(draws[0]["card_sent"])

            # Held reply that expires past TTL -> dropped, consumes 0 extra quota!
            state["ready"] = False
            ctx2 = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
            c2 = fortune.build_turn(ctx2)
            _call_fortune(c2.handlers, "iching", question="过期的卦")
            out2 = TurnOutcome(text="过期解读")
            c2.finish(out2, False)
            d.deliver(_CHAT_1V1, out2.text, images=out2.images, on_sent=out2.on_delivered, held_at=time.time() - 999)
            state["ready"] = True
            d.flush_pending()
            self.assertEqual(quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").count_used(_CHAT_1V1, "iching"), 1)

    def test_pure_image_delivery_commits_drawn_and_card_sent(self):
        cfg = _base_cfg(_CHAT_1V1, fortune_global={"daily_limit": 3, "send_card": True})
        with patch.object(webrender, "render_html", side_effect=_fake_rendered):
            ctx = _make_ctx(self.store, chat=_CHAT_1V1, cfg=cfg, can_send_images=True)
            c = fortune.build_turn(ctx)
            _call_fortune(c.handlers, "iching", question="纯图")
            out = TurnOutcome(text="")
            c.finish(out, False)
            self.assertEqual(len(out.images), 1)
            self._delivery().deliver(_CHAT_1V1, "", images=out.images, on_sent=out.on_delivered)
        draws = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").existing_draws(_CHAT_1V1, "iching")
        self.assertEqual(len(draws), 1)
        self.assertTrue(draws[0]["card_sent"])

    def test_pipeline_gives_the_tools_to_unprompted_turns_aimed_at_the_bot_only(self):
        cfg = {**_default_config(), "chat_profiles": {_CHAT_GRP: {"plugins": {"fortune": True}}}}
        pipe = Pipeline(cfg, self.store, fake_transport())
        seen = {}
        for way in ("bot", "question", "share", "topic", "chat"):
            def fake_reply(lcfg, history, way=way, **kw):
                seen[way] = ("fortune" in (kw.get("tool_handlers") or {}), kw["extra"])
                return ""
            with patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply):
                pipe._run_turn(
                    _CHAT_GRP, {}, config.resolve_chat_profiles(cfg), [],
                    live=[{"sender": "wxid_bob", "sender_name": "小波", "text": "抽一张"}],
                    group=True, addressed=False, auto=way, now=time.time(), tz=_TZ_SH,
                    providers=[features.reply_feature("fortune")],
                )
        self.assertEqual([w for w, (tools, _) in seen.items() if tools], ["bot"])
        self.assertEqual([w for w, (_, extra) in seen.items() if extra == fortune._UNPROMPTED_GUIDE],
                         ["question", "share", "topic", "chat"])

    def test_pipeline_run_turn_end_to_end_delivers_card_and_commits_quota(self):
        cfg = {
            **_default_config(),
            "fortune": {**fortune.DEFAULTS, "style": "cyber", "send_card": True},
            "chat_profiles": {_CHAT_1V1: {"plugins": {"fortune": True}}},
        }
        sent_imgs = []
        tr = fake_transport(
            send_image=lambda chat, png, **kw: (sent_imgs.append((chat, len(png), kw)), {"client_msg_id": "img1", "new_msg_id": 9, "detail": "ok"})[1],
        )
        pipe = Pipeline(cfg, self.store, tr)
        profs = config.resolve_chat_profiles(cfg)
        now = datetime.datetime(2026, 12, 19, 15, 0, tzinfo=_TZ_SH).timestamp()

        def fake_reply(lcfg, history, **kw):
            self.assertIn("fortune", kw["tool_handlers"])
            self.assertIn("almanac", kw["tool_handlers"])
            self.assertIn("birth_profile", kw["tool_handlers"])
            res = kw["tool_handlers"]["fortune"](
                kind="tarot", who=None, question="今年顺不顺", spread="three_card",
                calendar=None, birth_date=None, birth_time=None, is_leap=None, gender=None, birth_place=None,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["card_ready"])
            self.assertTrue(kw["tool_handlers"]["fortune_card"](**_READING)["card_attached"])
            self.assertEqual(kw["max_tool_rounds"], 4)
            return "[图片]\n三张牌整体趋势不错，稳扎稳打。"

        with patch.object(webrender, "render_html", side_effect=_fake_rendered), \
             patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply):
            ok = pipe._run_turn(
                _CHAT_1V1, {}, profs, [],
                live=[{"sender": _CHAT_1V1, "sender_name": "爱丽丝", "text": "帮我抽三张塔罗"}],
                group=False, addressed=True, auto=None, now=now, tz=_TZ_SH,
                providers=[features.reply_feature("fortune")],
            )
        self.assertTrue(ok)
        self.assertEqual(len(sent_imgs), 1)
        self.assertEqual(sent_imgs[0][0], _CHAT_1V1)
        # Bare [图片] line was stripped from text, card saved in history, quota committed & card_sent=True
        hist = self.store.history(_CHAT_1V1, 0)
        self.assertEqual(hist[0]["text"], "三张牌整体趋势不错，稳扎稳打。")
        self.assertIn("【塔罗牌阵】", hist[1]["text"])
        draws = quota.TurnQuotaTracker(self.store, _CHAT_1V1, "2026-12-19").existing_draws(_CHAT_1V1, "tarot")
        self.assertEqual(len(draws), 1)
        self.assertTrue(draws[0]["card_sent"])


class TestConfigAndDegradation(unittest.TestCase):
    def setUp(self):
        _, self.store = temp_store(self)

    def test_config_inheritance_and_per_chat_override(self):
        cfg = {
            "fortune": {
                "enabled": True,
                "style": "classic",
                "send_card": False,
                "daily_limit": 7,
                "tarot_reversed": False,
                "late_zi_next_day": True,
            },
            "chat_profiles": {
                _CHAT_1V1: {"plugins": {"fortune": True}},
                _CHAT_GRP: {"plugins": {"fortune": {"style": "roast", "daily_limit": 2}}},
            },
        }
        config.validate_config(cfg)
        profs = config.resolve_chat_profiles(cfg)

        gcfg = plugin_global_cfg(cfg, "fortune")
        self.assertEqual(gcfg["style"], "classic")
        self.assertIs(gcfg["send_card"], False)
        self.assertEqual(gcfg["daily_limit"], 7)
        self.assertIs(gcfg["tarot_reversed"], False)
        self.assertIs(gcfg["late_zi_next_day"], True)

        # Panel chat_plugins reflects inherited global [fortune] defaults
        p_1v1 = plugins_api.chat_plugins(cfg, _CHAT_1V1, profs[_CHAT_1V1], profs, st=self.store)["fortune"]
        self.assertEqual(p_1v1["params"]["style"], {"value": "classic", "source": "system", "default": "classic"})
        self.assertEqual(p_1v1["params"]["daily_limit"], {"value": 7, "source": "system", "default": 7})
        self.assertEqual(p_1v1["params"]["late_zi_next_day"]["value"], True)

        # Per-chat override wins over global [fortune], while un-overridden keys still inherit
        p_grp = plugins_api.chat_plugins(cfg, _CHAT_GRP, profs[_CHAT_GRP], profs, st=self.store)["fortune"]
        self.assertEqual(p_grp["params"]["style"], {"value": "roast", "source": "chat", "default": "classic"})
        self.assertEqual(p_grp["params"]["daily_limit"], {"value": 2, "source": "chat", "default": 7})
        self.assertEqual(p_grp["params"]["send_card"], {"value": False, "source": "system", "default": False})
        self.assertEqual(chat_plugin_cfg(cfg, _CHAT_GRP, "fortune", resolved=profs)["style"], "roast")

        # Reverting per-chat override falls back to global [fortune]
        cfg["chat_profiles"][_CHAT_GRP]["plugins"]["fortune"] = True
        profs2 = config.resolve_chat_profiles(cfg)
        self.assertEqual(chat_plugin_cfg(cfg, _CHAT_GRP, "fortune", resolved=profs2)["style"], "classic")

    def test_schema_validation_rejects_bad_fortune_values(self):
        bad_cases = [
            ({"fortune": {"style": "mystic"}}, "fortune.style"),
            ({"fortune": {"daily_limit": 0}}, "fortune.daily_limit"),
            ({"fortune": {"daily_limit": 21}}, "fortune.daily_limit"),
            ({"fortune": {"render_timeout_seconds": 4}}, "fortune.render_timeout_seconds"),
            ({"fortune": {"render_timeout_seconds": 31}}, "fortune.render_timeout_seconds"),
            ({"fortune": {"width": 300}}, "fortune.width"),
            ({"fortune": {"scale": 4}}, "fortune.scale"),
            ({"chat_profiles": {"c": {"plugins": {"fortune": {"style": "bad"}}}}}, "style"),
            ({"chat_profiles": {"c": {"plugins": {"fortune": {"daily_limit": 99}}}}}, "daily_limit"),
            ({"chat_profiles": {"c": {"plugins": {"fortune": {"send_card": "yes"}}}}}, "send_card"),
        ]
        for bad_cfg, msg in bad_cases:
            with self.assertRaisesRegex(ValueError, msg, msg=str(bad_cfg)):
                config.validate_config(bad_cfg)

    def test_unprompted_disabled_and_text_degradation(self):
        # 1. cutting in on a chat -> 0 tools, only the rule against making results up
        ctx_unp = _make_ctx(self.store, chat=_CHAT_GRP, is_group=True, unprompted=True)
        contrib_unp = fortune.build_turn(ctx_unp)
        self.assertEqual(contrib_unp.specs, [])
        self.assertEqual(contrib_unp.handlers, {})
        self.assertIsNone(contrib_unp.finish)
        self.assertEqual(contrib_unp.guide, fortune._UNPROMPTED_GUIDE)
        off = _base_cfg(_CHAT_GRP, chat_override=False)
        self.assertEqual(
            fortune.build_turn(_make_ctx(self.store, chat=_CHAT_GRP, cfg=off, is_group=True, unprompted=True)).guide, "")

        # ...but a message aimed at the bot without an @ gets the tools, and draws for whoever sent it
        said = [{"sender": "wxid_bob", "sender_name": "小波", "text": "你用塔罗牌"}]
        contrib_bot = fortune.build_turn(_make_ctx(
            self.store, chat=_CHAT_GRP, is_group=True, unprompted=True, to_bot=True, can_send_images=False, live_batch=said))
        self.assertTrue(_call_fortune(contrib_bot.handlers, "tarot", spread="single")["ok"])
        self.assertNotIn(fortune._UNPROMPTED_GUIDE, contrib_bot.guide)

        # 2. Global [fortune] enabled=False -> 0 tools
        cfg_off = _base_cfg(_CHAT_1V1, fortune_global={"enabled": False})
        self.assertEqual(fortune.build_turn(_make_ctx(self.store, cfg=cfg_off)).specs, [])

        # 3. Chat plugin disabled -> 0 tools
        cfg_chat_off = _base_cfg(_CHAT_1V1, chat_override=False)
        self.assertEqual(fortune.build_turn(_make_ctx(self.store, cfg=cfg_chat_off)).specs, [])

        # 4. can_send_images=False degrades cleanly to text without calling webrender
        with patch.object(webrender, "render_html", side_effect=AssertionError("must not render")):
            ctx_noimg = _make_ctx(self.store, chat=_CHAT_1V1, can_send_images=False)
            c = fortune.build_turn(ctx_noimg)
            res = c.handlers["almanac"](date="2026-12-19")
            self.assertTrue(res["ok"])
            self.assertFalse(res["card_ready"])
            self.assertNotIn("fortune_card", c.handlers)
            out = TurnOutcome(text="今天老黄历")
            c.finish(out, False)
            self.assertEqual(out.images, [])

        # 5. RenderError degrades cleanly to text
        with patch.object(webrender, "render_html", side_effect=webrender.RenderError("timeout")):
            ctx_err = _make_ctx(self.store, chat=_CHAT_1V1, can_send_images=True)
            c = fortune.build_turn(ctx_err)
            res = c.handlers["almanac"](date="2026-12-19")
            self.assertTrue(res["ok"])
            self.assertTrue(res["card_ready"])
            self.assertFalse(_call_card(c.handlers)["card_attached"])

    def test_how_to_read_comes_with_the_first_result_only(self):
        for style in fortune.STYLES:
            how = fortune._how_to_read(style)
            self.assertIn(fortune.STYLE_PROMPTS[style], how)
            for want in ("只断气势、倾向和时机", "不拆自己的台", "按传统命理读", "不写办事步骤", "看病", "打官司", "投资", "彩票赌博", "轻生"):
                self.assertIn(want, how)
        c = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1, can_send_images=False))
        self.assertEqual(c.guide, "")  # nothing rides along in a reply that has no fortune in it
        for ask in ("本命年", "犯太岁", "流年", "明年运势"):
            self.assertIn(ask, c.specs[0]["description"])
        self.assertNotIn("how_to_read", _call_fortune(c.handlers, "bazi", who="没存过的人"))  # nothing to read out
        self.assertIn("how_to_read", _call_fortune(c.handlers, "tarot", spread="single"))
        self.assertNotIn("how_to_read", c.handlers["almanac"](date="2026-12-19"))

    def test_strict_json_schema_and_all_card_html_builders(self):
        ctx = _make_ctx(self.store, chat=_CHAT_1V1, can_send_images=False)
        contrib = fortune.build_turn(ctx)
        self.assertEqual([s["name"] for s in contrib.specs], ["fortune", "almanac", "birth_profile"])
        with_card = fortune.build_turn(_make_ctx(self.store, chat=_CHAT_1V1, can_send_images=True))
        for spec in with_card.specs:
            self.assertTrue(spec["strict"])
            params = spec["parameters"]
            self.assertIs(params["additionalProperties"], False)
            self.assertEqual(set(params["required"]), set(params["properties"].keys()))

        # Exercise all 4 offline HTML builders & history text builders (including edge cases)
        alm = almanac.get_almanac("2026-12-19")
        self.assertIn("2026-12-19", cards.build_almanac_html(alm))
        self.assertIn("【老黄历】", cards.almanac_history_text(alm))

        bz = bazi.compute_bazi(
            {"name": "小明", "calendar": "solar", "year": 1995, "month": 8, "day": 15,
             "hour": 14, "minute": 30, "time_known": True, "gender": "male", "birth_place": "上海"},
            target_year=2026,
        )
        self.assertIn("未做真太阳时校正", cards.build_bazi_html(bz))
        self.assertIn("【八字命盘】", cards.bazi_history_text(bz))

        bz_jie = bazi.compute_bazi(
            {"name": "交节", "calendar": "solar", "year": 1990, "month": 2, "day": 4,
             "time_known": False, "gender": "unknown", "birth_place": "北京"},
            target_year=2026,
        )
        self.assertIn("立春", cards.build_bazi_html(bz_jie))
        self.assertIn("交节提示", cards.bazi_history_text(bz_jie))

        ic = iching.cast_hexagram("测试", rng=random.Random(9))
        self.assertIn(ic["ben_gua"]["full_name"], cards.build_iching_html(ic))
        self.assertIn("【周易卦象】", cards.iching_history_text(ic))

        tr = tarot.draw_tarot("测试", spread="three_card", allow_reversed=True, rng=random.Random(11))
        self.assertIn("塔罗", cards.build_tarot_html(tr))
        self.assertIn("【塔罗牌阵】", cards.tarot_history_text(tr))


class TestRenderTimeoutBudget(unittest.TestCase):
    def test_total_timeout_returns_busy_fast_when_semaphore_held_past_cutoff(self):
        """When semaphore wait leaves < 4.0s of an 8.0s total_timeout, run_helper returns busy without spawning."""
        sem = threading.Semaphore(1)
        clock = {"t": 100.0}

        class _SlowSem:
            def __init__(self):
                self.released = False

            def acquire(self, timeout=None):
                self.wait_arg = timeout
                clock["t"] += 4.5  # 4.5s spent waiting in queue -> only 3.5s (< 4.0s) left of 8.0s budget!
                return True

            def release(self):
                self.released = True

        slow_sem = _SlowSem()
        with patch.object(native_helper.time, "monotonic", side_effect=lambda: clock["t"]), \
             patch.object(native_helper.subprocess, "Popen", side_effect=AssertionError("must not spawn")):
            res = native_helper.run_helper(
                ["/fake/web-render", "--timeout", "7"],
                timeout=7.0,
                concurrency=slow_sem,
                total_timeout=8.0,
            )
        self.assertTrue(res.busy)
        self.assertFalse(res.timed_out)
        self.assertTrue(slow_sem.released)
        self.assertAlmostEqual(slow_sem.wait_arg, 8.0, places=2)

        # When semaphore stays occupied for the entire budget -> busy without spawning (fast 0.5s budget)
        self.assertTrue(sem.acquire(blocking=False))
        try:
            t0 = time.monotonic()
            with patch.object(sys, "platform", "darwin"), \
                 patch.object(webrender, "ensure_helper", return_value="/fake/web-render"), \
                 patch.object(webrender, "_concurrency", sem), \
                 patch.object(native_helper.subprocess, "Popen", side_effect=AssertionError("must not spawn")):
                with self.assertRaisesRegex(webrender.RenderError, "繁忙"):
                    webrender.render_html("<p>busy</p>", total_timeout=0.5)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0)
        finally:
            sem.release()

    def test_total_timeout_cold_compile_runs_in_background_and_raises_immediately(self):
        """On a fresh install (no compiled binary yet), budgeted render starts compile in background and fails fast."""
        with tempfile.TemporaryDirectory() as td:
            bg_called = []
            with patch.object(sys, "platform", "darwin"), \
                 patch.object(paths, "DATA", td), \
                 patch.object(webrender, "_start_background_compile", side_effect=lambda: bg_called.append(True)):
                t0 = time.monotonic()
                with self.assertRaisesRegex(webrender.RenderError, "正在初始化"):
                    webrender.render_html("<p>cold</p>", total_timeout=8.0)
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertEqual(bg_called, [True])

    def test_total_timeout_kills_sigterm_ignoring_child_within_budget(self):
        """A wedged child that ignores SIGTERM is hard-killed via capped kill grace within total_timeout."""
        block = threading.Event()

        class _StubbornProc:
            returncode = None
            killed = False

            def __init__(self):
                self.stdin = type("S", (), {"close": lambda s: None})()
                self.stdout = self._Out(self)

            class _Out:
                def __init__(self, p):
                    self._p = p

                def read(self):
                    block.wait(5.0)
                    return ""

                def close(self):
                    pass

            def poll(self):
                return self.returncode

            def terminate(self):
                pass  # ignore SIGTERM

            def kill(self):
                self.killed = True
                self.returncode = -9
                block.set()

            def wait(self, timeout=None):
                if self.returncode is None:
                    raise subprocess.TimeoutExpired("fake", timeout or 0)
                return self.returncode

        proc = _StubbornProc()
        # With rem == 4.1s, hard_timeout fires ~3.6s, SIGTERM wait 0.3s -> SIGKILL -> finishes <= 4.5s
        with patch.object(native_helper.subprocess, "Popen", return_value=proc):
            t0 = time.monotonic()
            res = native_helper.run_helper(
                ["/fake/web-render", "--timeout", "4", "--watch-stdin"],
                timeout=4.0,
                total_timeout=4.1,
            )
            elapsed = time.monotonic() - t0
        self.assertTrue(res.timed_out)
        self.assertTrue(proc.killed)
        self.assertLess(elapsed, 4.6)

    def test_total_timeout_clamps_child_timeout_after_queue_wait(self):
        """After waiting 3s in queue on an 8s total_timeout, child --timeout is clamped to <= 4.0s (leaving 1s grace)."""
        clock = {"t": 200.0}
        seen_cmds: list[list[str]] = []

        class _WaitSem:
            def acquire(self, timeout=None):
                clock["t"] += 3.0  # 5.0s left -> grace = min(1.0, 1.0) = 1.0, render_sec = 4.0
                return True

            def release(self):
                pass

        class _QuickProc:
            returncode = 0
            stdin = type("S", (), {"close": lambda self: None})()
            stdout = type("O", (), {"read": lambda self: '{"status":"ok"}\n', "close": lambda self: None})()

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        def fake_popen(cmd, **_kw):
            seen_cmds.append(list(cmd))
            return _QuickProc()

        with patch.object(native_helper.time, "monotonic", side_effect=lambda: clock["t"]), \
             patch.object(native_helper.subprocess, "Popen", side_effect=fake_popen):
            res = native_helper.run_helper(
                ["/fake/web-render", "--timeout", "7", "--watch-stdin"],
                timeout=7.0,
                concurrency=_WaitSem(),
                total_timeout=8.0,
            )
        self.assertEqual(res.returncode, 0)
        self.assertFalse(res.busy)
        to_idx = seen_cmds[0].index("--timeout")
        self.assertEqual(float(seen_cmds[0][to_idx + 1]), 4.0)


class TestPanelIntegration(unittest.TestCase):
    def setUp(self):
        self.td, self.store = temp_store(self)
        self.addCleanup(close_panel_store)

    def test_get_chat_detail_members_and_mutate_watch_edit_and_conflict(self):
        # Recorded group messages -> members extracted & deduplicated (excluding self)
        fake_msgs = [
            {"chat": _CHAT_GRP, "sender": "wxid_bot", "sender_name": "小助", "is_self": True},
            {"chat": _CHAT_GRP, "sender": "wxid_bob", "sender_name": "鲍勃", "is_self": False},
            {"chat": _CHAT_GRP, "sender": "wxid_alice", "sender_name": "爱丽丝", "is_self": False},
            {"chat": _CHAT_GRP, "sender": "wxid_alice", "sender_name": "爱丽丝新昵称", "is_self": False},
            {"chat": "other@chatroom", "sender": "wxid_other", "sender_name": "路人", "is_self": False},
        ]
        cfg = {
            **_default_config(),
            "chat_profiles": {
                _CHAT_GRP: {"plugins": {"fortune": True}},
                _CHAT_1V1: {"plugins": {"fortune": True}},
            },
        }
        record(self.store, fake_msgs)
        with patch.object(shared, "get_store", return_value=self.store), \
             patch.object(shared, "chat_name_map", return_value={}), \
             patch.object(chat_view, "DATA", self.td):
            grp_detail = chats_api.get_chat_detail(_CHAT_GRP, cfg=cfg)
            dm_detail = chats_api.get_chat_detail(_CHAT_1V1, cfg=cfg)

        self.assertEqual(
            grp_detail["members"],
            [
                {"id": "wxid_alice", "name": "爱丽丝新昵称", "aka": ["爱丽丝", "爱丽丝新昵称"]},
                {"id": "wxid_bob", "name": "鲍勃", "aka": ["鲍勃"]},
            ],
        )
        self.assertEqual(dm_detail["members"], [])
        self.assertIn("fortune", grp_detail["plugins"])
        self.assertIn("fortune", sources.all_sources())

        # mutate_watch: create 2 profiles, edit by id, and verify duplicate rename conflict -> ValueError
        with patch.object(shared, "get_store", return_value=self.store):
            r1 = reminders_api.mutate_watch({
                "action": "upsert",
                "chat": _CHAT_GRP,
                "watcher": "fortune",
                "item_key": "name:小明",
                "label": "小明",
                "params": {
                    "name": "小明",
                    "sender_id": "",
                    "allow_lookup": False,
                    "calendar": "solar",
                    "year": 1995,
                    "month": 8,
                    "day": 15,
                    "hour": 14,
                    "minute": 30,
                    "time_known": True,
                    "gender": "male",
                    "birth_place": "上海",
                    "source": "panel",
                },
            })
            r2 = reminders_api.mutate_watch({
                "action": "upsert",
                "chat": _CHAT_GRP,
                "watcher": "fortune",
                "item_key": "name:小红",
                "label": "小红",
                "params": {
                    "name": "小红",
                    "sender_id": "",
                    "allow_lookup": False,
                    "calendar": "solar",
                    "year": 1996,
                    "month": 3,
                    "day": 10,
                    "time_known": False,
                    "gender": "female",
                    "birth_place": "北京",
                    "source": "panel",
                },
            })
            self.assertTrue(r1["ok"] and r2["ok"])

            # Edit r2 by id: bind to wxid_alice and enable allow_lookup
            r2_edit = reminders_api.mutate_watch({
                "action": "upsert",
                "id": r2["id"],
                "chat": _CHAT_GRP,
                "watcher": "fortune",
                "item_key": "sender:wxid_alice",
                "label": "小红",
                "params": {
                    "name": "小红",
                    "sender_id": "wxid_alice",
                    "allow_lookup": True,
                    "calendar": "solar",
                    "year": 1996,
                    "month": 3,
                    "day": 10,
                    "time_known": False,
                    "gender": "female",
                    "birth_place": "北京",
                    "source": "panel",
                },
            })
            self.assertEqual(r2_edit["id"], r2["id"])
            self.assertEqual(r2_edit["item_key"], "sender:wxid_alice")

            # Duplicate create (without id) for fortune rejects instead of silently overwriting
            with self.assertRaisesRegex(ValueError, "生辰档案已存在"):
                reminders_api.mutate_watch({
                    "action": "upsert",
                    "chat": _CHAT_GRP,
                    "watcher": "fortune",
                    "item_key": "name:小明",
                    "label": "小明",
                    "params": {
                        "name": "小明",
                        "sender_id": "",
                        "allow_lookup": True,
                        "calendar": "solar",
                        "year": 2001,
                        "month": 1,
                        "day": 1,
                        "time_known": False,
                        "gender": "male",
                        "source": "panel",
                    },
                })

            # Cross-chat id update is rejected and leaves the original row untouched
            with self.assertRaisesRegex(ValueError, "不属于当前会话"):
                reminders_api.mutate_watch({
                    "action": "upsert",
                    "id": r1["id"],
                    "chat": _CHAT_1V1,
                    "watcher": "fortune",
                    "item_key": "name:篡改",
                    "label": "篡改",
                    "params": {
                        "name": "篡改",
                        "sender_id": "",
                        "allow_lookup": False,
                        "calendar": "solar",
                        "year": 2000,
                        "month": 1,
                        "day": 1,
                        "time_known": False,
                        "gender": "male",
                        "source": "panel",
                    },
                })
            # Original r1 row in _CHAT_GRP is untouched
            grp_rows = {row["id"]: row for row in self.store.list_watch_items(_CHAT_GRP, watcher="fortune")}
            self.assertEqual(grp_rows[r1["id"]]["label"], "小明")

            # Rename r2 to collide with r1 ("name:小明") -> readable ValueError
            with self.assertRaisesRegex(ValueError, "该成员或姓名的记录已存在"):
                reminders_api.mutate_watch({
                    "action": "upsert",
                    "id": r2["id"],
                    "chat": _CHAT_GRP,
                    "watcher": "fortune",
                    "item_key": "name:小明",
                    "label": "小明",
                    "params": {
                        "name": "小明",
                        "sender_id": "",
                        "allow_lookup": False,
                        "calendar": "solar",
                        "year": 1996,
                        "month": 3,
                        "day": 10,
                        "time_known": False,
                        "gender": "female",
                        "source": "panel",
                    },
                })

    def test_panel_ui_renders_fortune_birth_profile_editor_and_settings(self):
        cfg = {
            **_default_config(),
            "chat_profiles": {_CHAT_GRP: {"plugins": {"fortune": True}}},
        }
        record(self.store, [{"chat": _CHAT_GRP, "sender": "wxid_alice", "sender_name": "爱丽丝", "is_self": False}])
        with patch.object(shared, "get_store", return_value=self.store), \
             patch.object(shared, "chat_name_map", return_value={}), \
             patch.object(chat_view, "DATA", self.td):
            view = config_api.config_view(root=ROOT)
            detail = chats_api.get_chat_detail(_CHAT_GRP, cfg=cfg)

        run_ui_js(self, f"""
state.config = {json.dumps(view, ensure_ascii=False)};
state.detail = {json.dumps(detail, ensure_ascii=False)};
const html = renderPluginBody(state.detail, "fortune", state.detail.plugins.fortune);
must(html.includes('id="fName"') && html.includes('id="fAllowLookup"'), "renders fortune profile form before reply_tool fallback");
must(html.includes("爱丽丝"), "group member dropdown lists speakers");

// typing not saved yet survives a redraw, and leaving the page asks first
const el = (value, checked = false) => ({{ value, checked, dataset: {{}}, options: [], querySelectorAll: () => [] }});
const form = {{ ...el(""), dataset: {{ dirty: "1", chat: state.detail.chat, edit: "" }} }};
const els = {{ "#fForm": form, "#fName": el("小海"), "#fBind": el(""), "#fCal": el("lunar"), "#fLeap": el("", true),
  "#fDate": el("1988-07-1"), "#fTime": el(""), "#fTimeUnknown": el("", true), "#fGender": el("female"),
  "#fPlace": el("海宁"), "#fAllowLookup": el("", true) }};
document.querySelector = s => els[s] || null;
document.querySelectorAll = () => [];
const again = renderPluginBody(state.detail, "fortune", state.detail.plugins.fortune);
for (const want of ['value="小海"', 'value="1988-07-1"', 'value="海宁"', 'data-dirty="1"', '<option value="female" selected>'])
  must(again.includes(want), "keeps typed " + want);
form.dataset.dirty = "0";
must(!renderPluginBody(state.detail, "fortune", state.detail.plugins.fortune).includes("小海"), "a saved form is drawn from the data");
document.querySelector = () => null;
must(Boolean(PLUGIN_STYLE.fortune && SOURCE_STYLE.fortune), "fortune icons registered");
""")


if __name__ == "__main__":
    unittest.main()
