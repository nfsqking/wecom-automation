"""使用合成数据验证数据库读取，不接触真实聊天记录。"""

import sqlite3
import tempfile
import shutil
import struct
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from wecom_automation import _database as db


class DatabaseTests(unittest.TestCase):
    def test_wal_snapshot_ignores_uncommitted_tail(self):
        with tempfile.TemporaryDirectory() as root:
            source = str(Path(root) / "source.db")
            target = str(Path(root) / "snapshot.db")
            with closing(sqlite3.connect(source)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("CREATE TABLE messages(body)")
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("INSERT INTO messages VALUES('committed')")
                conn.commit()
                wal = Path(source + "-wal")
                raw = wal.read_bytes()
                last = raw[-(24 + db.PAGE_SIZE):]
                # 构造校验有效、但 db_size=0 未提交的尾帧。
                page_no = struct.unpack(">I", last[:4])[0]
                page = last[24:].replace(b"committed", b"uncommit!")
                prefix = struct.pack(">II", page_no, 0)
                endian = "<" if struct.unpack(">I", raw[:4])[0] == 0x377f0682 else ">"
                checksum = db._wal_checksum(prefix + page, endian, struct.unpack(">II", last[16:24]))
                with wal.open("ab") as handle:
                    handle.write(prefix + raw[16:24] + struct.pack(">II", *checksum) + page)
                with patch.object(db, "_decrypt_database", side_effect=lambda src, dst, key: shutil.copyfile(src, dst)), patch.object(
                    db, "_decrypt_page", side_effect=lambda key, data, number: data
                ):
                    db._decrypt_chat_database_with_wal(source, target, b"")
                with closing(sqlite3.connect(target)) as snapshot:
                    self.assertEqual(snapshot.execute("SELECT body FROM messages").fetchall(), [("committed",)])

    def test_aes_known_vector_and_invalid_protobuf(self):
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        iv = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        encrypted = bytes.fromhex("7649abac8119b246cee98e9b12e9197d")
        self.assertEqual(db._pure_python_cbc_decrypt(key, iv, encrypted).hex(),
                         "6bc1bee22e409f96e93d7e117393172a")
        with self.assertRaises(ValueError):
            db._protobuf_fields(b"\x0a\x08abc")

    def test_group_lookup_rejects_unowned_account(self):
        with patch.object(db, "_candidate_data_dirs", return_value=["unused"]), patch.object(
            db, "_db_owner_pids", return_value=[]
        ), patch.object(db, "_ensure_chat_database") as decrypt:
            with self.assertRaises(db.GroupOpenError):
                db.find_group_roomid("测试群", pid=42)
            decrypt.assert_not_called()

    def test_read_messages_and_ambiguous_groups(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "1" / "Data"
            directory.mkdir(parents=True)
            session = directory / "session.db"
            with closing(sqlite3.connect(session)) as conn:
                conn.executescript("""
                    CREATE TABLE conversation_table(id, name, roomname_remark, local_member_info);
                    INSERT INTO conversation_table VALUES('R:123', '测试群', '备注', NULL);
                    CREATE TABLE conversation_user_table(conversation_id, user_id, nick_name);
                    INSERT INTO conversation_user_table VALUES('R:123', 2, '群昵称');
                """)
            with closing(sqlite3.connect(directory / "user.db")) as conn:
                conn.executescript("""
                    CREATE TABLE user_table(id, name, real_name, account, external_corp_name, corp_id, pb_content);
                    INSERT INTO user_table VALUES(1, '自己', '', '', '', 100, NULL);
                    INSERT INTO user_table VALUES(2, '张三', '', '', '', 100, NULL);
                """)
            # 文本消息：文本段(kind=0)内的 UTF-8 字符串。
            text = b"\x0a\x0a\x08\x00\x12\x06\x0a\x04same"
            with closing(sqlite3.connect(directory / "message.db")) as conn:
                conn.execute("CREATE TABLE message_table(message_id, server_id, sequence, sender_id, content_type, send_time, content, extra_content, conversation_id)")
                conn.executemany("INSERT INTO message_table VALUES(?, ?, ?, 2, 0, ?, ?, NULL, 'R:123')",
                                 [(1, 10, 1, 1700000000, text), (2, 11, 2, 1700000060, text)])
                conn.commit()
            with patch.object(db, "_candidate_data_dirs", return_value=[str(directory)]), patch.object(
                db, "_db_owner_pids", return_value=[42]
            ), patch.object(db, "_ensure_chat_database", side_effect=lambda folder, name: str(Path(folder) / name)):
                records = db.read_current_chat(42, "测试群")
                self.assertEqual([item["message"] for item in records], ["same", "same"])
                self.assertEqual(records[0]["sender"], "群昵称")
                self.assertEqual(db.read_current_chat(42, "测试群", 1), records[-1:])
                self.assertEqual(db.read_current_chat(42, "测试群", start_time=records[-1]["sender_time"]), records[-1:])
                with self.assertRaises(db.GroupOpenError):
                    db.read_current_chat(42, "不存在的群")
            self.assertEqual(db._lookup_roomids(session, "备注"), ["123"])
            with closing(sqlite3.connect(session)) as conn:
                conn.execute("INSERT INTO conversation_table VALUES('R:456', '测试群', '', NULL)")
                conn.commit()
            with patch.object(db, "_ensure_chat_database", return_value=str(session)):
                with self.assertRaises(db.GroupOpenError):
                    db.find_group_roomid("测试群", data_dir=str(directory))


if __name__ == "__main__":
    unittest.main()
