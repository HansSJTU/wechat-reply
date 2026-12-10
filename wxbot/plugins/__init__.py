"""The per-chat features that push (天气, 行情, 新闻, PATH): each module declares its ChatAttachable and Pusher
slices (wxbot/features/__init__.py) and wxbot/bootstrap.py loads it. Global settings live in `[plugins.<id>]`,
per-chat ones in `[chat_profiles.<chat>.plugins.<id>]`."""
