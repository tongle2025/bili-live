"""Extract Bilibili cookies from local macOS browsers (Chrome/Chromium, Firefox, Safari).

Zero external dependencies: uses sqlite3, hashlib.pbkdf2_hmac, macOS CommonCrypto
via ctypes (CCCrypt), and `security find-generic-password` for Chromium Keychain.
"""

import ctypes
import hashlib
import shutil
import sqlite3
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SUPPORTED_BROWSERS = ("chrome", "firefox", "safari", "edge", "brave", "arc", "vivaldi", "chromium")

# (app_support_relpath, keychain_service, keychain_account)
CHROMIUM_SPECS: Dict[str, Tuple[str, str, str]] = {
    "chrome": ("Google/Chrome", "Chrome Safe Storage", "Chrome"),
    "edge": ("Microsoft Edge", "Microsoft Edge Safe Storage", "Microsoft Edge"),
    "brave": ("BraveSoftware/Brave-Browser", "Brave Safe Storage", "Brave"),
    "arc": ("Arc/User Data", "Arc Safe Storage", "Arc"),
    "vivaldi": ("Vivaldi", "Vivaldi Safe Storage", "Vivaldi"),
    "chromium": ("Chromium", "Chromium Safe Storage", "Chromium"),
}

FIREFOX_DIRS = (
    ("firefox", Path.home() / "Library" / "Application Support" / "Firefox" / "Profiles"),
    ("zen", Path.home() / "Library" / "Application Support" / "zen" / "Profiles"),
)

SAFARI_COOKIE_PATHS = (
    Path.home() / "Library" / "Containers" / "com.apple.Safari" / "Data" / "Library" / "Cookies" / "Cookies.binarycookies",
    Path.home() / "Library" / "Cookies" / "Cookies.binarycookies",
)

REQUIRED_BILI_KEYS = ("SESSDATA", "bili_jct")


class BrowserCookieError(Exception):
    """Raised when extracting cookies from a browser fails."""


def _aes_128_cbc_decrypt_pkcs7(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    """Decrypt AES-128-CBC with PKCS7 padding using macOS built-in CommonCrypto."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    kCCDecrypt = 1
    kCCAlgorithmAES128 = 0
    kCCOptionPKCS7Padding = 1

    out_len = len(ciphertext) + 16
    out_buf = ctypes.create_string_buffer(out_len)
    data_out_moved = ctypes.c_size_t(0)

    status = lib.CCCrypt(
        ctypes.c_uint32(kCCDecrypt),
        ctypes.c_uint32(kCCAlgorithmAES128),
        ctypes.c_uint32(kCCOptionPKCS7Padding),
        key,
        ctypes.c_size_t(len(key)),
        iv,
        ciphertext,
        ctypes.c_size_t(len(ciphertext)),
        out_buf,
        ctypes.c_size_t(out_len),
        ctypes.byref(data_out_moved),
    )
    if status != 0:
        raise BrowserCookieError(f"AES 解密失败 (CCCrypt status={status})")
    return out_buf.raw[: data_out_moved.value]


def _get_keychain_password(service: str, account: Optional[str] = None) -> str:
    cmd = ["security", "find-generic-password", "-w", "-s", service]
    if account:
        cmd.extend(["-a", account])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 and account:
        # Retry without -a in case account name differs
        proc = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", service],
            capture_output=True,
            text=True,
        )
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        raise BrowserCookieError(
            f"无法从 macOS 钥匙串读取「{service}」（可能需要点击允许访问钥匙串）：{err}"
        )
    return proc.stdout.strip()


def derive_chromium_key(password: str) -> bytes:
    return hashlib.pbkdf2_hmac("sha1", password.encode("utf-8"), b"saltysalt", 1003, dklen=16)


def decrypt_chromium_cookie_value(
    encrypted_value: bytes,
    key: bytes,
    host_key: str = "",
    db_version: int = 0,
) -> str:
    if not encrypted_value:
        return ""
    if encrypted_value[:3] in (b"v10", b"v11"):
        raw = _aes_128_cbc_decrypt_pkcs7(key, b" " * 16, encrypted_value[3:])
        # Chrome 130+ (DB version >= 24) prepends SHA-256(host_key) (32 bytes) to plaintext
        if host_key and len(raw) >= 32:
            if raw[:32] == hashlib.sha256(host_key.encode("utf-8")).digest():
                raw = raw[32:]
            elif db_version >= 24:
                raw = raw[32:]
        elif db_version >= 24 and len(raw) >= 32:
            raw = raw[32:]
        return raw.decode("utf-8", errors="ignore")
    return encrypted_value.decode("utf-8", errors="ignore")


def _copy_sqlite_to_temp(db_path: Path, tmp_dir: Path) -> Path:
    dst = tmp_dir / db_path.name
    shutil.copy2(db_path, dst)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            try:
                shutil.copy2(sidecar, Path(str(dst) + suffix))
            except OSError:
                pass
    return dst


def _find_chromium_cookie_dbs(base_dir: Path, profile: Optional[str] = None) -> List[Tuple[str, Path]]:
    if not base_dir.exists():
        return []
    candidates: List[Tuple[str, Path]] = []
    if profile:
        dirs = [base_dir / profile]
    else:
        dirs = [p for p in base_dir.iterdir() if p.is_dir()]

    for d in dirs:
        for rel in ("Cookies", "Network/Cookies"):
            p = d / rel
            if p.is_file():
                candidates.append((d.name, p))
                break

    # Prefer Default first, then most recently modified
    candidates.sort(key=lambda item: (0 if item[0] == "Default" else 1, -item[1].stat().st_mtime))
    return candidates


def _read_chromium_cookies(
    browser: str,
    profile: Optional[str] = None,
) -> Tuple[Dict[str, str], str]:
    rel_path, service, account = CHROMIUM_SPECS[browser]
    base_dir = Path.home() / "Library" / "Application Support" / rel_path
    dbs = _find_chromium_cookie_dbs(base_dir, profile=profile)
    if not dbs:
        raise BrowserCookieError(f"未找到 {browser} 的 Cookie 数据库（{base_dir}）")

    key: Optional[bytes] = None
    last_cookies: Dict[str, str] = {}
    last_source = f"{browser}"

    for prof_name, db_path in dbs:
        with tempfile.TemporaryDirectory() as td:
            copied = _copy_sqlite_to_temp(db_path, Path(td))
            conn = sqlite3.connect(f"file:{copied}?mode=ro", uri=True)
            try:
                db_version = 0
                try:
                    row = conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()
                    if row and str(row[0]).isdigit():
                        db_version = int(row[0])
                except sqlite3.Error:
                    pass

                rows = conn.execute(
                    """
                    SELECT host_key, name, value, encrypted_value
                    FROM cookies
                    WHERE host_key LIKE '%bilibili.com'
                    ORDER BY last_access_utc DESC
                    """
                ).fetchall()
            finally:
                conn.close()

        if not rows:
            continue

        cookies: Dict[str, str] = {}
        for host_key, name, plain_val, enc_val in rows:
            if name in cookies and cookies[name]:
                continue
            val = plain_val or ""
            if not val and enc_val:
                if key is None:
                    password = _get_keychain_password(service, account)
                    key = derive_chromium_key(password)
                val = decrypt_chromium_cookie_value(
                    bytes(enc_val), key, host_key=host_key or "", db_version=db_version
                )
            if val:
                cookies[name] = val

        source = f"{browser} ({prof_name})"
        if all(cookies.get(k) for k in REQUIRED_BILI_KEYS):
            return cookies, source
        if cookies and not last_cookies:
            last_cookies = cookies
            last_source = source

    if last_cookies:
        return last_cookies, last_source
    raise BrowserCookieError(f"{browser} 中未找到 bilibili.com 的 Cookie")


def _read_firefox_cookies(profile: Optional[str] = None) -> Tuple[Dict[str, str], str]:
    dbs: List[Tuple[str, Path]] = []
    for label, profiles_dir in FIREFOX_DIRS:
        if not profiles_dir.exists():
            continue
        for d in profiles_dir.iterdir():
            if not d.is_dir():
                continue
            if profile and profile not in d.name:
                continue
            p = d / "cookies.sqlite"
            if p.is_file():
                dbs.append((f"{label} ({d.name})", p))

    if not dbs:
        raise BrowserCookieError("未找到 Firefox 的 Cookie 数据库")

    dbs.sort(key=lambda item: -item[1].stat().st_mtime)
    last_cookies: Dict[str, str] = {}
    last_source = "firefox"

    for source, db_path in dbs:
        with tempfile.TemporaryDirectory() as td:
            copied = _copy_sqlite_to_temp(db_path, Path(td))
            conn = sqlite3.connect(f"file:{copied}?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    """
                    SELECT name, value
                    FROM moz_cookies
                    WHERE host LIKE '%bilibili.com'
                    ORDER BY lastAccessed DESC
                    """
                ).fetchall()
            finally:
                conn.close()

        cookies: Dict[str, str] = {}
        for name, val in rows:
            if name not in cookies and val:
                cookies[name] = val

        if all(cookies.get(k) for k in REQUIRED_BILI_KEYS):
            return cookies, source
        if cookies and not last_cookies:
            last_cookies = cookies
            last_source = source

    if last_cookies:
        return last_cookies, last_source
    raise BrowserCookieError("Firefox 中未找到 bilibili.com 的 Cookie")


def _read_cstring(buf: bytes, offset: int) -> str:
    if offset <= 0 or offset >= len(buf):
        return ""
    end = buf.find(b"\x00", offset)
    if end == -1:
        end = len(buf)
    return buf[offset:end].decode("utf-8", errors="ignore")


def parse_safari_binarycookies(data: bytes) -> List[Tuple[str, str, str]]:
    """Parse macOS Cookies.binarycookies bytes into (domain, name, value) tuples."""
    if len(data) < 8 or data[:4] != b"cook":
        raise BrowserCookieError("无效的 Safari binarycookies 文件")
    num_pages = struct.unpack(">I", data[4:8])[0]
    page_sizes = struct.unpack(f">{num_pages}I", data[8 : 8 + 4 * num_pages])

    results: List[Tuple[str, str, str]] = []
    pos = 8 + 4 * num_pages
    for size in page_sizes:
        page = data[pos : pos + size]
        pos += size
        if len(page) < 8:
            continue
        num_cookies = struct.unpack("<I", page[4:8])[0]
        offsets = struct.unpack(f"<{num_cookies}I", page[8 : 8 + 4 * num_cookies])
        for off in offsets:
            if off + 48 > len(page):
                continue
            cookie_size = struct.unpack("<I", page[off : off + 4])[0]
            chunk = page[off : off + cookie_size]
            if len(chunk) < 32:
                continue
            url_off, name_off, _path_off, val_off = struct.unpack("<4I", chunk[16:32])
            domain = _read_cstring(chunk, url_off)
            name = _read_cstring(chunk, name_off)
            value = _read_cstring(chunk, val_off)
            results.append((domain, name, value))
    return results


def _read_safari_cookies() -> Tuple[Dict[str, str], str]:
    cookie_file = next((p for p in SAFARI_COOKIE_PATHS if p.exists()), None)
    if cookie_file is None:
        raise BrowserCookieError("未找到 Safari 的 Cookies.binarycookies 文件")
    try:
        data = cookie_file.read_bytes()
    except PermissionError as e:
        raise BrowserCookieError(
            "读取 Safari Cookie 被系统拦截（需在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」授权当前终端）"
        ) from e

    cookies: Dict[str, str] = {}
    for domain, name, value in parse_safari_binarycookies(data):
        if "bilibili.com" in domain and name and value:
            cookies[name] = value

    if not cookies:
        raise BrowserCookieError("Safari 中未找到 bilibili.com 的 Cookie")
    return cookies, "safari"


def pull_browser_cookies(
    browser: str = "auto",
    profile: Optional[str] = None,
) -> Tuple[Dict[str, str], str]:
    """Pull bilibili.com cookies from the specified browser (or auto-detect)."""
    target = (browser or "auto").strip().lower()

    if target != "auto":
        if target in CHROMIUM_SPECS:
            return _read_chromium_cookies(target, profile=profile)
        if target in ("firefox", "zen"):
            return _read_firefox_cookies(profile=profile)
        if target == "safari":
            return _read_safari_cookies()
        raise BrowserCookieError(
            f"不支持的浏览器：{browser}（支持：auto, {', '.join(SUPPORTED_BROWSERS)}）"
        )

    errors: List[str] = []
    for candidate in SUPPORTED_BROWSERS:
        try:
            cookies, source = pull_browser_cookies(candidate, profile=profile)
            if all(cookies.get(k) for k in REQUIRED_BILI_KEYS):
                return cookies, source
            errors.append(f"{source}: 缺少登录字段 (SESSDATA/bili_jct)")
        except BrowserCookieError as e:
            errors.append(f"{candidate}: {e}")

    detail = "\n  - ".join(errors)
    raise BrowserCookieError(f"未能从任何浏览器拉取到有效的 B 站登录 Cookie：\n  - {detail}")
