"""ai/: roles -> models ([models] / [providers]), and the Chat Completions adapter behind the same tool loop."""
import copy
import json
import os
import tomllib
import unittest
from unittest.mock import patch

from fake_http import json_response
from helpers import isolate_keys

import ai
from ai import registry
from panel.api import config as config_api
from panel.api import credentials, shared
from panel.api import models as models_api
from wxbot.app import prompts
from wxbot.core.config import chat_llm_cfg, validate_config
from wxbot.core.paths import ROOT
from wxbot.infra import llm


class TestRegistry(unittest.TestCase):
    MODELS = {"reply": {"use": "openai/gpt-a", "effort": "low"},
              "vision": {"use": "reply", "effort": "high"},
              "video": {"use": "openrouter/bytedance-seed/seed-2.0-lite"},
              "memory": {"use": "vision"}}

    def test_aliases_params_and_defaults(self):
        cfg = {"models": self.MODELS}
        m = ai.resolve(cfg, "vision")
        self.assertEqual((m.provider, m.name, m.api, m.params), ("openai", "gpt-a", "responses", {"effort": "high"}))
        self.assertEqual(ai.resolve(cfg, "memory").params, {"effort": "low"})  # memory's own default is nearest
        v = ai.resolve(cfg, "video")  # the first "/" splits provider from model
        self.assertEqual((v.provider, v.name, v.api, v.key), ("openrouter", "bytedance-seed/seed-2.0-lite", "chat",
                                                              "openrouter_api_key"))
        self.assertEqual(ai.resolve(cfg, "judge").name, "gpt-a")  # not listed: follows reply
        self.assertEqual(v.params, {"thinking": False})  # the role's default params stay
        self.assertEqual(ai.resolve({}, "anything").name, registry.ROLES["reply"].default["use"].split("/", 1)[1])

    def test_video_cannot_follow_another_role(self):
        """回复 and the roles that follow it take no video: 视频理解 must name a model of its own."""
        for use in ("reply", "vision"):
            with self.assertRaisesRegex(ValueError, "视频理解.*不能跟随"):
                ai.resolve({"models": {"video": {"use": use}}}, "video")
            with self.assertRaisesRegex(ValueError, "视频理解"):
                registry.check({"models": {"video": {"use": use}}})
        self.assertEqual(ai.resolve({"models": {"memory": {"use": "vision"}}}, "memory").provider, "deepseek")

    def test_a_table_without_use_keeps_the_default_model(self):
        """Setting only a role's params leaves its model as it was (review 2026-11-29)."""
        v = ai.resolve({"models": {"video": {"thinking": True}}}, "video")
        self.assertEqual((v.provider, v.name, v.params), ("ark", "doubao-seed-2-1-lite-260915", {"thinking": True}))
        r = ai.resolve({"models": {"reply": {"effort": "high"}}}, "reply")
        self.assertEqual((r.name, r.params), ("deepseek-flash", {"effort": "high"}))
        for bad, why in ((" ", "models.reply.use"), ("openai/", "供应商/模型"), ("/x", "供应商/模型")):
            with self.assertRaisesRegex(ValueError, why):
                ai.resolve({"models": {"reply": {"use": bad}}}, "reply")
        with self.assertRaisesRegex(ValueError, "必须是表"):
            validate_config({"models": {"reply": "openai/gpt-x"}})

    def test_config_toml_lists_the_role_defaults(self):
        """config.toml's [models] and ROLES are the same tables: one can't drift from the other."""
        with open(os.path.join(ROOT, "config.toml"), "rb") as f:
            models = tomllib.load(f)["models"]
        self.assertEqual(models, {k: r.default for k, r in registry.ROLES.items()})

    def test_providers_from_config_and_errors(self):
        cfg = {"models": {"reply": {"use": "local/qwen-x"}},
               "providers": {"local": {"api": "chat", "base_url": "http://127.0.0.1:8000/v1/"},
                             "ark": {"base_url": "https://ark.example/api/v3"}}}
        m = ai.resolve(cfg, "reply")
        self.assertEqual((m.base_url, m.key), ("http://127.0.0.1:8000/v1", "local_api_key"))
        self.assertEqual(ai.providers(cfg)["ark"]["api"], "responses")  # a field overridden, the rest kept
        with self.assertRaisesRegex(ValueError, "供应商 nope"):
            ai.resolve({"models": {"reply": {"use": "nope/x"}}}, "reply")
        with self.assertRaisesRegex(ValueError, "循环"):
            ai.resolve({"models": {"reply": {"use": "vision"}, "vision": {"use": "reply"}}}, "reply")

    def test_chat_profile_overrides_one_role(self):
        cfg = {"models": self.MODELS,
               "chat_profiles": {"c1": {"models": {"reply": {"use": "deepseek/deepseek-chat"}}}}}
        m = ai.resolve(chat_llm_cfg(cfg, "c1"), "reply")
        self.assertEqual((m.provider, m.name, m.params), ("deepseek", "deepseek-chat", {"effort": "low"}))
        # the whole config with the chat's [models] (videos, links): the per-chat video model counts
        from wxbot.core.config import chat_models_cfg
        cfg["chat_profiles"]["c1"]["models"]["video"] = {"use": "ark/doubao-x"}
        self.assertEqual(ai.resolve(chat_models_cfg(cfg, "c1"), "video").provider, "ark")
        self.assertEqual(ai.resolve(chat_models_cfg(cfg, "c2"), "video").provider, "openrouter")
        self.assertEqual(ai.resolve(chat_llm_cfg(cfg, "c2"), "reply").provider, "openai")
        self.assertEqual(ai.resolve(chat_llm_cfg(cfg, "c1"), "vision").provider, "deepseek")

    def test_validation_rejects_moved_keys_and_bad_models(self):
        with self.assertRaisesRegex(ValueError, "llm.model 已移到 models.reply.use"):
            validate_config({"llm": {"model": "gpt-x"}})
        with self.assertRaisesRegex(ValueError, r"chat_profiles.c1.group.judge_model 已移到 chat_profiles.c1.models.judge.use"):
            validate_config({"chat_profiles": {"c1": {"group": {"judge_model": "x"}}}})
        with self.assertRaisesRegex(ValueError, "供应商 nope"):
            validate_config({"chat_profiles": {"c1": {"models": {"reply": {"use": "nope/x"}}}}})
        validate_config({"models": self.MODELS})


class TestChatAdapter(unittest.TestCase):
    CFG = {"models": {"reply": {"use": "openrouter/google/gemini-x", "effort": "low"}},
           "system_prompt": "sys", "web_search": True, "wechat_emoji": False}

    def test_reply_tool_round_through_chat_completions(self):
        r1 = json_response({"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "t1", "type": "function", "extra_content": {"google": {"thought_signature": "opaque"}},
             "function": {"name": "search_memory", "arguments": '{"query": "医院"}'}}]}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2}})
        r2 = json_response({"choices": [{"message": {"content": "周五去医院"}}]})
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", side_effect=[r1, r2]) as post:
            out = prompts.reply(self.CFG, [{"role": "user", "text": "哪天去医院", "image_path": None}],
                                tools=[{"type": "function", "name": "search_memory", "parameters": {"type": "object"}}],
                                tool_handlers={"search_memory": lambda query: {"day": "周五"}})
        self.assertEqual(out, "周五去医院")
        url, first = post.call_args_list[0].args[0], post.call_args_list[0].kwargs["json"]
        self.assertEqual(url, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(first["model"], "google/gemini-x")
        self.assertEqual(first["messages"][0]["role"], "system")
        self.assertEqual(first["messages"][1], {"role": "user", "content": "哪天去医院"})  # text only: one string
        self.assertEqual(first["tools"][0]["function"]["name"], "search_memory")
        self.assertEqual(first["reasoning"], {"effort": "low"})  # OpenRouter's reasoning field
        self.assertEqual(first["plugins"], [{"id": "web"}])      # its web search
        second = post.call_args_list[1].kwargs["json"]["messages"]
        self.assertEqual(second[-2]["tool_calls"][0]["id"], "t1")
        self.assertEqual(second[-2]["tool_calls"][0]["extra_content"], {"google": {"thought_signature": "opaque"}})
        self.assertEqual(second[-1], {"role": "tool", "tool_call_id": "t1", "content": json.dumps({"day": "周五"}, ensure_ascii=False)})

    def test_structured_schema_deepseek_search_and_no_search_provider(self):
        cfg = {"models": {"memory": {"use": "deepseek/deepseek-flash", "effort": "high"}}}
        no_search = {"models": {"memory": {"use": "moonshot/kimi"}}}
        with patch("ai.keys.get", return_value="k"), \
             patch("httpx.post", return_value=json_response({"choices": [{"message": {"content": '{"ok": true}'}}]})) as post:
            self.assertEqual(llm.structured(cfg, "memory", "ins", "text", {"type": "object"}, name="m"), {"ok": True})
            prompts.generate(cfg, "ins", "text", web_search=True, role="memory")
            prompts.generate(no_search, "ins", "text", web_search=True, role="memory")  # moonshot can't search: skipped
        body = post.call_args_list[0].kwargs["json"]
        self.assertEqual(body["response_format"]["json_schema"]["name"], "m")
        self.assertEqual(body["reasoning_effort"], "high")
        self.assertEqual(post.call_args_list[1].kwargs["json"]["tools"],
                         [{"type": "deepseek_web_search", "name": "deepseek_web_search"}])
        self.assertNotIn("plugins", post.call_args_list[1].kwargs["json"])
        self.assertNotIn("tools", post.call_args_list[2].kwargs["json"])
        self.assertNotIn("plugins", post.call_args_list[2].kwargs["json"])

    def test_chat_enable_thinking_and_provider_body(self):
        ok = json_response({"choices": [{"message": {"content": "好"}}]})
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=ok) as post:
            for spec in ({"use": "qianfan/ernie-5.1", "effort": "high", "thinking": True},
                         {"use": "qianfan/ernie-5.1", "effort": "low", "thinking": False},
                         {"use": "minimax/MiniMax-M3", "effort": "low"}):
                ai.generate({"models": {"reply": spec}}, "reply", "s", [{"role": "user", "content": "q"}])
        on, off, mm = (c.kwargs["json"] for c in post.call_args_list)
        self.assertEqual((on["enable_thinking"], on["reasoning_effort"]), (True, "high"))
        self.assertEqual(off["enable_thinking"], False)
        self.assertNotIn("reasoning_effort", off)  # thinking off drops effort
        self.assertEqual((mm["reasoning_split"], mm["reasoning_effort"], mm["model"]), (True, "low", "MiniMax-M3"))

    def test_errors_and_missing_key(self):
        with patch("ai.keys.get", return_value="k"), \
             patch("httpx.post", return_value=json_response({"error": {"message": "no credits"}})):
            with self.assertRaisesRegex(RuntimeError, "OpenRouter HTTP 200: no credits"):
                ai.generate(self.CFG, "reply", "s", [])
        with patch("ai.keys.get", return_value=""), self.assertRaisesRegex(RuntimeError, "openrouter_api_key"):
            ai.generate(self.CFG, "reply", "s", [])


class TestDecisionsAudioVideo(unittest.TestCase):
    def test_openai_decisions_choice_and_predicate(self):
        body = {"answers": [{"name": "to", "type": "choice", "choice": "bot", "confidence": 0.8},
                            {"name": "fact", "type": "predicate", "probability": 0.3}]}
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=json_response(body)) as post:
            a = ai.decide({"models": {"decide": {"use": "openai/gpt-6-luna"}}}, "decide", "规则", [{"type": "input_text", "text": "t"}],
                          {"to": {"type": "choice", "instructions": "跟谁？", "choices": {"bot": "你", "none": "没人"}},
                           "fact": {"type": "predicate", "instructions": "要回吗？"}})
        self.assertEqual(a, {"to": {"choice": "bot", "confidence": 0.8}, "fact": {"p": 0.3}})
        self.assertEqual(post.call_args.args[0], "https://api.openai.com/v1/decisions")
        sent = post.call_args.kwargs["json"]
        self.assertEqual((sent["model"], sent["input"][0]), ("gpt-6-luna", {"role": "developer", "content": "规则"}))
        self.assertEqual(sent["questions"][0]["choices"][1], {"value": "none", "description": "没人"})

    def test_gemini_decisions_audio_and_unsupported(self):
        body = {"answers": {"zh": {"type": "noul", "noul": 0.91234}}}
        with patch("ai.keys.get", return_value="gk"), patch("httpx.post", return_value=json_response(body)) as post:
            a = ai.decide({}, "gemini/gemini-decision-1", "这是一条微信语音。", [{"type": "input_audio", "data": "QUJD", "format": "wav"}],
                          {"zh": {"type": "predicate", "instructions": "普通话吗？", "yes": "是", "no": "不是"}})
        self.assertEqual(a, {"zh": {"p": 0.912}})
        sent = post.call_args.kwargs
        self.assertEqual(sent["headers"]["x-goog-api-key"], "gk")
        self.assertEqual(sent["json"]["input"], [{"type": "audio", "data": "QUJD", "mime_type": "audio/wav"}])
        self.assertEqual(sent["json"]["questions"]["zh"]["instructions"], "这是一条微信语音。普通话吗？")
        # audio needs a real Decisions API that hears it: no chat model stands in for it
        with patch("ai.keys.get", return_value="k"), self.assertRaisesRegex(RuntimeError, "没有听音频的 Decisions API"):
            ai.decide({}, "openai/gpt-6-luna", "", [{"type": "input_audio", "data": "QUJD"}], {})
        # every provider with a chat model serves text decisions (模拟打分); one with none can't, nor transcribe / video
        validate_config({"models": {"decide": {"use": "deepseek/x"}, "stt": {"use": "deepseek/asr"}}})
        validate_config({"models": {"decide": {"use": "gemini/gemini-decision-1"}, "video": {"use": "gemini/g"}}})
        with self.assertRaisesRegex(ValueError, "「发言判断（评分）」要用看文字的 Decisions API，火山豆包语音 没有"):
            validate_config({"models": {"decide": {"use": "volcspeech/bigmodel"}}})
        with self.assertRaisesRegex(ValueError, "「语音转写」要用语音转写接口，月之暗面 没有"):
            validate_config({"models": {"stt": {"use": "moonshot/kimi"}}})
        with self.assertRaisesRegex(ValueError, "「视频理解」要用能看视频的接口，DeepSeek 没有"):
            validate_config({"models": {"video": {"use": "deepseek/deepseek-chat"}}})
        with self.assertRaisesRegex(ValueError, "要用对话模型接口，火山豆包语音 没有"):
            validate_config({"models": {"reply": {"use": "volcspeech/bigmodel"}}})

    def test_gemini_decisions_text_images_and_choice(self):
        """Text and images go to Gemini's Decisions API too; the instructions lead the input once, a choice gets
        its criteria, and its answer's confidence is the chosen option's probability."""
        body = {"answers": {"to": {"type": "choice", "choice": "bot", "probabilities": {"bot": 0.7, "none": 0.3},
                                   "confidence": 0.5},
                            "fact": {"type": "noul", "noul": 0.42}}}
        with patch("ai.keys.get", return_value="gk"), patch("httpx.post", return_value=json_response(body)) as post:
            a = ai.decide({"models": {"decide": {"use": "gemini/gemini-decision-1"}}}, "decide", "规则",
                          [{"type": "input_text", "text": "消息"},
                           {"type": "input_image", "image_url": "data:image/png;base64,AAA", "detail": "low"}],
                          {"to": {"type": "choice", "instructions": "跟谁？", "choices": {"bot": "你", "none": "没人"}},
                           "fact": {"type": "predicate", "instructions": "要回吗？"}})
        self.assertEqual(a, {"to": {"choice": "bot", "confidence": 0.7}, "fact": {"p": 0.42}})
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["input"], [{"type": "text", "text": "规则\n\n"}, {"type": "text", "text": "消息"},
                                         {"type": "image", "data": "AAA", "mime_type": "image/png", "resolution": "low"}])
        self.assertEqual(sent["questions"]["to"], {"type": "choice", "instructions": "跟谁？",
                                                   "criteria": {"bot": "你", "none": "没人"}})
        self.assertEqual(sent["questions"]["fact"]["instructions"], "要回吗？")
        with patch("ai.keys.get", return_value="gk"), \
             patch("httpx.post", return_value=json_response({"answers": {"fact": {"type": "noul"}}})), \
             self.assertRaisesRegex(RuntimeError, "missing answer"):
            ai.decide({}, "gemini/gemini-decision-1", "", [{"type": "input_text", "text": "x"}],
                      {"fact": {"type": "predicate", "instructions": "?"}})

    def test_emulated_decisions_on_a_chat_model(self):
        """A provider without a Decisions API answers through its chat model: no JSON schema is sent (DeepSeek
        takes none), the first JSON object in the answer is read, probabilities are kept within 0–1."""
        answer = '好的：\n```json\n{"to": {"choice": "bot", "confidence": 0.8}, "fact": 1.3}\n```'
        ok = json_response({"choices": [{"message": {"content": answer}}]})
        qs = {"to": {"type": "choice", "instructions": "跟谁？", "choices": {"bot": "你", "none": "没人"}},
              "fact": {"type": "predicate", "instructions": "要回吗？", "yes": "要", "no": "不要"}}
        cfg = {"models": {"decide": {"use": "deepseek/deepseek-chat"}}}
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=ok) as post:
            a = ai.decide(cfg, "decide", "规则", [{"type": "input_text", "text": "消息"}], qs)
        self.assertEqual(a, {"to": {"choice": "bot", "confidence": 0.8}, "fact": {"p": 1.0}})
        body = post.call_args.kwargs["json"]
        self.assertEqual(post.call_args.args[0], "https://api.deepseek.com/chat/completions")
        self.assertNotIn("response_format", body)
        self.assertEqual(body["messages"][0], {"role": "system", "content": "规则"})
        ask = body["messages"][1]["content"]
        self.assertIn('"fact"：要回吗？（算是：要；不算：不要）', ask)
        self.assertIn("bot（你）；none（没人）", ask)
        for bad in ('{"to": {"choice": "maybe"}, "fact": 0.5}', "我觉得要回", '{"to": "bot"}'):
            with patch("ai.keys.get", return_value="k"), \
                 patch("httpx.post", return_value=json_response({"choices": [{"message": {"content": bad}}]})), \
                 self.assertRaisesRegex(RuntimeError, "模拟打分"):
                ai.decide(cfg, "decide", "", [{"type": "input_text", "text": "x"}], qs)
        self.assertEqual(registry.decisions_mode(registry.providers({})["deepseek"]), "chat")
        self.assertEqual(registry.decisions_mode(registry.providers({})["gemini"], "audio"), "native")
        self.assertIsNone(registry.decisions_mode(registry.providers({})["deepseek"], "audio"))

    def test_transcribe(self):
        oai_cfg = {"models": {"stt": {"use": "openai/gpt-transcribe"}}}
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=json_response({"text": "你好"})) as post:
            self.assertEqual(ai.transcribe(oai_cfg, "stt", b"RIFF", "提示", ["zh", "en"]), "你好")
            ai.transcribe({}, "siliconflow/FunAudioLLM/SenseVoiceSmall", b"RIFF", None, ["zh"])
            ai.transcribe(oai_cfg, "stt", b"RIFF", None, [])
            ai.transcribe({}, "zhipu/glm-asr-2512", b"RIFF", "提示", [])
        first, second, third, fourth = post.call_args_list
        self.assertEqual(first.args[0], "https://api.openai.com/v1/audio/transcriptions")
        self.assertEqual(first.kwargs["data"], {"model": "gpt-transcribe", "prompt": "提示", "languages[]": ["zh", "en"]})
        self.assertEqual(second.args[0], "https://api.siliconflow.cn/v1/audio/transcriptions")
        self.assertEqual(second.kwargs["data"], {"model": "FunAudioLLM/SenseVoiceSmall", "language": "zh"})
        self.assertNotIn("languages[]", third.kwargs["data"])
        self.assertEqual(fourth.args[0], "https://open.bigmodel.cn/api/paas/v4/audio/transcriptions")
        self.assertEqual(fourth.kwargs["data"], {"model": "glm-asr-2512", "prompt": "提示"})
        with self.assertRaisesRegex(RuntimeError, "没有语音转写接口"):
            ai.transcribe({}, "moonshot/x", b"", None)

    def test_transcribe_deepseek_and_volc(self):
        """DeepSeek: multipart `file` only (no model, prompt or language). 火山豆包语音: the flash API, base64 audio in
        JSON, X-Api-Key and the turbo resource; its status header says ok, silence or the error."""
        from types import SimpleNamespace
        with patch("ai.keys.get", return_value="k"), \
             patch("httpx.post", return_value=json_response({"request_id": "r", "text": "你好", "duration_ms": 900})) as post:
            self.assertEqual(ai.transcribe({"models": {"stt": {"use": "deepseek/asr"}}}, "stt", b"RIFF", "提示", ["zh"]), "你好")
        self.assertEqual(post.call_args.args[0], "https://api.deepseek.com/v1/tools/asr")
        self.assertEqual(post.call_args.kwargs["files"]["file"][1], b"RIFF")
        self.assertNotIn("data", post.call_args.kwargs)
        self.assertEqual(post.call_args.kwargs["headers"], {"Authorization": "Bearer k"})

        def volc(status, body, code=200):
            return SimpleNamespace(status_code=code, json=lambda: body, text=json.dumps(body),
                                   headers={"X-Api-Status-Code": status, "X-Api-Message": "bad audio"})
        cfg = {"models": {"stt": {"use": "volcspeech/bigmodel"}}}
        with patch("ai.keys.get", return_value="vk"), \
             patch("httpx.post", return_value=volc("20000000", {"result": {"text": "下午去公园"}})) as post:
            self.assertEqual(ai.transcribe(cfg, "stt", b"RIFF", "提示", ["zh"]), "下午去公园")
        self.assertEqual(post.call_args.args[0], "https://openspeech.bytedance.com/api/v3/auc/bigmodel/recognize/flash")
        h, body = post.call_args.kwargs["headers"], post.call_args.kwargs["json"]
        self.assertEqual((h["X-Api-Key"], h["X-Api-Resource-Id"], h["X-Api-Sequence"]), ("vk", "volc.bigasr.auc_turbo", "-1"))
        self.assertEqual((body["audio"], body["request"]["model_name"]), ({"data": "UklGRg==", "format": "wav"}, "bigmodel"))
        with patch("ai.keys.get", return_value="vk"), patch("httpx.post", return_value=volc("20000003", {})):
            self.assertEqual(ai.transcribe(cfg, "stt", b"RIFF"), "")
        with patch("ai.keys.get", return_value="vk"), patch("httpx.post", return_value=volc("45000151", {})), \
             self.assertRaisesRegex(RuntimeError, "火山豆包语音 HTTP 200: 45000151 bad audio"):
            ai.transcribe(cfg, "stt", b"RIFF")
        # it has no chat model
        with patch("ai.keys.get", return_value="vk"), self.assertRaisesRegex(RuntimeError, "没有对话模型"):
            ai.generate({}, "volcspeech/bigmodel", "", [])

    def test_transcribe_gemini(self):
        """Gemini native generateContent with inline base64 WAV: dedicated transcribe models send audio only;
        general multimodal Gemini models also get the prompt text; empty candidates return ""."""
        ok = {"candidates": [{"content": {"parts": [{"text": "想", "thought": True}, {"text": "明天上午九点见"}]}}],
              "usageMetadata": {"promptTokenCount": 96, "candidatesTokenCount": 8}}
        cfg = {"models": {"stt": {"use": "gemini/gemini-3.5-transcribe"}}}
        with patch("ai.keys.get", return_value="gk"), patch("httpx.post", return_value=json_response(ok)) as post:
            self.assertEqual(ai.transcribe(cfg, "stt", b"RIFF", "提示", ["zh"]), "明天上午九点见")
        self.assertEqual(post.call_args.args[0],
                         "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-transcribe:generateContent")
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], "gk")
        self.assertEqual(post.call_args.kwargs["json"],
                         {"contents": [{"role": "user", "parts": [
                             {"inline_data": {"mime_type": "audio/wav", "data": "UklGRg=="}}]}]})
        # general Gemini multimodal model gets the prompt alongside audio; custom base_url is respected
        cfg_gen = {"models": {"stt": {"use": "gemini/gemini-3.5-flash-lite"}},
                   "providers": {"gemini": {"base_url": "https://gproxy.example/v1beta/openai"}}}
        with patch("ai.keys.get", return_value="gk"), patch("httpx.post", return_value=json_response(ok)) as post:
            self.assertEqual(ai.transcribe(cfg_gen, "stt", b"RIFF", "微信语音提示", ["zh"]), "明天上午九点见")
        self.assertEqual(post.call_args.args[0],
                         "https://gproxy.example/v1beta/models/gemini-3.5-flash-lite:generateContent")
        self.assertEqual(post.call_args.kwargs["json"]["contents"][0]["parts"][1], {"text": "微信语音提示"})
        # silence (no candidates) returns ""; blocked raises
        with patch("ai.keys.get", return_value="gk"), patch("httpx.post", return_value=json_response({"candidates": []})):
            self.assertEqual(ai.transcribe(cfg, "stt", b"RIFF"), "")
        with patch("ai.keys.get", return_value="gk"), \
             patch("httpx.post", return_value=json_response({"promptFeedback": {"blockReason": "SAFETY"}})), \
             self.assertRaisesRegex(RuntimeError, "Gemini: no answer \\(SAFETY\\)"):
            ai.transcribe(cfg, "stt", b"RIFF")

    def test_video_parts_thinking_and_files(self):
        video = [{"role": "user", "content": [{"type": "input_video", "video_url": "data:video/mp4;base64,AA", "fps": 0.5},
                                              {"type": "input_text", "text": "总结"}]}]
        ok_chat = json_response({"choices": [{"message": {"content": "好"}}]})
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=ok_chat) as post:
            ai.generate({"models": {"v": {"use": "deepseek/deepseek-flash", "thinking": False}}}, "v", "", video)
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["messages"][0]["content"][0], {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,AA"}})
        self.assertEqual(body["thinking"], {"type": "disabled"})  # DeepSeek / Ark style
        # a file_id only exists on Ark: a chat provider can't take it
        with patch("ai.keys.get", return_value="k"), self.assertRaisesRegex(ValueError, "file_id"):
            ai.generate({}, "openrouter/x", "", [{"role": "user", "content": [{"type": "input_video", "file_id": "f"}]}])
        with self.assertRaisesRegex(RuntimeError, "没有文件上传接口"), ai.uploaded_video(
                {"models": {"video": {"use": "openrouter/bytedance-seed/seed-2.0-lite"}}}, "video", "/x.mp4", 1, 5):
            pass


class TestGeminiVideo(unittest.TestCase):
    VIDEO = [{"role": "user", "content": [{"type": "input_video", "video_url": "data:video/mp4;base64,AAAA", "fps": 0.5},
                                          {"type": "input_text", "text": "总结"}]}]
    OK = {"candidates": [{"content": {"parts": [{"text": "想", "thought": True}, {"text": "彩条和一句问候"}]}}],
          "usageMetadata": {"promptTokenCount": 300, "candidatesTokenCount": 10}}

    def test_inline_video_goes_to_generate_content(self):
        """Gemini's OpenAI-compatible endpoint takes no video: a request with one goes to generateContent, the
        video inline with its fps; thinking off asks for the low thinking level; thought parts are dropped."""
        cfg = {"models": {"video": {"use": "gemini/gemini-flash", "thinking": False}}}
        with patch("ai.keys.get", return_value="gk"), patch("httpx.post", return_value=json_response(self.OK)) as post:
            r = ai.generate(cfg, "video", "", self.VIDEO)
        self.assertEqual(r.text, "彩条和一句问候")
        self.assertEqual(post.call_args.args[0],
                         "https://generativelanguage.googleapis.com/v1beta/models/gemini-flash:generateContent")
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["contents"], [{"role": "user", "parts": [
            {"inline_data": {"mime_type": "video/mp4", "data": "AAAA"}, "video_metadata": {"fps": 0.5}}, {"text": "总结"}]}])
        self.assertEqual(body["generation_config"], {"thinking_config": {"thinking_level": "low"}})
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], "gk")
        # without a video, Gemini stays on its OpenAI-compatible endpoint
        with patch("ai.keys.get", return_value="gk"), \
             patch("httpx.post", return_value=json_response({"choices": [{"message": {"content": "好"}}]})) as post:
            ai.generate({}, "gemini/gemini-flash", "", [{"role": "user", "content": "hi"}])
        self.assertTrue(post.call_args.args[0].endswith("/v1beta/openai/chat/completions"))

    def test_files_api_upload_poll_and_delete(self):
        import tempfile
        from types import SimpleNamespace
        calls = []

        def send(url, method="post", **kw):
            calls.append((method, url, kw.get("headers", {}).get("X-Goog-Upload-Command")))
            if url.endswith("/upload/v1beta/files"):
                return SimpleNamespace(status_code=200, headers={"x-goog-upload-url": "https://up.example/u1"}, text="")
            if url == "https://up.example/u1":
                return json_response({"file": {"name": "files/abc", "uri": "https://g/files/abc", "state": "PROCESSING"}})
            if method == "get":
                return json_response({"state": "ACTIVE"})
            return json_response({})
        with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
            f.write(b"\x00" * 10)
            f.flush()
            with patch("ai.keys.get", return_value="gk"), patch("ai.http.send", side_effect=send), \
                 patch("ai.gemini.time.sleep"):
                with ai.uploaded_video({"models": {"video": {"use": "gemini/g"}}}, "video", f.name, 1.0, 30) as part:
                    self.assertEqual(part["file_uri"], "https://g/files/abc")
                    inner = calls[:]
        self.assertEqual([c[2] for c in inner[:2]], ["start", "upload, finalize"])
        self.assertEqual(inner[2][:2], ("get", "https://generativelanguage.googleapis.com/v1beta/files/abc"))
        self.assertEqual(calls[-1][:2], ("delete", "https://generativelanguage.googleapis.com/v1beta/files/abc"))
        self.assertEqual(ai.gemini._part({"type": "input_video", "file_uri": "https://g/files/abc", "fps": 1}),
                         {"file_data": {"mime_type": "video/mp4", "file_uri": "https://g/files/abc"},
                          "video_metadata": {"fps": 1.0}})


class TestEdgeCases(unittest.TestCase):
    OK = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "好"}]}]}

    def test_web_search_only_where_the_provider_has_it(self):
        """Ark speaks the Responses API but has no web_search tool: the request goes without it."""
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=json_response(self.OK)) as post:
            ai.generate({}, "ark/doubao-x", "s", [], web_search={"type": "web_search"})
            ai.generate({}, "openai/gpt-x", "s", [], web_search={"type": "web_search"}, max_tool_rounds=0)
        ark, oai = (c.kwargs["json"] for c in post.call_args_list)
        self.assertNotIn("tools", ark)
        self.assertEqual(oai["tools"], [{"type": "web_search"}])
        self.assertNotIn("tool_choice", oai)  # max_tool_rounds=0: the first round still searches

    def test_openrouter_last_round_and_reasoning_travel_back(self):
        call = {"id": "t1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
        r1 = json_response({"choices": [{"message": {"content": None, "tool_calls": [call],
                                                     "reasoning_details": [{"type": "reasoning.text", "text": "想想"}]}}]})
        r2 = json_response({"choices": [{"message": {"content": "答"}}]})
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", side_effect=[r1, r2]) as post:
            res = ai.generate({}, "openrouter/google/gemini-x", "s", [{"role": "user", "content": "q"}],
                              tools=[{"type": "function", "name": "f"}], handlers={"f": lambda: {"ok": 1}},
                              web_search={"type": "web_search"}, max_tool_rounds=1)
        self.assertEqual(res.text, "答")
        first, second = (c.kwargs["json"] for c in post.call_args_list)
        self.assertEqual(first["plugins"], [{"id": "web"}])
        self.assertEqual(second["tool_choice"], "none")
        self.assertNotIn("plugins", second)  # no search on the round told to answer
        self.assertEqual(second["messages"][2]["reasoning_details"], [{"type": "reasoning.text", "text": "想想"}])

    def test_timeout_from_the_whole_config(self):
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=json_response(self.OK)) as post:
            ai.generate({"llm": {"timeout_seconds": 42}}, "openai/gpt-x", "s", [])
            ai.generate({"timeout_seconds": 7}, "openai/gpt-x", "s", [], params={"temperature": 0})
        self.assertEqual(post.call_args_list[0].kwargs["timeout"].read, 42.0)
        self.assertEqual(post.call_args_list[1].kwargs["timeout"].read, 7.0)
        self.assertEqual(post.call_args_list[1].kwargs["json"]["temperature"], 0)

    def test_thinking_off_omits_effort_and_decisions_follow_base_url(self):
        ok_chat = json_response({"choices": [{"message": {"content": "好"}}]})
        ok_dec = json_response({"answers": [{"name": "q", "type": "predicate", "probability": 0.5}]})
        ok_gem = json_response({"answers": {"q": {"type": "noul", "noul": 0.8}}})
        with patch("ai.keys.get", return_value="k"), \
             patch("httpx.post", side_effect=[ok_chat, json_response(self.OK), ok_dec, ok_gem]) as post:
            ai.generate({"models": {"reply": {"use": "openrouter/x/m", "effort": "low", "thinking": False}}}, "reply", "s", [])
            ai.generate({"models": {"reply": {"use": "ark/doubao", "effort": "low", "thinking": False}}}, "reply", "s", [])
            ai.decide({"models": {"decide": {"use": "openai/gpt-6-luna"}},
                       "providers": {"openai": {"base_url": "https://proxy.example/v1"}}},
                      "decide", "s", [{"type": "input_text", "text": "t"}], {"q": {"type": "predicate", "instructions": "?"}})
            ai.decide({"providers": {"gemini": {"base_url": "https://gproxy.example/v1beta/openai"}}},
                      "gemini/gemini-decision-1", "s", [{"type": "input_audio", "data": "AA", "format": "wav"}],
                      {"q": {"type": "predicate", "instructions": "?"}})
        or_body, ark_body = post.call_args_list[0].kwargs["json"], post.call_args_list[1].kwargs["json"]
        self.assertEqual(or_body["reasoning"], {"enabled": False})
        self.assertEqual(ark_body["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning", ark_body)
        self.assertEqual(post.call_args_list[2].args[0], "https://proxy.example/v1/decisions")
        self.assertEqual(post.call_args_list[3].args[0], "https://gproxy.example/v1beta/decisions")
        # a gateway that serves the Decisions API elsewhere says so in decisions_url
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=ok_gem) as post:
            ai.decide({"providers": {"gemini": {"base_url": "https://gw.example/gemini",
                                                "decisions_url": "https://gw.example/gemini-decisions"}}},
                      "gemini/gemini-decision-1", "s", [{"type": "input_audio", "data": "AA", "format": "wav"}],
                      {"q": {"type": "predicate", "instructions": "?"}})
        self.assertEqual(post.call_args.args[0], "https://gw.example/gemini-decisions")
        # effort_dropped reflects whether the provider's thinking switch actually suppresses effort
        m = lambda use, **p: registry.resolve({"models": {"reply": {"use": use, **p}}}, "reply")  # noqa: E731
        self.assertTrue(registry.effort_dropped(m("ark/doubao", effort="low", thinking=False)))
        self.assertFalse(registry.effort_dropped(m("openai/gpt", effort="low", thinking=False)))  # no thinking switch
        self.assertFalse(registry.effort_dropped(m("deepseek/d", effort="low", thinking=True)))


class TestModelsPanel(unittest.TestCase):
    def test_capabilities_emulated_and_model_test(self):
        """The panel offers a role only the providers that can serve it, says when decisions are 模拟打分, fills in a
        provider's usual model, and 试一下 runs the role on a built-in sample, kept per role for the model set now."""
        import tempfile


        v = models_api.models_view({"models": {"decide": {"use": "deepseek/deepseek-chat"}}})
        roles, provs = {r["id"]: r for r in v["roles"]}, {p["id"]: p for p in v["providers"]}
        self.assertTrue(roles["decide"]["emulated"])
        self.assertFalse(roles["stt"]["emulated"])
        self.assertIn("decisions:text", provs["deepseek"]["can"])
        self.assertNotIn("decisions:text", provs["deepseek"]["native"])
        self.assertIn("decisions:text", provs["gemini"]["native"])
        self.assertEqual({pid for pid, p in provs.items() if "video" in p["can"]}, {"ark", "openrouter", "gemini"})
        self.assertEqual({pid for pid, p in provs.items() if "transcribe" in p["can"]},
                         {"openai", "deepseek", "volcspeech", "zhipu", "siliconflow", "gemini"})
        self.assertEqual(provs["volcspeech"]["can"], ["transcribe"])
        self.assertEqual((provs["deepseek"]["suggest"]["transcribe"], provs["volcspeech"]["suggest"]["transcribe"],
                          provs["gemini"]["suggest"]["transcribe"]),
                         ("asr", "bigmodel", "gemini-3.5-transcribe"))

        gem = {"candidates": [{"content": {"parts": [{"text": "彩色测试画面，有人约大家下午去公园散步。"}]}}]}
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "bot.db")
            cfg = {"models": {"video": {"use": "gemini/gemini-flash"}, "decide": {"use": "deepseek/d"}}}
            with patch("ai.keys.get", return_value="k"), patch.object(models_api, "DATA", d), \
                 patch("httpx.post", return_value=json_response(gem)) as post:
                t = models_api.test_model("video", cfg=cfg, db_path=db)
            self.assertTrue(t["ok"], t)
            self.assertEqual((t["use"], t["text"]), ("gemini/gemini-flash", "彩色测试画面，有人约大家下午去公园散步。"))
            part = post.call_args.kwargs["json"]["contents"][0]["parts"][0]
            self.assertEqual(part["inline_data"]["mime_type"], "video/mp4")  # the sample, inline as a real one goes
            self.assertEqual(os.listdir(os.path.join(d, "media")), [])  # its copy is gone
            emu = json_response({"choices": [{"message": {"content": '{"greeting": 0.9, "kind": {"choice": "invite", "confidence": 0.7}}'}}]})
            with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=emu):
                t = models_api.test_model("decide", cfg=cfg, db_path=db)
            self.assertEqual((t["ok"], t["mode"], t["text"]), (True, "模拟打分", "打招呼的概率 0.90；类型 invite（0.70）"))
            with patch("ai.keys.get", return_value=""):
                t = models_api.test_model("stt", cfg=cfg, db_path=db)
            self.assertFalse(t["ok"])
            self.assertIn("没有配置 API Key", t["error"])
            # kept per role; the list shows a test only while the role still uses that model
            tests = shared.get_store(db).get_state(models_api.MODEL_TESTS_KEY)
            self.assertEqual(set(tests), {"video", "decide", "stt"})
            shown = {r["id"]: r for r in models_api.models_view(cfg, tests=tests)["roles"]}
            self.assertTrue(shown["video"]["test"]["ok"])
            moved = {r["id"]: r for r in models_api.models_view(
                {"models": {**cfg["models"], "video": {"use": "ark/seed"}}}, tests=tests)["roles"]}
            self.assertNotIn("test", moved["video"])

    def test_each_role_tests_what_it_uses(self):
        """回复 must call a tool, 表情包识别 read an image, 判断 / 记忆 answer in a JSON schema; a chat's own model is
        tested in that chat and kept under it."""
        import tempfile


        self.assertEqual([models_api.test_kind(r) for r in ("reply", "vision", "judge", "memory", "summary", "video", "decide", "stt")],
                         ["tools", "image", "schema", "schema", "text", "video", "decisions:text", "transcribe"])
        chat = lambda text=None, call=False: json_response({"choices": [{"message": {  # noqa: E731
            "content": text, "tool_calls": [{"id": "c1", "function": {"name": "get_time", "arguments": "{}"}}] if call else None}}]})
        cfg = {"models": {"reply": {"use": "deepseek/d"}, "vision": {"use": "deepseek/d"}, "judge": {"use": "deepseek/d"}},
               "chat_profiles": {"c1": {"models": {"reply": {"use": "openrouter/x"}}}}}
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "bot.db")
            with patch("ai.keys.get", return_value="k"), patch("httpx.post", side_effect=[chat(call=True), chat("15:30 了")]) as post:
                t = models_api.test_model("reply", cfg=cfg, db_path=db)
            self.assertEqual((t["ok"], t["text"]), (True, "调用了 get_time → 15:30 了"))
            self.assertEqual(post.call_args_list[0].kwargs["json"]["tools"][0]["function"]["name"], "get_time")
            with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=chat("我不查")):
                t = models_api.test_model("reply", cfg=cfg, db_path=db)
            self.assertEqual((t["ok"], t["error"]), (False, "没有调用工具（回答：我不查）"))
            with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=chat("彩条")) as post:
                t = models_api.test_model("vision", cfg=cfg, db_path=db)
            self.assertTrue(t["ok"])
            self.assertTrue(post.call_args.kwargs["json"]["messages"][0]["content"][0]["image_url"]["url"].startswith("data:image/png"))
            with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=chat('{"answer": 2}')) as post:
                t = models_api.test_model("judge", cfg=cfg, db_path=db)
            self.assertEqual((t["ok"], t["text"]), (True, '按 JSON 格式回答：{"answer": 2}'))
            self.assertEqual(post.call_args.kwargs["json"]["response_format"]["type"], "json_schema")
            with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=chat("两个")):
                t = models_api.test_model("judge", cfg=cfg, db_path=db)
            self.assertIn("没按 JSON 格式回答", t["error"])
            with patch("ai.keys.get", return_value="k"), \
                 patch("httpx.post", side_effect=[chat(call=True), chat("好")]) as post:
                t = models_api.test_model("reply", chat="c1", cfg=cfg, db_path=db)
            self.assertEqual((t["ok"], t["use"]), (True, "openrouter/x"))
            self.assertTrue(post.call_args.args[0].startswith("https://openrouter.ai/"))
            tests = shared.get_store(db).get_state(models_api.MODEL_TESTS_KEY)
            self.assertEqual(tests["c1|reply"]["use"], "openrouter/x")
            self.assertEqual(tests["reply"]["use"], "deepseek/d")

    def test_view_and_key_save(self):
        from ai import keys

        isolate_keys(self, *keys.NAMES.values(), "LOCAL_API_KEY")
        cfg = {"models": {"reply": {"use": "deepseek/deepseek-chat", "thinking": True}, "extra": {"use": "reply"}},
               "providers": {"local": {"api": "chat", "base_url": "http://127.0.0.1:8000/v1"}}}
        v = models_api.models_view(cfg)
        roles = {r["id"]: r for r in v["roles"]}
        self.assertEqual((roles["reply"]["model"], roles["reply"]["key_set"]), ("DeepSeek · deepseek-chat", False))
        self.assertIs(roles["vision"]["params"]["thinking"], True)  # inherited from reply
        self.assertTrue(roles["vision"]["thinking"])
        self.assertEqual(roles["extra"]["label"], "extra")  # a role of the user's own shows too
        # inherited: what each param goes back to once the role's own value (config.local.toml) is reset
        v3 = models_api.models_view(
            {"models": {"reply": {"use": "deepseek/deepseek-chat", "effort": "low"},
                        "vision": {"use": "reply", "effort": "high"}}},
            {"models": {"vision": {"effort": "high"}}}, {"models": {}})
        r3 = {r["id"]: r for r in v3["roles"]}
        self.assertEqual(r3["vision"]["params"]["effort"], "high")
        self.assertEqual(r3["vision"]["inherited"]["effort"], "low")  # from reply, not ""
        self.assertEqual(r3["reply"]["inherited"]["effort"], "low")
        v4 = models_api.models_view(  # config.toml's own value is what a reset goes back to
            {"models": {"reply": {"use": "deepseek/deepseek-chat", "effort": "low"},
                        "vision": {"use": "reply", "effort": "high"}}},
            {"models": {"vision": {"effort": "high"}}}, {"models": {"vision": {"effort": "medium"}}})
        self.assertEqual({r["id"]: r for r in v4["roles"]}["vision"]["inherited"]["effort"], "medium")
        # thinking off on DeepSeek: the panel shows that effort isn't sent
        v5 = models_api.models_view({"models": {"summary": {"use": "deepseek/d", "effort": "high", "thinking": False}}})
        self.assertTrue({r["id"]: r for r in v5["roles"]}["summary"]["effort_dropped"])
        self.assertFalse(roles["reply"]["effort_dropped"])
        # a provider with a Decisions API: its URL, derived from base_url unless decisions_url says otherwise
        provs = {p["id"]: p for p in v["providers"]}
        self.assertEqual(provs["gemini"]["decisions_url"],
                         "https://generativelanguage.googleapis.com/v1beta/decisions")
        self.assertFalse(provs["gemini"]["decisions_url_local"])
        self.assertNotIn("decisions_url", provs["deepseek"])
        v6 = models_api.models_view(
            {"providers": {"gemini": {"base_url": "https://gw.example/g", "decisions_url": "https://gw.example/d/"}}},
            {"providers": {"gemini": {"decisions_url": "https://gw.example/d/"}}})
        g6 = {p["id"]: p for p in v6["providers"]}["gemini"]
        self.assertEqual((g6["decisions_url"], g6["decisions_url_default"], g6["decisions_url_local"]),
                         ("https://gw.example/d", "https://gw.example/g/decisions", True))
        cfg2 = {"models": {"reply": {"use": "local/qwen"}},
                "providers": {"local": {"api": "chat", "base_url": "http://127.0.0.1:8000/v1"}}}
        v2 = models_api.models_view(cfg2)
        self.assertIn(v2["providers"][0]["id"], ("local", "deepseek", "ark"))  # ones in use first
        self.assertIn("local", [p["id"] for p in v2["providers"] if p["used_by"]])
        # Custom [providers.local] key is accepted by save_secret without being listed in ai.keys.NAMES
        with patch.object(credentials, "load_config", return_value=cfg2), \
             patch.object(shared, "get_store"), patch.object(credentials.runtime, "forget_error"), \
             patch.object(config_api, "config_view", return_value={}):
            credentials.save_secret({"key": "local_api_key", "value": " sk-m \n"})
            self.assertEqual(keys.get("local_api_key"), "sk-m")
            credentials.save_secret({"key": "local_api_key", "remove": True})
            self.assertEqual(keys.get("local_api_key"), "")

    def test_roles_in_use_follow_the_modes_that_call_them(self):
        """模型与密钥 shows a role only while the bot calls it (any chat counting), and only those serve a provider."""
        from wxbot.core.config import _merge
        with open(os.path.join(ROOT, "config.toml"), "rb") as f:
            base = tomllib.load(f)
        use = lambda local: models_api.roles_in_use(_merge(copy.deepcopy(base), local))  # noqa: E731
        everything_off = {"stt": {"provider": "http", "url": "http://127.0.0.1:1/t", "fallback": ""},
                          "group": {"auto": False}, "emoji": {"enabled": False},
                          "links": {"enabled": False}, "files": {"enabled": False}, "video": {"enabled": False},
                          "media": {"record_max_images": 0}}
        # config.toml as shipped: 直接转写, 主动发言 by 打分, stickers, links, files, videos; no chat has memory / 主动消息
        self.assertEqual(use({}), {"reply", "summary", "decide", "vision", "link_summary", "video", "stt"})
        self.assertEqual(use(everything_off), {"reply", "summary"})
        self.assertIn("link_summary", use({**everything_off, "files": {"enabled": True}}))
        self.assertIn("link_summary", use({**everything_off, "media": {"record_max_images": 3}}))
        self.assertIn("stt", use({"stt": {"provider": "http", "url": "http://127.0.0.1:1/t"}}))  # the fallback
        self.assertEqual(use({"group": {"judge_api": "responses"}}) & {"judge", "decide"}, {"judge"})
        # one chat's own settings are enough
        chat = lambda prof: {**everything_off, "chat_profiles": {"g@chatroom": prof}}  # noqa: E731
        self.assertIn("judge", use(chat({"group": {"auto": True, "judge_api": "responses"}})))
        self.assertIn("vision", use(chat({"emoji": {"enabled": True}})))
        self.assertEqual(use(chat({"memory": True})) - use(everything_off), {"memory"})
        self.assertEqual(use(chat({"proactive": True})) - use(everything_off), {"proactive"})
        self.assertIn("decide", use(chat({"proactive": True, "plugins": {"news": True}})))  # news scores with it
        self.assertNotIn("decide", use(chat({"plugins": {"news": True}})))  # without 主动消息 news doesn't run
        self.assertIn("decide", use(chat({"proactive": True, "plugins": {"watch": True}})))
        own = {**chat({"proactive": True, "plugins": {"news": True}}), "plugins": {"news": {"judge_model": "openai/gpt-x"}}}
        self.assertNotIn("decide", use(own))  # its own model
        whole = _merge(copy.deepcopy(base), own)
        self.assertEqual(models_api.plugin_models(whole), {("重大新闻", "openai/gpt-x")})
        used = {p["id"]: p["used_by"] for p in models_api.models_view(base, in_use={"reply"}, plugins=models_api.plugin_models(whole))["providers"]}
        self.assertEqual(used["openai"], ["重大新闻"])
        # 深度分析: its settings are in a table of their own
        deep = lambda **tbl: models_api.plugin_models(_merge(copy.deepcopy(base), {  # noqa: E731
            **chat({"plugins": {"deep_analysis": True}}), "deep_analysis": tbl}))
        self.assertEqual(deep(), {("深度分析", "openai/gpt-6.2-sol")})
        self.assertEqual(deep(model=""), {("深度分析", "reply")})
        self.assertEqual(deep(enabled=False), set())
        # a role another one in use follows is in use too; a role of the user's own always is
        self.assertIn("vision", use({**everything_off, "models": {"summary": {"use": "vision"}}}))
        self.assertIn("mine", use({**everything_off, "models": {"mine": {"use": "reply"}}}))
        self.assertIsNone(models_api.roles_in_use({"stt": "not a table"}))  # hand-edited: the panel still draws
        # only roles in use serve a provider (用于 / 缺 Key)
        v = models_api.models_view(base, in_use={"reply", "summary"})
        rows = {r["id"]: r for r in v["roles"]}
        self.assertTrue(rows["reply"]["in_use"] and not rows["stt"]["in_use"])
        self.assertNotIn(rows["stt"]["label"], [x for p in v["providers"] for x in p["used_by"]])
        self.assertTrue(all(r["in_use"] for r in models_api.models_view(base)["roles"]))  # None: all


if __name__ == "__main__":
    unittest.main()
