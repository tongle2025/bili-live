"""Unit tests for bili_live."""

import ctypes
import hashlib
import struct
import tempfile
import unittest
from pathlib import Path

from bili_live.api import (
    danmaku_units,
    encode_wbi,
    extract_room_number,
    get_mixin_key,
    parse_cookie_string,
    split_danmaku,
)
from bili_live.browser_cookies import (
    decrypt_chromium_cookie_value,
    derive_chromium_key,
    parse_safari_binarycookies,
)
from bili_live.config import ConfigStore
from bili_live.player import build_player_command


class TestApiHelpers(unittest.TestCase):
    def test_extract_room_number(self):
        self.assertEqual(extract_room_number("21452505"), 21452505)
        self.assertEqual(extract_room_number("https://live.bilibili.com/21452505?from=search"), 21452505)
        self.assertEqual(extract_room_number("https://live.bilibili.com/blanc/6?liteVersion=true"), 6)
        self.assertIsNone(extract_room_number("not-a-room"))

    def test_extract_room_number_rejects_superscript(self):
        self.assertIsNone(extract_room_number("²"))

    def test_parse_cookie_string(self):
        c = parse_cookie_string("Cookie: SESSDATA=abc%2C123; bili_jct=xyz; DedeUserID=42;")
        self.assertEqual(c["SESSDATA"], "abc%2C123")
        self.assertEqual(c["bili_jct"], "xyz")
        self.assertEqual(c["DedeUserID"], "42")

    def test_wbi_signing_deterministic(self):
        img_key = "7cd084941338484aae1ad9425b84077c"
        sub_key = "4932caff0ff746eab6f01bf08b70ac45"
        mixin = get_mixin_key(img_key + sub_key)
        self.assertEqual(len(mixin), 32)
        q = encode_wbi({"web_location": "444.8"}, img_key, sub_key, wts=1700000000)
        self.assertIn("web_location=444.8", q)
        self.assertIn("wts=1700000000", q)
        self.assertIn("w_rid=", q)

    def test_danmaku_split(self):
        self.assertEqual(danmaku_units("abc"), 3)
        self.assertEqual(danmaku_units("你好"), 4)
        self.assertEqual(split_danmaku("你好世界", max_units=4), ["你好", "世界"])
        self.assertEqual(split_danmaku("hello world", max_units=40), ["hello world"])


class TestConfigAndPlayer(unittest.TestCase):
    def test_config_store_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.json"
            store = ConfigStore(p)
            store.upsert_room(21452505, name="测试主播", short_id=123)
            self.assertEqual(len(store.rooms), 1)
            self.assertEqual(store.find_room("1")["room_id"], 21452505)
            self.assertEqual(store.find_room("测试主播")["room_id"], 21452505)

            reloaded = ConfigStore(p)
            self.assertEqual(reloaded.rooms[0]["name"], "测试主播")
            removed = reloaded.remove_room("123")
            self.assertIsNotNone(removed)
            self.assertEqual(len(reloaded.rooms), 0)

    def test_iina_command_build(self):
        kind, cmd = build_player_command(
            "https://example.com/live.flv",
            title="测试房间",
            preferred="iina",
        )
        self.assertEqual(kind, "iina")
        self.assertIn("--no-stdin", cmd)
        self.assertTrue(any("--mpv-referrer=https://live.bilibili.com/" == a for a in cmd))
        self.assertTrue(any(a.startswith("--mpv-user-agent=") for a in cmd))
        self.assertEqual(cmd[-1], "https://example.com/live.flv")


class TestBrowserCookies(unittest.TestCase):
    def _encrypt_aes_cbc(self, key: bytes, plaintext: bytes) -> bytes:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        out_buf = ctypes.create_string_buffer(len(plaintext) + 32)
        moved = ctypes.c_size_t(0)
        status = lib.CCCrypt(
            ctypes.c_uint32(0),  # kCCEncrypt
            ctypes.c_uint32(0),  # kCCAlgorithmAES128
            ctypes.c_uint32(1),  # kCCOptionPKCS7Padding
            key,
            ctypes.c_size_t(len(key)),
            b" " * 16,
            plaintext,
            ctypes.c_size_t(len(plaintext)),
            out_buf,
            ctypes.c_size_t(len(out_buf)),
            ctypes.byref(moved),
        )
        self.assertEqual(status, 0)
        return b"v10" + out_buf.raw[: moved.value]

    def test_chromium_cookie_decrypt_legacy_and_v24(self):
        key = derive_chromium_key("test-secret")
        self.assertEqual(len(key), 16)

        # Legacy Chrome (<130)
        enc_old = self._encrypt_aes_cbc(key, b"my_sessdata_123")
        self.assertEqual(
            decrypt_chromium_cookie_value(enc_old, key, host_key=".bilibili.com", db_version=23),
            "my_sessdata_123",
        )

        # Chrome 130+ (DB version >= 24) with SHA-256(host_key) prefix
        host = ".bilibili.com"
        prefixed = hashlib.sha256(host.encode("utf-8")).digest() + b"my_bili_jct_456"
        enc_new = self._encrypt_aes_cbc(key, prefixed)
        self.assertEqual(
            decrypt_chromium_cookie_value(enc_new, key, host_key=host, db_version=24),
            "my_bili_jct_456",
        )

    def test_safari_binarycookies_parser(self):
        # Build minimal valid binarycookies payload with one cookie
        domain = b".bilibili.com\x00"
        name = b"SESSDATA\x00"
        path = b"/\x00"
        value = b"abc123\x00"
        header_len = 48
        url_off = header_len
        name_off = url_off + len(domain)
        path_off = name_off + len(name)
        val_off = path_off + len(path)
        cookie_size = val_off + len(value)
        cookie = (
            struct.pack("<IIII", cookie_size, 0, 0, 0)
            + struct.pack("<IIII", url_off, name_off, path_off, val_off)
            + b"\x00" * 16
            + domain
            + name
            + path
            + value
        )
        page_header = struct.pack("<III", 0x00000100, 1, 12)
        page = page_header + cookie + b"\x00\x00\x00\x00"
        blob = b"cook" + struct.pack(">II", 1, len(page)) + page

        parsed = parse_safari_binarycookies(blob)
        self.assertEqual(parsed, [(".bilibili.com", "SESSDATA", "abc123")])


if __name__ == "__main__":
    unittest.main()
