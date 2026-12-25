"""A stand-in transport for pipeline tests: sends succeed, nothing is downloaded, override any attribute by keyword."""
from types import SimpleNamespace


class _EveryChat(dict):
    """`mode` of a transport that watches every chat, always on (tests that care pass their own)."""

    def get(self, chat, default=None):
        return super().get(chat, "always")

    def __contains__(self, chat):
        return True


def fake_transport(**kw):
    t = dict(kind="test", can_send_stickers=True, can_send_images=True, can_open_red_packets=False,
             supports_idempotency_key=False, can_quote=False, can_mention=False, set_typing=lambda chat, active: False,
             read_article=lambda mid: None, held_notice="held", mode=_EveryChat(), settle_ready=lambda timeout: None,
             send_text=lambda chat, text: {"client_msg_id": 1, "task_id": 1, "detail": "ok"},
             send_emoji=lambda chat, st: {"client_msg_id": "em", "new_msg_id": 1},
             send_image=lambda chat, data, **ikw: {"client_msg_id": "img", "new_msg_id": 1, "detail": "ok"},
             send_images=lambda chat, images, **ikw: [{"client_msg_id": f"img{i}", "new_msg_id": i, "detail": "ok"}
                                                      for i, _ in enumerate(images, start=1)],
             inspect_red_packet=lambda mid: {}, open_red_packet=lambda mid: {},
             video_downloader=lambda video: None, finder_downloader=lambda finder: None,
             fetch_file=lambda file_info, max_bytes, timeout: None,
             fetch_record_image=lambda message_id, item, max_bytes, timeout: None)
    t.update(kw)
    return SimpleNamespace(**t)
