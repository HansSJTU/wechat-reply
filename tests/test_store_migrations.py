"""Tests for Store's PRAGMA user_version schema migration runner (wxbot/core/store.py)."""
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

import wxbot.core.store as store_mod
from wxbot.core.store import MIGRATIONS, SCHEMA, SCHEMA_VERSION, Store, _migrate_v1, _split_sql


def _pragma_user_version(db_or_path) -> int:
    if isinstance(db_or_path, sqlite3.Connection):
        return int(db_or_path.execute("pragma user_version").fetchone()[0])
    con = sqlite3.connect(db_or_path)
    try:
        return int(con.execute("pragma user_version").fetchone()[0])
    finally:
        con.close()


def _table_names(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("select name from sqlite_master where type = 'table'")}


def _index_names(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("select name from sqlite_master where type = 'index' and sql is not null")}


def _column_names(db: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in db.execute(f"pragma table_info({table})")]


def _v1_store(path: str) -> Store:
    """A Store of the version that knew only v1 (its tables are today's SCHEMA)."""
    with patch.object(store_mod, "MIGRATIONS", (_migrate_v1,)):
        return Store(path)


class TestStoreMigrations(unittest.TestCase):
    def test_fresh_memory_and_file_db_initialize_to_schema_version(self):
        mem = Store(":memory:")
        try:
            self.assertEqual(SCHEMA_VERSION, len(MIGRATIONS))
            self.assertGreaterEqual(SCHEMA_VERSION, 1)
            self.assertEqual(_pragma_user_version(mem.db), SCHEMA_VERSION)
            self.assertIn("messages", _table_names(mem.db))
            self.assertIn("model_usage", _table_names(mem.db))
            self.assertIn("messages_chat_time", _index_names(mem.db))
        finally:
            mem.db.close()

        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sub", "bot.db")
            st = Store(p)
            try:
                self.assertEqual(_pragma_user_version(st.db), SCHEMA_VERSION)
                st.add("c1", "user", "hello", at=100.0)
            finally:
                st.db.close()
            self.assertEqual(_pragma_user_version(p), SCHEMA_VERSION)

            # Re-opening an up-to-date DB is a fast-path no-op and preserves data.
            st2 = Store(p)
            try:
                self.assertEqual(_pragma_user_version(st2.db), SCHEMA_VERSION)
                self.assertEqual([m["text"] for m in st2.history("c1", 0)], ["hello"])
            finally:
                st2.db.close()

    def test_fresh_db_takes_schema_fast_path_without_running_migrations(self):
        called = []

        def v1(db):
            called.append("v1")

        def v2(db):
            called.append("v2")

        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            with patch.object(store_mod, "MIGRATIONS", (v1, v2)):
                st = Store(p)
                try:
                    self.assertEqual(_pragma_user_version(st.db), 2)
                    self.assertEqual(called, [])
                    self.assertIn("messages", _table_names(st.db))
                finally:
                    st.db.close()

    def test_legacy_v0_db_with_messages_upgrades_without_data_loss_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            # Simulate a pre-versioning bot.db: full SCHEMA tables + historical rows, user_version == 0.
            raw = sqlite3.connect(p)
            raw.executescript(SCHEMA)
            raw.execute(
                "insert into messages (chat, time, role, text, meta) values (?, ?, ?, ?, ?)",
                ("chat1", 1000.0, "user", "老消息", '{"server_id": "s1"}'),
            )
            raw.execute(
                "insert into switches (chat, on_, at) values (?, ?, ?)",
                ("chat1", 1, 900.0),
            )
            raw.execute("pragma user_version = 0")
            raw.commit()
            raw.close()
            self.assertEqual(_pragma_user_version(p), 0)

            v1_calls = 0

            def spy_v1(db):
                nonlocal v1_calls
                v1_calls += 1
                _migrate_v1(db)

            with patch.object(store_mod, "MIGRATIONS", (spy_v1,)):
                st = Store(p)
                try:
                    self.assertEqual(_pragma_user_version(st.db), 1)
                    self.assertEqual(v1_calls, 1)
                    hist = st.history("chat1", 0)
                    self.assertEqual(len(hist), 1)
                    self.assertEqual(hist[0]["text"], "老消息")
                    self.assertEqual(hist[0]["server_id"], "s1")
                    self.assertTrue(st.enabled("chat1"))
                finally:
                    st.db.close()

                # Second open must be idempotent and must not re-run v1.
                st2 = Store(p)
                try:
                    self.assertEqual(_pragma_user_version(st2.db), 1)
                    self.assertEqual(v1_calls, 1)
                    self.assertEqual(len(st2.history("chat1", 0)), 1)
                finally:
                    st2.db.close()

    def test_minimal_legacy_v0_db_backfills_missing_tables_and_indexes(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            raw = sqlite3.connect(p)
            raw.execute(
                "create table messages ("
                "id integer primary key, chat text not null, time real not null, "
                "role text not null, text text not null default '', image_path text, meta text)"
            )
            raw.execute(
                "insert into messages (chat, time, role, text) values ('c1', 42.0, 'user', 'keep me')"
            )
            raw.commit()
            raw.close()

            st = Store(p)
            try:
                self.assertEqual(_pragma_user_version(st.db), SCHEMA_VERSION)
                tables = _table_names(st.db)
                self.assertTrue({"messages", "cursors", "stickers", "model_usage", "reminders"}.issubset(tables))
                self.assertIn("messages_chat_time", _index_names(st.db))
                self.assertIn("reminders_source", _index_names(st.db))
                self.assertEqual([m["text"] for m in st.history("c1", 0)], ["keep me"])
            finally:
                st.db.close()

    def test_v2_migration_alters_table_backfills_data_and_runs_once(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            st = _v1_store(p)
            st.add("c1", "user", "first", at=100.0)
            st.add("c1", "assistant", "second", at=101.0)
            st.db.close()
            self.assertEqual(_pragma_user_version(p), 1)

            calls = 0

            def migrate_v2(db: sqlite3.Connection) -> None:
                nonlocal calls
                calls += 1
                db.execute("alter table messages add column tag text not null default ''")
                db.execute("update messages set tag = 'backfilled:' || role")

            v2_schema = (
                SCHEMA
                + "\ncreate table if not exists migration_notes (id integer primary key, body text not null);"
                + "\ncreate index if not exists messages_tag on messages (tag);"
            )

            # Apply v2 via internal hook (includes new whole table + index on the ALTER'd column).
            st2 = _v1_store(p)
            try:
                st2._apply_migrations(migrations=(_migrate_v1, migrate_v2), schema=v2_schema)
                self.assertEqual(calls, 1)
                self.assertEqual(_pragma_user_version(st2.db), 2)
                self.assertIn("tag", _column_names(st2.db, "messages"))
                self.assertIn("migration_notes", _table_names(st2.db))
                self.assertIn("messages_tag", _index_names(st2.db))
                rows = st2.db.execute("select role, text, tag from messages order by id").fetchall()
                self.assertEqual(
                    rows,
                    [("user", "first", "backfilled:user"), ("assistant", "second", "backfilled:assistant")],
                )
                # Calling again does not re-execute v2.
                st2._apply_migrations(migrations=(_migrate_v1, migrate_v2), schema=v2_schema)
                self.assertEqual(calls, 1)
            finally:
                st2.db.close()

            # Reopening Store with MIGRATIONS at v2 also skips re-running migrate_v2.
            with patch.object(store_mod, "MIGRATIONS", (_migrate_v1, migrate_v2)):
                st3 = Store(p)
                try:
                    self.assertEqual(_pragma_user_version(st3.db), 2)
                    self.assertEqual(calls, 1)
                    self.assertEqual([m["text"] for m in st3.history("c1", 0)], ["first", "second"])
                finally:
                    st3.db.close()

    def test_v0_to_v2_runs_pending_migrations_in_order(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            raw = sqlite3.connect(p)
            raw.executescript(SCHEMA)
            raw.execute("insert into messages (chat, time, role, text) values ('c1', 10.0, 'user', 'v0 row')")
            raw.commit()
            raw.close()

            order = []

            def v1(db):
                order.append("v1")
                _migrate_v1(db)

            def v2(db):
                order.append("v2")
                db.execute("alter table messages add column rev integer not null default 0")
                db.execute("update messages set rev = 2")

            with patch.object(store_mod, "MIGRATIONS", (v1, v2)):
                st = Store(p)
                try:
                    self.assertEqual(order, ["v1", "v2"])
                    self.assertEqual(_pragma_user_version(st.db), 2)
                    rows = st.db.execute("select text, rev from messages").fetchall()
                    self.assertEqual(rows, [("v0 row", 2)])
                finally:
                    st.db.close()

    def test_failed_migration_rolls_back_atomically_and_preserves_version(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            st = _v1_store(p)
            st.add("c1", "user", "intact", at=50.0)

            def failing_v2(db: sqlite3.Connection) -> None:
                db.execute("alter table messages add column ghost text not null default ''")
                db.execute("update messages set text = 'corrupted'")
                raise RuntimeError("simulated migration failure")

            try:
                with self.assertRaisesRegex(RuntimeError, "simulated migration failure"):
                    st._apply_migrations(migrations=(_migrate_v1, failing_v2))

                self.assertFalse(st.db.in_transaction)
                self.assertEqual(_pragma_user_version(st.db), 1)
                self.assertNotIn("ghost", _column_names(st.db, "messages"))
                self.assertEqual([m["text"] for m in st.history("c1", 0)], ["intact"])
            finally:
                st.db.close()

            # Verify rolled-back state persisted on disk too.
            self.assertEqual(_pragma_user_version(p), 1)

    def test_failed_later_step_rolls_back_entire_batch_including_new_tables(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            st = _v1_store(p)
            st.add("c1", "user", "keep", at=60.0)

            def ok_v2(db: sqlite3.Connection) -> None:
                db.execute("alter table messages add column step2 text not null default 'v2'")

            def failing_v3(db: sqlite3.Connection) -> None:
                db.execute("update messages set text = 'broken'")
                raise ValueError("v3 boom")

            v3_schema = SCHEMA + "\ncreate table if not exists temp_v3 (id integer primary key);"

            try:
                with self.assertRaisesRegex(ValueError, "v3 boom"):
                    st._apply_migrations(migrations=(_migrate_v1, ok_v2, failing_v3), schema=v3_schema)

                self.assertFalse(st.db.in_transaction)
                self.assertEqual(_pragma_user_version(st.db), 1)
                self.assertNotIn("step2", _column_names(st.db, "messages"))
                self.assertNotIn("temp_v3", _table_names(st.db))
                self.assertEqual([m["text"] for m in st.history("c1", 0)], ["keep"])
            finally:
                st.db.close()

    def test_future_schema_version_raises_runtime_error_without_modifying_db(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "future.db")
            raw = sqlite3.connect(p)
            raw.execute("create table dummy (id integer primary key)")
            raw.execute(f"pragma user_version = {SCHEMA_VERSION + 5}")
            raw.commit()
            before_mode = raw.execute("pragma journal_mode").fetchone()[0]
            raw.close()

            with self.assertRaisesRegex(RuntimeError, rf"version {SCHEMA_VERSION + 5}.*supported version {SCHEMA_VERSION}"):
                Store(p)

            # Database file was neither downgraded nor had its journal mode altered.
            check = sqlite3.connect(p)
            try:
                self.assertEqual(_pragma_user_version(check), SCHEMA_VERSION + 5)
                self.assertEqual(check.execute("pragma journal_mode").fetchone()[0], before_mode)
            finally:
                check.close()

    def test_negative_schema_version_raises_runtime_error(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bad.db")
            raw = sqlite3.connect(p)
            raw.execute("pragma user_version = -1")
            raw.commit()
            raw.close()

            with self.assertRaisesRegex(RuntimeError, "Invalid database schema version -1"):
                Store(p)

    def test_concurrent_upgrade_rechecks_version_under_begin_immediate(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            st1 = _v1_store(p)
            st2 = _v1_store(p)
            st1.add("c1", "user", "hello", at=1.0)

            lock_acquired = threading.Event()
            release_writer = threading.Event()
            second_calls = 0

            def peer_v2():
                # Simulate another process holding BEGIN IMMEDIATE and upgrading v1 -> v2.
                con = sqlite3.connect(p, isolation_level=None, timeout=5.0)
                try:
                    con.execute("pragma busy_timeout=5000")
                    con.execute("begin immediate")
                    lock_acquired.set()
                    release_writer.wait(timeout=5.0)
                    con.execute("alter table messages add column peer_col text not null default 'ok'")
                    con.execute("pragma user_version = 2")
                    con.execute("commit")
                finally:
                    con.close()

            def local_v2(db: sqlite3.Connection) -> None:
                nonlocal second_calls
                second_calls += 1
                db.execute("alter table messages add column peer_col text not null default 'local'")

            t = threading.Thread(target=peer_v2)
            t.start()
            try:
                self.assertTrue(lock_acquired.wait(timeout=5.0))
                # Release peer shortly after st2 enters _apply_migrations and blocks on BEGIN IMMEDIATE.
                threading.Timer(0.05, release_writer.set).start()
                st2._apply_migrations(migrations=(_migrate_v1, local_v2))
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
                self.assertEqual(second_calls, 0, "second process must skip migration after peer commits v2")
                self.assertEqual(_pragma_user_version(st2.db), 2)
                val = st2.db.execute("select peer_col from messages").fetchone()[0]
                self.assertEqual(val, "ok")
            finally:
                release_writer.set()
                t.join(timeout=2.0)
                st1.db.close()
                st2.db.close()

    def test_concurrent_fresh_startup_and_readonly_reader(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            barrier = threading.Barrier(6)
            errors: list[BaseException] = []
            stores: list[Store] = []
            lock = threading.Lock()

            def open_store():
                try:
                    barrier.wait(timeout=5.0)
                    st = Store(p)
                    with lock:
                        stores.append(st)
                except BaseException as e:
                    with lock:
                        errors.append(e)

            threads = [threading.Thread(target=open_store) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

            try:
                self.assertEqual(errors, [])
                self.assertEqual(len(stores), 6)
                self.assertEqual(_pragma_user_version(p), SCHEMA_VERSION)
                # Panel chat_view opens bot.db read-only via URI mode=ro.
                ro = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
                try:
                    self.assertEqual(ro.execute("select count(*) from messages").fetchone()[0], 0)
                    self.assertEqual(ro.execute("select count(*) from switches").fetchone()[0], 0)
                finally:
                    ro.close()
            finally:
                for st in stores:
                    st.db.close()

    def test_concurrent_v0_to_v2_upgrade_executes_migration_once(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            raw = sqlite3.connect(p)
            raw.executescript(SCHEMA)
            raw.execute("insert into messages (chat, time, role, text) values ('c1', 1.0, 'user', 'old')")
            raw.commit()
            raw.close()

            barrier = threading.Barrier(4)
            v2_calls = 0
            lock = threading.Lock()
            errors: list[BaseException] = []
            stores: list[Store] = []

            def migrate_v2(db: sqlite3.Connection) -> None:
                nonlocal v2_calls
                with lock:
                    v2_calls += 1
                db.execute("alter table messages add column tag text not null default 'migrated'")

            def worker():
                try:
                    barrier.wait(timeout=5.0)
                    st = Store(p)
                    with lock:
                        stores.append(st)
                except BaseException as e:
                    with lock:
                        errors.append(e)

            with patch.object(store_mod, "MIGRATIONS", (_migrate_v1, migrate_v2)):
                threads = [threading.Thread(target=worker) for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10.0)

            try:
                self.assertEqual(errors, [])
                self.assertEqual(len(stores), 4)
                self.assertEqual(v2_calls, 1)
                self.assertEqual(_pragma_user_version(p), 2)
                rows = stores[0].db.execute("select text, tag from messages").fetchall()
                self.assertEqual(rows, [("old", "migrated")])
            finally:
                for st in stores:
                    st.db.close()

    def test_failed_migration_on_init_rolls_back_and_closes_db(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            st = _v1_store(p)
            st.add("c1", "user", "safe", at=1.0)
            st.db.close()

            def boom_v2(db: sqlite3.Connection) -> None:
                db.execute("alter table messages add column nope text")
                raise RuntimeError("init boom")

            with patch.object(store_mod, "MIGRATIONS", (_migrate_v1, boom_v2)):
                with self.assertRaisesRegex(RuntimeError, "init boom"):
                    Store(p)

            # DB on disk stays at v1 and can be opened cleanly by v1 Store.
            st2 = _v1_store(p)
            try:
                self.assertEqual(_pragma_user_version(st2.db), 1)
                self.assertNotIn("nope", _column_names(st2.db, "messages"))
                self.assertEqual([m["text"] for m in st2.history("c1", 0)], ["safe"])
            finally:
                st2.db.close()

    def test_split_sql_handles_comments_and_semicolons_in_literals(self):
        sql = """
        -- leading comment; with semicolon
        create table a (x text default 'p;q');
        /* block comment;
           spanning lines */
        create index idx_a on a (x);
        -- trailing comment without semicolon
        """
        stmts = _split_sql(sql)
        self.assertEqual(len(stmts), 2)
        con = sqlite3.connect(":memory:", isolation_level=None)
        try:
            con.execute("begin immediate")
            for s in stmts:
                con.execute(s)
            self.assertTrue(con.in_transaction)
            con.execute("commit")
            self.assertIn("a", _table_names(con))
            self.assertIn("idx_a", _index_names(con))
        finally:
            con.close()

    def test_v1_database_gets_the_inbox_and_keeps_its_data(self):
        """The upgrade every installed bot goes through: a v1 file has no inbox table."""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            st = _v1_store(p)
            st.add("c1", "user", "以前的消息", at=100.0)
            st.db.execute("drop table inbox")
            st.db.close()
            self.assertEqual(_pragma_user_version(p), 1)
            for _ in range(2):  # the second start finds nothing to do
                st = Store(p)
                try:
                    self.assertEqual(_pragma_user_version(st.db), SCHEMA_VERSION)
                    self.assertEqual([m["text"] for m in st.history("c1", 0)], ["以前的消息"])
                    self.assertEqual(st.inbox_take(), [])
                finally:
                    st.db.close()

    def test_v2_database_takes_the_old_jsonl_files_over(self):
        """v2 kept each message in messages.jsonl, its transcription and the judge's verdicts in two more files."""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            with patch.object(store_mod, "MIGRATIONS", (_migrate_v1, store_mod._migrate_v2)):
                st = Store(p)
            m1 = st.add("g@chatroom", "user", "甲：[链接] 两篇\n简介（https://a.example/1…）：第一篇\n简介（https://b.example/2…）：第二篇 ",
                        local_id=1)
            m2 = st.add("g@chatroom", "user", "甲：[语音] 你好", local_id="v2")
            st.db.execute("drop table events")
            st.db.close()
            voice = {"chat": "g@chatroom", "local_id": "v2", "type": "voice", "voice_path": "/x/v2_voice.wav", "time": 2}
            verdict = {"to": "none", "kind": "chat", "reply": True}
            files = {
                "messages.jsonl": [{"chat": "g@chatroom", "local_id": 1, "type": "app", "time": 1}, voice, voice,
                                   {"chat": "g@chatroom", "local_id": 3, "type": "text", "text": "一\u2028二", "time": 3}],
                "voice_stt.jsonl": [{"chat": "g@chatroom", "key": "v2_voice.wav", "text": "你好"}],
                "group_decisions.jsonl": [
                    {"at": "1", "chat": "g@chatroom", "ids": [1, "v2"], "new": ["", "你好"], "verdict": verdict, "skipped": None},
                    {"at": "2", "chat": "g@chatroom", "ids": ["v2"], "verdict": None, "skipped": "reply model backed out"}],
            }
            for name, rows in files.items():
                with open(os.path.join(d, name), "wb") as f:
                    f.write(b"\xff\n" + "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode()
                            + b'{"cut off by a cra')
            for _ in range(2):  # the second start takes nothing over again
                st = Store(p)
                try:
                    got = [(json.loads(ev).get("local_id"), mid, json.loads(stt or "{}").get("text"), json.loads(dec or "null"))
                           for ev, mid, stt, dec in st.db.execute("select event, msg_id, stt, decision from events order by id")]
                    self.assertEqual(got, [
                        (1, m1, None, None),
                        ("v2", m2, "你好", {"at": "1", "ids": [1, "v2"], "verdict": verdict, "skipped": "reply model backed out"}),
                        (3, None, None, None)])
                    self.assertEqual(st.briefs(m1), ["第一篇", "第二篇"])
                    self.assertEqual(st.db.execute("select json_extract(event, '$.text') from events where id = "
                                                   "(select max(id) from events)").fetchone()[0], "一\u2028二")
                finally:
                    st.db.close()
            self.assertEqual(sorted(os.listdir(d))[-3:], ["group_decisions.jsonl", "messages.jsonl", "voice_stt.jsonl"])

    def test_schema_hash_matches_schema_version(self):
        # Store skips re-running SCHEMA once user_version == SCHEMA_VERSION, so any edit to SCHEMA
        # must also append a migration to store.MIGRATIONS (bumping SCHEMA_VERSION) and update this pin.
        digest = hashlib.sha256(SCHEMA.encode()).hexdigest()[:16]
        self.assertEqual(
            (SCHEMA_VERSION, digest),
            (3, "bc9e9508fdf71dd7"),
            "SCHEMA changed: append a migration to wxbot/core/store.py MIGRATIONS (bumping SCHEMA_VERSION) "
            "and update this expected (SCHEMA_VERSION, digest) pin.",
        )


if __name__ == "__main__":
    unittest.main()
