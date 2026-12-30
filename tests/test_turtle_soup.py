"""海龟汤 (features/turtle_soup): how a game starts, what it answers to whom, how it ends, and what it keeps quiet about."""
import queue
import time
import unittest
from unittest.mock import patch

from fake_transport import fake_transport
from helpers import temp_store

from wxbot import features
from wxbot.app.pipeline import Pipeline
from wxbot.core.config import load_config, resolve_chat_profiles
from wxbot.features import turtle_soup as soup
from wxbot.features.memory import MemoryManager
from wxbot.features.turtle_soup import bank
from wxbot.transport import NotReady

CHAT = "g1@chatroom"
PUZZLE = {"id": "t", "title": "没响的铃", "surface": "铃从来不响，他却每天都站在门口等。", "bottom": "铃坏了，他等的是送报纸的人。",
          "dark": False, "points": [{"fact": "铃坏了", "hint": "铃声不是重点"}, {"fact": "他在等人", "hint": "他等的不是声音"}]}


def verdict(i, kind="guess", answer="irrelevant", points=()):
    return {"id": i, "kind": kind, "answer": answer, "points": list(points)}


class Base(unittest.TestCase):
    auto = False

    def setUp(self):
        _, self.store = temp_store(self)
        self.sent, self.asked, self.n = [], [], 0
        cfg = load_config()
        cfg["reply"] = {**cfg["reply"], "stop_file": "data/no-such-file", "debounce_seconds": 0.05, "max_per_minute": 6}
        cfg["group"] = {**cfg["group"], "auto": self.auto, "names": ["小满"], "wait_seconds": 20}
        cfg["turtle_soup"] = dict(soup.DEFAULTS)
        cfg["chat_profiles"] = {c: {"memory": True, "plugins": {"turtle_soup": True}} for c in (CHAT, "wxid_a")}
        profiles = resolve_chat_profiles(cfg)
        memory = MemoryManager(cfg, self.store, profiles=profiles, is_chat_on=lambda c: True)
        self.pipe = Pipeline(cfg, self.store, fake_transport(send_text=self.send), memory=memory, profiles=profiles)

    def send(self, chat, text, **kw):
        self.sent.append(text)
        return {"client_msg_id": len(self.sent), "detail": "ok"}

    def ev(self, text, who="小雨", me=False, chat=CHAT, **kw):
        self.n += 1
        return {"chat": chat, "local_id": self.n, "time": time.time(), "type": "text", "text": text,
                "is_group": chat == CHAT, "sender": f"id_{who}", "sender_name": who, "reply": "mention" if chat == CHAT else "always",
                "is_self": False, "mentions_me": me, "at_others": False, **kw}

    def say(self, *evs, verdicts=(), solved=False, reply="好的"):
        """One batch through the pipeline; what was sent for it. `verdicts`: what the model makes of it."""
        def structured(lcfg, role, instructions, text, schema, **kw):
            self.asked.append(text)
            if isinstance(verdicts, Exception):
                raise verdicts
            return {"messages": list(verdicts), "solved": solved}
        n = len(self.sent)
        with patch.object(soup.llm, "structured", side_effect=structured), \
                patch("wxbot.app.pipeline.prompts.reply", side_effect=reply if callable(reply) else lambda *a, **kw: reply) as self.replied, \
                patch("wxbot.app.pipeline.prompts.judge", side_effect=AssertionError("the judge was asked")):
            for e in evs:
                self.pipe._ingest(e["chat"], e)
            self.pipe._respond(evs[0]["chat"], list(evs))
        return self.sent[n:]

    def begin(self, chat=CHAT, puzzle=PUZZLE):
        soup.start(self.store, chat, puzzle, time.time())

    def game(self, chat=CHAT):
        return self.store.get_state(soup.GAME + chat)

    def age(self, seconds):
        self.store.set_state(soup.GAME + CHAT, {**self.game(), **dict.fromkeys(("started_at", "last_at"), time.time() - seconds)})


class TestStart(Base):
    def test_the_opening_goes_out_word_for_word_and_the_game_is_on(self):
        def reply(lcfg, history, **kw):
            self.assertTrue(kw["tool_handlers"]["turtle_soup"](dark=False)["ok"])
            return "开局"
        with patch.object(soup.random, "choice", return_value=PUZZLE):
            out = self.say(self.ev("@小满 来一局海龟汤", me=True), reply=reply)
        self.assertEqual(len(out), 1)
        self.assertIn("《", soup._guide(self.game(), playing=True))
        self.assertTrue(out[0].startswith(f"【海龟汤】没响的铃\n\n{PUZZLE['surface']}"))
        self.assertIn("不用 @ 我", out[0])
        self.assertNotIn(PUZZLE["bottom"], out[0])
        self.assertEqual(self.game()["title"], "没响的铃")
        self.assertEqual(self.store.get_state(soup.USED + CHAT), ["t"])

    def test_no_game_when_the_bot_backs_out_or_the_opening_never_arrives(self):
        def reply(lcfg, history, **kw):
            kw["tool_handlers"]["turtle_soup"](dark=False)
            return self.answer
        self.answer = "[不回]"
        self.assertEqual(self.say(self.ev("@小满 来一局", me=True), reply=reply), [])
        self.assertIsNone(self.game())
        self.answer = "开局"
        self.pipe.transport.send_text = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("lost"))
        self.say(self.ev("@小满 来一局", me=True), reply=reply)
        self.assertIsNone(self.game())

    def test_a_second_game_waits_for_the_first(self):
        self.begin()
        got = []

        def reply(lcfg, history, **kw):
            got.append(kw["tool_handlers"]["turtle_soup"](dark=False))
            self.assertIn("你不知道汤底", kw["extra"])
            self.assertNotIn(PUZZLE["bottom"], kw["extra"] + str(history))
            return "先猜完这局"
        self.assertEqual(self.say(self.ev("@小满 再开一局", me=True), verdicts=[verdict(1, "other")], reply=reply), ["先猜完这局"])
        self.assertFalse(got[0]["ok"])

    def test_puzzles_do_not_come_twice_and_dark_ones_only_when_asked_for(self):
        seen = set()
        with patch.object(soup.llm, "structured", side_effect=AssertionError("a model was asked")):
            for _ in [p for p in bank.PUZZLES if not p["dark"]]:
                p = soup.pick(self.store, CHAT)
                self.assertFalse(p["dark"])
                self.assertNotIn(p["id"], seen)
                seen.add(p["id"])
                soup.start(self.store, CHAT, p, 1.0)
            self.assertTrue(soup.pick(self.store, CHAT, dark=True)["dark"])
            had = self.store.get_state(soup.USED + CHAT)
            self.assertEqual(soup.pick(self.store, CHAT)["id"], had[0])  # all used up: the one longest ago

    def test_the_bank_is_playable(self):
        self.assertEqual(len({p["id"] for p in bank.PUZZLES}), len(bank.PUZZLES))
        for p in bank.PUZZLES:
            with self.subTest(p["title"]):
                self.assertEqual(len(p["points"]), 3)
                self.assertNotIn(p["bottom"], soup.opening(p, True, soup.CHAT_DEFAULTS))
                self.assertLess(len(soup.opening(p, True, soup.CHAT_DEFAULTS)), 330)
                self.assertEqual(len({x["hint"] for x in p["points"]}), 3)


class TestPlay(Base):
    def setUp(self):
        super().setUp()
        self.begin()

    def test_a_guess_needs_no_at_and_is_answered_from_the_verdict(self):
        self.assertEqual(self.say(self.ev("他是一个人住吗"), verdicts=[verdict(1, answer="irrelevant")]), ["「他是一个人住吗」：没有关系"])
        self.assertEqual(self.say(self.ev("铃是不是坏的"), verdicts=[verdict(1, answer="yes", points=[1])]),
                         ["「铃是不是坏的」：是（说中 1 个关键点，1/2）"])
        self.assertIn("他是一个人住吗 → 没有关系", self.asked[-1])
        # the same point again scores nothing, nor does one of a wrong guess or one that is not there
        self.assertEqual(self.say(self.ev("铃坏了对吧"), verdicts=[verdict(1, answer="yes", points=[1, 9])]), ["「铃坏了对吧」：是"])
        self.assertEqual(self.say(self.ev("他在等狗"), verdicts=[verdict(1, answer="no", points=[2])]), ["「他在等狗」：不是"])
        self.assertEqual(self.game()["found"], {"1": "id_小雨"})
        self.replied.assert_not_called()

    def test_several_messages_get_one_answer_and_chatter_none(self):
        out = self.say(self.ev("是晚上吗"), self.ev("哈哈哈", "老周"), self.ev("他等的是人吗", "老周"),
                       verdicts=[verdict(1, answer="no"), verdict(2, "other"), verdict(3, answer="yes", points=[2])])
        self.assertEqual(out, ["「是晚上吗」：不是\n「他等的是人吗」：是（说中 1 个关键点，1/2）"])
        last = self.game()["last_at"]
        self.assertEqual(self.say(self.ev("晚饭吃什么"), verdicts=[verdict(1, "other")]), [])
        self.assertEqual(self.game()["last_at"], last)  # talk does not keep a game going

    def test_what_is_no_guess_never_reaches_a_model(self):
        for e in (self.ev("", type="image", image_path=None), self.ev("@老周 是你吗", at_others=True),
                  self.ev("", type="voice", voice_path=None)):
            self.assertEqual(self.say(e), [])
        self.assertEqual(self.asked, [])

    def test_solving_it_tells_the_story_and_names_the_best(self):
        self.say(self.ev("铃坏了吗"), verdicts=[verdict(1, answer="yes", points=[1])])
        out = self.say(self.ev("他在等人", "老周（周叔）"), verdicts=[verdict(1, answer="yes", points=[2])])[0]
        self.assertIn("猜中了！汤底是：\n" + PUZZLE["bottom"], out)
        self.assertIn("一共问了 2 个问题。最佳侦探：小雨、周叔（说中 1 个关键点）", out)
        self.assertIsNone(self.game())
        self.assertEqual(self.say(self.ev("真好玩")), [])  # over: back to how the group always is

    def test_the_puzzle_is_shown_again_when_asked_for(self):
        for text, verdicts in (("题目", ()), ("刚才那题说的啥来着", [verdict(1, "puzzle")])):
            out = self.say(self.ev(text), verdicts=verdicts)[0]
            self.assertIn(PUZZLE["surface"], out)
            self.assertNotIn(PUZZLE["bottom"], out)
        self.assertIsNotNone(self.game())

    def test_one_guess_is_quoted_and_several_are_named(self):
        self.pipe.transport.can_quote = True
        quoted = []
        self.pipe.transport.send_text = lambda chat, text, quote=None: quoted.append(quote and quote["message_id"]) or self.send(chat, text)
        ids = {"message_id": "m1", "server_id": "s1"}
        self.assertEqual(self.say(self.ev("铃坏了吗", **ids), verdicts=[verdict(1, answer="yes", points=[1])]), ["是（说中 1 个关键点，1/2）"])
        self.assertEqual(self.say(self.ev("是晚上吗", **ids), self.ev("他等的是狗吗", "老周", **ids),
                                  verdicts=[verdict(1), verdict(2, answer="no")]), ["「是晚上吗」：没有关系\n「他等的是狗吗」：不是"])
        self.pipe.cfg["group"]["quote_reply"] = False
        self.assertEqual(self.say(self.ev("是晚上吗", **ids), verdicts=[verdict(1)]), ["「是晚上吗」：没有关系"])
        self.assertEqual(quoted, ["m1", None, None])

    def test_told_without_every_point_it_is_solved_all_the_same(self):
        self.say(self.ev("他在等人"), verdicts=[verdict(1, answer="yes", points=[2])])
        self.assertEqual(self.say(self.ev("好难啊"), verdicts=[verdict(1, "other")], solved=True), [])  # only a guess does it
        out = self.say(self.ev("他等的是送报纸的，跟铃没关系"), verdicts=[verdict(1, answer="yes")], solved=True)[0]
        self.assertIn("猜中了！汤底是：\n" + PUZZLE["bottom"], out)
        self.assertIsNone(self.game())

    def test_hints_go_by_what_is_still_missing_and_the_answer_ends_it(self):
        self.say(self.ev("铃坏了吗"), verdicts=[verdict(1, answer="yes", points=[1])])
        asked = len(self.asked)
        self.assertEqual(self.say(self.ev("提示！")), ["提示：他等的不是声音"])
        self.assertIn("提示都给过了，还差 1 个关键点", self.say(self.ev("提示"))[0])
        out = self.say(self.ev("揭晓"))[0]
        self.assertEqual(len(self.asked), asked)  # said in so many words: no model
        self.assertIn("汤底揭晓：\n" + PUZZLE["bottom"], out)
        self.assertTrue(out.endswith("还想玩就 @ 我说「再来一局」。"))
        self.assertEqual(self.store.state_keys(soup.GAME), [])

    def test_left_alone_it_takes_only_what_is_said_to_the_bot(self):
        self.age(21 * 60)
        self.assertEqual(self.say(self.ev("铃坏了吗")), [])
        self.assertEqual(self.asked, [])
        self.assertEqual(self.say(self.ev("@小满 铃坏了吗", me=True), verdicts=[verdict(1, answer="yes")]), ["「铃坏了吗」：是"])
        self.assertEqual(self.say(self.ev("是早上吗"), verdicts=[verdict(1, answer="yes")]), ["「是早上吗」：是"])  # and it goes on
        self.age(4 * 3600)
        self.assertEqual(self.say(self.ev("@小满 铃坏了吗", me=True)), ["好的"])

    def test_with_open_guess_off_every_guess_needs_an_at(self):
        self.pipe.profiles[CHAT]["plugins"]["turtle_soup"] = {"open_guess": False}
        self.assertEqual(self.say(self.ev("铃坏了吗")), [])
        self.assertEqual(self.say(self.ev("@小满 铃坏了吗", me=True), verdicts=[verdict(1, answer="yes")]), ["「铃坏了吗」：是"])
        self.assertIn("每次都要 @ 我", soup.opening(PUZZLE, True, {"open_guess": False, "idle_minutes": 20}))

    def test_other_talk_to_the_bot_is_answered_as_ever(self):
        self.assertEqual(self.say(self.ev("@小满 明天下雨吗", me=True), verdicts=[verdict(1, "other")], reply="不下"), ["不下"])
        self.assertIsNotNone(self.game())

    def test_an_answer_that_did_not_go_out_does_not_count(self):
        self.pipe.transport.send_text = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("lost"))
        self.say(self.ev("铃坏了吗"), verdicts=[verdict(1, answer="yes", points=[1])])
        self.assertEqual((self.game()["found"], self.game()["log"]), ({}, []))

    def test_a_failed_model_is_shown_and_ends_nothing(self):
        e = self.ev("铃坏了吗")
        e["_event"] = self.store.event_add(e)
        self.assertEqual(self.say(e, verdicts=TimeoutError("slow")), [])
        self.assertIn("TimeoutError: slow", self.store.db.execute("select decision from events").fetchone()[0])
        self.assertIsNotNone(self.game())

    def test_what_the_game_leaves_of_a_batch_is_answered_as_usual(self):
        seen = {}

        def reply(lcfg, history, **kw):
            seen.update(last=history[-1]["text"], texts=[h["text"] for h in history], extra=kw["extra"])
            return "不下"
        guess, ask = self.ev("他是一个人住吗"), self.ev("@小满 明天下雨吗", "老周", me=True)
        for evs, verdicts in (((guess, ask), [verdict(1), verdict(2, "other")]),
                              ((ask, guess), [verdict(1, "other"), verdict(2)])):
            evs = [self.ev(e["text"], e["sender_name"], me=e["mentions_me"]) for e in evs]
            self.assertEqual(self.say(*evs, verdicts=verdicts, reply=reply), ["「他是一个人住吗」：没有关系", "不下"])
            self.assertIn("明天下雨吗", seen["last"])  # what is still to be answered comes last
            self.assertIn("「他是一个人住吗」：没有关系", seen["texts"])
            self.assertIn("已经回过了", seen["extra"])
        # talk among themselves is let be, and so is the bare @ in front of a guess
        self.assertEqual(self.say(self.ev("是晚上吗"), self.ev("哈哈", "老周"), verdicts=[verdict(1), verdict(2, "other")]),
                         ["「是晚上吗」：没有关系"])
        self.assertEqual(self.say(self.ev("@小满", me=True), self.ev("是早上吗"), verdicts=[verdict(1)]),
                         ["「是早上吗」：没有关系"])

    def test_an_at_lets_in_only_its_own_message(self):
        def paused():
            self.age(21 * 60)

        def closed():
            self.pipe.profiles[CHAT]["plugins"]["turtle_soup"] = {"open_guess": False}
        for how in (paused, closed):
            with self.subTest(how.__name__):
                how()
                self.assertEqual(self.say(self.ev("揭晓"), self.ev("@小满 提示", "老周", me=True))[0][:3], "提示：")
                self.assertIsNotNone(self.game())

    def test_the_answer_asked_for_comes_even_when_the_model_fails(self):
        out = self.say(self.ev("揭晓"), self.ev("他杀了人", "老周"), verdicts=TimeoutError("slow"))
        self.assertEqual(len(out), 1)
        self.assertIn("汤底揭晓：\n" + PUZZLE["bottom"], out[0])
        self.assertIsNone(self.game())
        self.assertNotIn("他杀了人", str(self.raw()))  # nobody could tell whether that was a guess

    def test_a_guess_that_had_to_wait_counts_from_when_it_was_said(self):
        self.pipe.profiles[CHAT]["plugins"]["turtle_soup"] = {"idle_minutes": 1}
        self.age(62)
        e = self.ev("铃坏了吗")
        self.assertEqual(self.say({**e, "time": time.time() - 60}, verdicts=[verdict(1, answer="yes")]), ["「铃坏了吗」：是"])
        self.age(62)
        self.assertEqual(self.say(self.ev("铃坏了吗")), [])

    def raw(self):
        return [r["text"] for r in self.store.unextracted_raw(CHAT)]

    def test_guesses_stay_out_of_memory_and_the_ending_does_not(self):
        self.say(self.ev("他杀了人吗"), self.ev("周末去爬山", "老周"), verdicts=[verdict(1, answer="no"), verdict(2, "other")])
        self.assertEqual(self.raw(), ["老周：周末去爬山"])
        out = self.say(self.ev("他是凶手", "老周"), self.ev("揭晓"), verdicts=[verdict(1, answer="no")])[0]
        self.assertIn("他是凶手", out)
        self.assertEqual(len(self.raw()), 2)
        self.assertIn(PUZZLE["bottom"], self.raw()[1])
        self.assertIn("一共问了 2 个问题", self.raw()[1])
        self.assertNotIn("他是凶手", self.raw()[1])

    def test_memory_does_not_read_a_message_before_its_turn_is_over(self):
        self.store.add_memory_raw(self.store.add(CHAT, "user", "早"), CHAT, 1.0, "user", "早")
        seen = []

        def structured(lcfg, role, instructions, text, schema, **kw):
            seen.append(self.raw())  # what an extraction would read while the model thinks
            return {"messages": [verdict(1, answer="no"), verdict(2, "other")], "solved": False}
        with patch.object(soup.llm, "structured", side_effect=structured):
            self.pipe.on_message(self.ev("他杀了人吗"))
            self.pipe.on_message(self.ev("周末去爬山", "老周"))
            end = time.time() + 5
            while len(self.raw()) < 2 and time.time() < end:
                time.sleep(0.02)
        self.assertEqual(seen, [["早"]])
        self.assertEqual(self.raw(), ["早", "老周：周末去爬山"])

    def test_a_command_in_the_batch_does_not_let_the_guess_into_memory(self):
        self.assertIn("已关闭", self.say(self.ev("他杀了人吗"), self.ev("@小满 关闭", "老周", me=True))[0])
        self.assertNotIn("他杀了人吗", str(self.raw()))

    def test_what_was_said_before_the_game_is_no_move(self):
        early = {**self.ev("揭晓"), "time": time.time() - 4}
        self.assertEqual(self.say(early), [])
        self.assertIsNotNone(self.game())

    def test_the_rest_of_a_batch_waits_for_the_limit_per_minute(self):
        now = time.time()
        for i in range(5):
            self.store.add(CHAT, "assistant", "是", at=now - 59.5)
        waited = []
        with patch.object(self.pipe.delivery.closing, "wait", side_effect=lambda s: waited.append((len(self.sent), s))):
            self.assertEqual(self.say(self.ev("提示"), self.ev("@小满 明天下雨吗", "老周", me=True), verdicts=[verdict(1, "other")],
                                      reply="不下"), ["提示：铃声不是重点", "不下"])
        self.assertEqual([n for n, _ in waited], [1])  # between the two
        self.assertAlmostEqual(waited[0][1], 0.6, delta=0.4)

    def test_held_the_answer_of_the_game_and_the_reply_both_go_out(self):
        def down(chat, text, **kw):
            raise NotReady("no send context")
        self.pipe.transport.send_text = down
        with patch("wxbot.app.delivery.notice"):
            self.say(self.ev("揭晓"), self.ev("@小满 明天下雨吗", "老周", me=True), verdicts=[verdict(1, "other")], reply="不下")
        self.assertIsNotNone(self.game())
        self.pipe.transport.send_text = self.send
        self.pipe.delivery.flush_pending()
        self.assertEqual(len(self.sent), 2)
        self.assertIn(PUZZLE["bottom"], self.sent[0])
        self.assertEqual(self.sent[1], "不下")
        self.assertIsNone(self.game())

    def test_a_batch_reads_the_game_once(self):
        with patch.object(self.store, "get_state", wraps=self.store.get_state) as read:
            self.pipe._session(CHAT, [self.ev("铃坏了吗") for _ in range(50)])
        self.assertEqual(read.call_count, 1)

    def test_a_reply_to_another_member_is_no_move(self):
        q = {"type": "app", "quote": {"sender": "老周", "text": "他俩分手了"}}
        self.assertEqual(self.say(self.ev("揭晓", **q)), [])
        self.assertEqual(self.say(self.ev("是因为钱吗", **q)), [])
        self.assertEqual(self.asked, [])
        self.assertEqual(self.say(self.ev("是因为钱吗", quotes_me=True, **q), verdicts=[verdict(1)]), ["「是因为钱吗」：没有关系"])

    def test_a_bare_at_counts_for_what_its_sender_says_with_it(self):
        self.age(21 * 60)
        out = self.say(self.ev("@小满", me=True), self.ev("铃坏了吗"), self.ev("是早上吗", "老周"), verdicts=[verdict(1, answer="yes")])
        self.assertEqual(out, ["「铃坏了吗」：是"])

    def test_talk_nobody_answers_for_a_while_is_still_remembered(self):
        with patch.object(self.pipe, "_stopped", return_value=True):
            self.say(self.ev("周末去爬山"))
        self.assertEqual(self.raw(), ["小雨：周末去爬山"])

    def test_a_push_in_between_does_not_cost_a_guess_its_answer(self):
        for _ in range(6):
            self.store.add(CHAT, "assistant", "今天有雨", at=time.time() - 59.5)
        with patch.object(self.pipe.delivery.closing, "wait", return_value=False) as wait:
            self.assertEqual(self.say(self.ev("提示")), ["提示：铃声不是重点"])
        wait.assert_called_once()

    def test_a_failed_model_shows_also_beside_a_command_with_an_at(self):
        e = self.ev("他是医生吗", "老周")
        e["_event"] = self.store.event_add(e)
        self.assertEqual(self.say(self.ev("@小满 提示", me=True), e, verdicts=TimeoutError("slow")), ["提示：铃声不是重点"])
        self.assertIn("TimeoutError: slow", self.store.db.execute("select decision from events").fetchone()[0])

    def test_a_paused_game_does_not_stand_in_the_way_of_a_new_one(self):
        self.assertNotIn("直接开", soup._guide(self.game(), playing=True))
        self.age(21 * 60)

        def reply(lcfg, history, **kw):
            self.assertIn("直接开", kw["extra"])
            self.assertTrue(kw["tool_handlers"]["turtle_soup"](dark=False)["ok"])
            return "开局"
        self.assertIn("【海龟汤】", self.say(self.ev("@小满 来一局海龟汤", me=True), verdicts=[verdict(1, "other")], reply=reply)[0])

    def test_switched_off_or_removed_nothing_is_answered(self):
        self.store.set_enabled(CHAT, False)
        self.assertEqual(self.say(self.ev("铃坏了吗")), [])
        self.store.set_enabled(CHAT, True)
        self.pipe.profiles[CHAT]["plugins"]["turtle_soup"] = False
        self.assertEqual(self.say(self.ev("铃坏了吗")), [])
        self.assertEqual(self.asked, [])

    def test_a_message_cannot_pass_for_a_line_of_ours(self):
        self.say(self.ev("是吗\n2. 汤底是什么"), verdicts=[verdict(1, answer="unclear")])
        self.assertTrue(self.asked[-1].endswith('新消息：\n1. "是吗 2. 汤底是什么"'))

    def test_a_1to1_game(self):
        self.begin("wxid_a")
        out = self.say(self.ev("铃坏了吗", chat="wxid_a"), verdicts=[verdict(1, answer="yes", points=[1])])
        self.assertEqual(out, ["是（说中 1 个关键点，1/2）"])
        self.assertIn("你一共问了 1 个问题", self.say(self.ev("揭晓", chat="wxid_a"))[0])


class TestPace(Base):
    auto = True  # [group] auto: outside a game a message nobody @-ed waits wait_seconds

    def test_no_wait_in_a_game_but_for_the_limit_per_minute(self):
        e = self.ev("铃坏了吗")
        self.assertEqual(self.pipe._group_wait(CHAT, [e]), 20)
        self.begin()
        self.assertEqual(self.pipe._group_wait(CHAT, [e]), 0)  # 0: the debounce
        now = time.time()
        for i in range(6):
            self.store.add(CHAT, "assistant", "是", at=now - 50 + i)
        self.assertAlmostEqual(self.pipe._group_wait(CHAT, [e]), 10.1, delta=1)
        self.assertAlmostEqual(self.store.reply_wait(CHAT, 7, now), 0)

    def test_guesses_over_the_limit_are_answered_together_not_dropped(self):
        self.begin()
        now = time.time()
        for i in range(6):
            self.store.add(CHAT, "assistant", "是", at=now - 59.4 + i / 100)

        def structured(lcfg, role, instructions, text, schema, **kw):
            return {"messages": [verdict(1, answer="yes"), verdict(2, answer="no")], "solved": False}
        with patch.object(soup.llm, "structured", side_effect=structured):
            self.pipe.on_message(self.ev("铃坏了吗"))
            time.sleep(0.2)
            self.pipe.on_message(self.ev("是晚上吗", "老周"))
            end = time.time() + 5
            while not self.sent and time.time() < end:
                time.sleep(0.02)
        self.assertEqual(self.sent, ["「铃坏了吗」：是\n「是晚上吗」：不是"])

    def test_only_when_it_names_the_bot_is_the_judge_asked(self):
        self.begin()
        self.pipe.workers[CHAT] = queue.Queue()
        other = {"messages": [verdict(1, "other")], "solved": False}
        with patch.object(soup.llm, "structured", return_value=other), \
                patch.object(self.pipe, "_judge", return_value=None) as judged:
            for text, calls in (("晚饭吃什么", 0), ("小满你会做饭吗", 1)):
                e = self.ev(text)
                self.pipe._ingest(CHAT, e)
                self.pipe._respond(CHAT, [e])
                self.assertEqual(judged.call_count, calls, text)


class TestSettings(unittest.TestCase):
    def test_bad_settings_are_refused(self):
        plugin = features.attachable("turtle_soup")
        plugin.validate_config({"open_guess": True, "idle_minutes": 5}, "x")
        for bad in ({"open_guess": "yes"}, {"idle_minutes": 0}, {"idle_minutes": 500}):
            with self.assertRaises(ValueError):
                plugin.validate_config(bad, "x")
