"""The bot account's stickers from the official client's databases (local transport): its favorites and installed
packs in `emoticon.db`, and the stickers received earlier in 开启 chats. Sticker files and tagging live in
`wxbot/media/emoticons.py`, what the reply model may send in `wxbot/features/emoji.py`.
"""
import glob
import os

from ai import usage

from ...media import emoticons
from ...media.emoticons import MEDIA_DIR
from .livedb import LiveDB
from .source import text_of
from .wxcrypto import key_for_db


def sync_emoticon_db(store, acc: str, keys: dict, cfg=None, llm_cfg: dict | None = None, *,
                     tag_limit: int = 20, media_dir: str = MEDIA_DIR) -> dict:
    """Import the bot account's favorite and store stickers from WeChat's `emoticon.db` into `store`.
    With `llm_cfg`, also downloads & vision-tags up to `tag_limit` untagged favorites."""
    stats = {"fav_imported": 0, "store_imported": 0, "tagged": 0}
    db_path = os.path.join(acc, "db_storage", "emoticon", "emoticon.db")
    if not os.path.isfile(db_path):
        return stats
    db = LiveDB(db_path, key_for_db(db_path, keys, acc))
    db.refresh()
    con = db.connect()
    to_tag: list[dict] = []
    try:
        # kNonStoreEmoticonTable also caches stickers seen elsewhere: only the ones in an order table are favorites
        favs = {r[0].lower() for t in ("kFavEmoticonOrderTable", "kCustomEmoticonOrderTable")
                for r in con.execute(f"select md5 from {t}") if r[0]}
        for etype, md5, caption, prod, aes_key, thumb, cdn, extern, enc in con.execute(
            "select type, md5, caption, product_id, aes_key, thumb_url, cdn_url, extern_url, encrypt_url "
            "from kNonStoreEmoticonTable"
        ):
            md5 = (md5 or "").lower()
            if md5 not in favs or not emoticons.is_real_md5(md5) or etype == 3:
                continue
            info = {"md5": md5, "emoji_type": etype or 0, "product_id": prod or "",
                    "official_desc": (caption or "").strip(), "aes_key": (aes_key or "").lower(),
                    "thumb_url": thumb or "", "cdn_url": cdn or "", "extern_url": extern or "",
                    "encrypt_url": enc or ""}
            if not emoticons._described(store.upsert_sticker(**info, source="wechat_fav")):
                to_tag.append(info)
            stats["fav_imported"] += 1

        # installed official store packs: caption (and pack name) stand in for a vision summary
        packs = dict(con.execute("select package_id_, package_name_ from kStoreEmoticonPackageTable"))
        captions: dict[str, dict[str, str]] = {}
        for md5, lang, cap in con.execute("select md5_, language_, caption_ from kStoreEmoticonCaptionsTable"):
            if md5 and cap:
                captions.setdefault(md5.lower(), {})[(lang or "default").lower()] = cap.strip()
        for pid, md5, etype, size in con.execute(
            "select package_id_, md5_, type_, emoticon_size_ from kStoreEmoticonFilesTable"
        ):
            md5 = (md5 or "").lower()
            if not emoticons.is_real_md5(md5):
                continue
            cap = emoticons.pick_caption(captions.get(md5, {}))
            store.upsert_sticker(md5=md5, source="wechat_store", file_len=size or 0, emoji_type=etype or 0,
                                 product_id=pid or "",
                                 official_desc=emoticons.format_pack_desc(packs.get(pid) or "", cap))
            stats["store_imported"] += 1
    finally:
        con.close()

    if llm_cfg:
        with usage.scope(feature="emoji", action="sync_tag"):
            for info in to_tag[:tag_limit]:
                st = emoticons._ensure_described(info, store, llm_cfg, cfg, source="wechat_fav", media_dir=media_dir)
                stats["tagged"] += emoticons._described(st)
    stats["untagged"] = len(to_tag) - stats["tagged"]
    return stats


def backfill_received_stickers(store, acc: str, keys: dict, on_chats: set[str], cfg=None,
                               llm_cfg: dict | None = None, *, limit: int = 30,
                               media_dir: str = MEDIA_DIR) -> dict:
    """Import type-47 stickers previously received in 开启 chats (`on_chats`) from message_*.db.
    Never touches 关闭 chats."""
    want = {"Msg_" + emoticons._md5(c.encode()) for c in on_chats}
    found: dict[str, dict] = {}
    for path in sorted(glob.glob(os.path.join(acc, "db_storage", "message", "message_[0-9]*.db"))):
        db = LiveDB(path, key_for_db(path, keys, acc))
        db.refresh()
        con = db.connect()
        try:
            tables = {r[0] for r in con.execute("select name from sqlite_master where type='table' and name like 'Msg_%'")}
            for t in tables & want:
                for content, ct in con.execute(
                    f"select message_content, WCDB_CT_message_content from '{t}' "
                    f"where (local_type & 0xffffffff) = 47 order by create_time desc limit 100"
                ):
                    info = emoticons.parse_emoji_xml(text_of(content, ct))
                    if emoticons.is_real_md5(info["md5"]) and info["emoji_type"] != 3:
                        found.setdefault(info["md5"], info)
        finally:
            con.close()

    stats = {"found": len(found), "tagged": 0}
    collect = emoticons.settings(cfg)["collect_received"]
    with usage.scope(feature="emoji", action="sync_tag"):
        for info in found.values():
            st = store.upsert_sticker(**info, source="received", default_sendable=collect)
            if llm_cfg and stats["tagged"] < limit and not st["summary"]:
                stats["tagged"] += bool(emoticons._ensure_described(info, store, llm_cfg, cfg, media_dir=media_dir)["summary"])
    return stats
