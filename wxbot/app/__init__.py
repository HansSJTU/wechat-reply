"""L5, the bot itself: what it does with a message and on a schedule, put together from the layers below.

bootstrap   loads every built-in reader and feature and installs them where lower layers look them up
delivery    outbound sending (text, images, image sets, stickers, proactive) and NotReady hold/retry queue
main        the commands (run, transport, status…) and the running bot: config hot-reload, housekeeping
pipeline    a message in → understood → judged (groups) → a reply with tools → sent
scheduler   reminders, watch items and the pushers' timed messages
understand  what a message carries: text, voice, images, videos, files, links, stickers
prompts     the reply, the group judge and summaries as model calls
housekeeping  nightly memory upkeep and pruning of old data

Nothing below imports from here (tests/test_layers.py); panel/ (L6) may.
"""
