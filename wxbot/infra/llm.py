"""L1: one-shot model calls (plain text, a JSON schema, Decisions API predicates) and cleaning their text;
the chat prompts that build on them are wxbot/app/prompts.py."""
import json
import re

import ai

# web search answers carry markdown citations; WeChat shows them raw
LINK = re.compile(r"\s*\(\[([^\]]*)\]\([^)]*\)\)|\[([^\]]*)\]\(https?://[^)]*\)")


def _unmark(text):
    """_clean for a piece of a text: its outer line breaks stay."""
    text = LINK.sub(lambda m: m.group(2) or "", text)  # drop "([site](url))", keep the text of "[text](url)"
    return text.replace("**", "")


def _clean(text):
    return _unmark(text).strip()


def complete(cfg, role, instructions, user_text, timeout=None):
    """The text of one answer from `role`'s model (no tools, no web search). `user_text` may also be a ready
    `input` list (e.g. with images)."""
    inp = _user(user_text) if isinstance(user_text, str) else user_text
    return ai.generate(cfg, role, instructions, inp, timeout=timeout).text


def _user(text):
    return [{"role": "user", "content": [{"type": "input_text", "text": text}]}]


# group messages name their sender `原名（群昵称）` (wxbot/transport/base.py member_label), `members` uses 原名
MEMBERS_HEAD = "群成员（消息里的发言人写作「微信名（群昵称）」，没有群昵称就只写微信名）："


def members_note(members):
    """The group's who-is-who as a prompt section ("" without one)."""
    return f"\n\n{MEMBERS_HEAD}\n{members}" if members else ""


def can_search(cfg, role="reply") -> bool:
    """`role`'s model can search the web in this chat ([llm] web_search is on and its provider has one)."""
    try:
        return bool(cfg.get("web_search", True) and ai.resolve(cfg, role).options.get("web_search"))
    except ValueError:  # a model that does not resolve: the call itself says what is wrong
        return False


def web_search_tool(cfg) -> dict:
    """The web_search tool for ai.generate, from the chat's [llm] table."""
    tool = {"type": "web_search"}
    if cfg.get("location"):  # e.g. {country = "CN", city = "Beijing"}: "今天天气" means here
        tool["user_location"] = {"type": "approximate", **cfg["location"]}
    return tool


def structured(cfg, role, instructions, user_text, schema, name="result", timeout=None):
    """One answer from `role`'s model in a strict JSON schema, parsed. `user_text` may also be a ready
    `input` list (e.g. with an image)."""
    inp = _user(user_text) if isinstance(user_text, str) else user_text
    return json.loads(ai.generate(cfg, role, instructions, inp, schema=schema, schema_name=name, timeout=timeout).text)


def decide_predicates(instructions, user_text, predicates: dict[str, str], timeout=20.0, cfg=None) -> dict[str, float]:
    """P(yes) of each named predicate about `user_text`, from the `decide` role's Decisions API."""
    a = ai.decide(cfg, "decide", instructions, [{"type": "input_text", "text": user_text}],
                  {k: {"type": "predicate", "instructions": v} for k, v in predicates.items()}, timeout=timeout)
    return {k: a[k]["p"] for k in predicates}
