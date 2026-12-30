"""Bilibili Live HTTP API client, WBI signing, stream resolver, and danmaku sender."""

import hashlib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

QN_LABELS = {
    30000: "杜比",
    25000: "真彩HDR",
    20000: "4K",
    10000: "原画",
    400: "蓝光",
    250: "超清",
    150: "高清",
    80: "流畅",
}

LIVE_STATUS_LABELS = {
    0: "未开播",
    1: "直播中",
    2: "轮播中",
}


class BiliApiError(Exception):
    """Raised when a Bilibili API request fails or returns a non-zero code."""


def parse_cookie_string(raw: str) -> Dict[str, str]:
    """Parse a raw Cookie header string into a key-value dict."""
    cookies: Dict[str, str] = {}
    cleaned = raw.strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned[7:].strip()
    for part in cleaned.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            cookies[k] = v
    return cookies


def format_cookie_header(cookies: Dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if v)


def extract_room_number(text: str) -> Optional[int]:
    """Extract numeric room ID from a URL or plain number string."""
    s = text.strip()
    if s.isdecimal():
        return int(s)
    m = re.search(r"live\.bilibili\.com/(?:blanc/|h5/)?(\d+)", s)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d{1,12})", s)
    if m:
        return int(m.group(1))
    return None


def get_mixin_key(orig: str) -> str:
    return "".join(orig[i] for i in MIXIN_KEY_ENC_TAB if i < len(orig))[:32]


def encode_wbi(params: Dict[str, Any], img_key: str, sub_key: str, wts: Optional[int] = None) -> str:
    """Sign query parameters using Bilibili WBI algorithm."""
    mixin_key = get_mixin_key(img_key + sub_key)
    current_time = int(time.time()) if wts is None else int(wts)
    params_with_wts = dict(params)
    params_with_wts["wts"] = current_time

    def _clean(val: Any) -> str:
        return re.sub(r"[!'()*]", "", str(val))

    sorted_items = sorted(params_with_wts.items(), key=lambda kv: kv[0])
    sorted_query = "&".join(
        f"{urllib.parse.quote(str(k), safe='')}={urllib.parse.quote(_clean(v), safe='')}"
        for k, v in sorted_items
    )
    w_rid = hashlib.md5((sorted_query + mixin_key).encode("utf-8")).hexdigest()

    base_query = "&".join(
        f"{urllib.parse.quote(str(k), safe='')}={urllib.parse.quote(_clean(v), safe='')}"
        for k, v in params.items()
    )
    if base_query:
        return f"{base_query}&w_rid={w_rid}&wts={current_time}"
    return f"w_rid={w_rid}&wts={current_time}"


def danmaku_units(text: str) -> int:
    """Compute Bilibili danmaku length units (ASCII printable=1, others=2)."""
    units = 0
    for ch in text:
        code = ord(ch)
        units += 1 if 32 <= code <= 126 else 2
    return units


def split_danmaku(text: str, max_units: int = 40) -> List[str]:
    """Split a long danmaku message into segments respecting max_units."""
    text = text.strip()
    if not text or max_units <= 0:
        return [text] if text else []
    if danmaku_units(text) <= max_units:
        return [text]

    parts: List[str] = []
    buf: List[str] = []
    buf_units = 0
    for ch in text:
        u = 1 if 32 <= ord(ch) <= 126 else 2
        if buf and buf_units + u > max_units:
            parts.append("".join(buf))
            buf = [ch]
            buf_units = u
        else:
            buf.append(ch)
            buf_units += u
    if buf:
        parts.append("".join(buf))
    return parts


def _build_multipart_form(fields: Dict[str, str]) -> Tuple[bytes, str]:
    boundary = f"----BiliLiveBoundary{uuid.uuid4().hex}"
    lines: List[bytes] = []
    for name, value in fields.items():
        lines.append(f"--{boundary}\r\n".encode("utf-8"))
        lines.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        lines.append(f"{value}\r\n".encode("utf-8"))
    lines.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(lines)
    content_type = f"multipart/form-data; boundary={boundary}"
    return body, content_type


class BiliClient:
    """Zero-dependency Bilibili Live API client."""

    def __init__(self, cookies: Optional[Dict[str, str]] = None, timeout: float = 10.0) -> None:
        self.cookies: Dict[str, str] = dict(cookies or {})
        self.timeout = timeout
        self._wbi_keys: Optional[Tuple[str, str]] = None
        self._last_send_at: float = 0.0

    @property
    def csrf(self) -> str:
        return self.cookies.get("bili_jct", "")

    def _headers(self, referer: str = "https://live.bilibili.com/", origin: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Referer": referer,
            "Accept": "application/json, text/plain, */*",
        }
        if origin:
            headers["Origin"] = origin
        cookie_str = format_cookie_header(self.cookies)
        if cookie_str:
            headers["Cookie"] = cookie_str
        return headers

    def _request_json(
        self,
        url: str,
        method: str = "GET",
        body: Optional[bytes] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        referer: str = "https://live.bilibili.com/",
        origin: Optional[str] = None,
    ) -> Dict[str, Any]:
        headers = self._headers(referer=referer, origin=origin)
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:200]
            raise BiliApiError(f"HTTP {e.code}: {detail}") from e
        except urllib.error.URLError as e:
            raise BiliApiError(f"网络错误: {e.reason}") from e
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise BiliApiError(f"响应解析失败: {raw[:120]}") from e

    def ensure_buvid(self) -> bool:
        """Fetch buvid3/buvid4 via finger/spi if missing. Returns True if cookies updated."""
        if self.cookies.get("buvid3") and self.cookies.get("buvid4"):
            return False
        data = self._request_json("https://api.bilibili.com/x/frontend/finger/spi")
        if data.get("code") == 0 and isinstance(data.get("data"), dict):
            b3 = data["data"].get("b_3")
            b4 = data["data"].get("b_4")
            updated = False
            if b3 and not self.cookies.get("buvid3"):
                self.cookies["buvid3"] = b3
                updated = True
            if b4 and not self.cookies.get("buvid4"):
                self.cookies["buvid4"] = b4
                updated = True
            return updated
        return False

    def get_nav(self) -> Dict[str, Any]:
        """Fetch /x/web-interface/nav to check login status and cache WBI keys."""
        resp = self._request_json(
            "https://api.bilibili.com/x/web-interface/nav",
            referer="https://www.bilibili.com/",
        )
        data = resp.get("data") or {}
        wbi_img = data.get("wbi_img") or {}
        img_url = wbi_img.get("img_url", "")
        sub_url = wbi_img.get("sub_url", "")
        if img_url and sub_url:
            img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
            sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
            self._wbi_keys = (img_key, sub_key)
        return {
            "is_login": bool(data.get("isLogin")),
            "uname": data.get("uname") or "",
            "mid": data.get("mid") or 0,
            "has_wbi": self._wbi_keys is not None,
        }

    def ensure_wbi_keys(self) -> Optional[Tuple[str, str]]:
        if self._wbi_keys is None:
            try:
                self.get_nav()
            except BiliApiError:
                pass
        return self._wbi_keys

    def room_init(self, short_or_room_id: int) -> Dict[str, Any]:
        url = f"https://api.live.bilibili.com/room/v1/Room/room_init?id={short_or_room_id}"
        resp = self._request_json(url)
        if resp.get("code") != 0:
            raise BiliApiError(resp.get("message") or resp.get("msg") or f"code {resp.get('code')}")
        return resp["data"]

    def get_room_info(self, room_id: int) -> Dict[str, Any]:
        url = f"https://api.live.bilibili.com/room/v1/Room/get_info?room_id={room_id}"
        resp = self._request_json(url)
        if resp.get("code") != 0:
            raise BiliApiError(resp.get("message") or resp.get("msg") or f"code {resp.get('code')}")
        return resp["data"]

    def get_anchor_name(self, uid: int) -> str:
        url = f"https://api.live.bilibili.com/live_user/v1/Master/info?uid={uid}"
        try:
            resp = self._request_json(url)
            if resp.get("code") == 0:
                return resp.get("data", {}).get("info", {}).get("uname") or ""
        except BiliApiError:
            pass
        return ""

    def get_danmaku_max_units(self, room_id: int) -> int:
        """Fetch user's max danmaku length in the given room (returns units, default 40)."""
        url = f"https://api.live.bilibili.com/xlive/web-room/v1/index/getInfoByUser?room_id={room_id}"
        try:
            resp = self._request_json(url, referer=f"https://live.bilibili.com/{room_id}")
            if resp.get("code") == 0:
                length = resp.get("data", {}).get("property", {}).get("danmu", {}).get("length")
                if isinstance(length, int) and length > 0:
                    # Bilibili reports character count (e.g. 20 / 30 / 40); 1 Chinese char = 2 units
                    return length * 2
        except BiliApiError:
            pass
        return 40

    def get_stream_info(self, room_id: int, qn: int = 10000) -> Dict[str, Any]:
        """Resolve live stream URLs via getRoomPlayInfo."""
        params = urllib.parse.urlencode({
            "room_id": room_id,
            "protocol": "0,1",
            "format": "0,1,2",
            "codec": "0,1",
            "qn": qn,
            "platform": "web",
            "ptype": 8,
            "dolby": 5,
            "panorama": 1,
        })
        url = f"https://api.live.bilibili.com/xlive/web-room/v2/index/getRoomPlayInfo?{params}"
        resp = self._request_json(url, referer=f"https://live.bilibili.com/{room_id}")
        if resp.get("code") != 0:
            raise BiliApiError(resp.get("message") or resp.get("msg") or f"code {resp.get('code')}")

        data = resp.get("data") or {}
        live_status = data.get("live_status", 0)
        if live_status != 1:
            return {
                "live_status": live_status,
                "current_qn": 0,
                "accept_qn": [],
                "urls": [],
            }

        playurl = (data.get("playurl_info") or {}).get("playurl") or {}
        streams = playurl.get("stream") or []

        # Collect candidates with preference: http_stream/flv -> http_hls/fmp4 -> http_hls/ts
        format_rank = {"flv": 0, "fmp4": 1, "ts": 2}
        codec_rank = {"avc": 0, "hevc": 1}

        candidates: List[Tuple[int, int, Dict[str, Any]]] = []
        for s in streams:
            proto = s.get("protocol_name", "")
            for fmt in s.get("format") or []:
                fmt_name = fmt.get("format_name", "")
                for codec in fmt.get("codec") or []:
                    codec_name = codec.get("codec_name", "")
                    base_url = codec.get("base_url", "")
                    url_infos = codec.get("url_info") or []
                    if not base_url or not url_infos:
                        continue
                    urls = [
                        f"{u.get('host', '')}{base_url}{u.get('extra', '')}"
                        for u in url_infos
                        if u.get("host")
                    ]
                    if not urls:
                        continue
                    candidates.append((
                        format_rank.get(fmt_name, 9),
                        codec_rank.get(codec_name, 9),
                        {
                            "protocol": proto,
                            "format": fmt_name,
                            "codec": codec_name,
                            "current_qn": codec.get("current_qn", qn),
                            "accept_qn": codec.get("accept_qn") or [],
                            "urls": urls,
                        },
                    ))

        if not candidates:
            raise BiliApiError("未获取到可用直播流地址")

        candidates.sort(key=lambda item: (item[0], item[1]))
        best = candidates[0][2]
        best["live_status"] = live_status
        return best

    def send_danmaku(self, room_id: int, message: str, min_gap: float = 1.05) -> Dict[str, Any]:
        """Send a single danmaku message to room_id via /msg/send with WBI signing."""
        if not self.csrf:
            raise BiliApiError("未配置有效 Cookie（缺少 bili_jct）")

        elapsed = time.monotonic() - self._last_send_at
        if self._last_send_at > 0 and elapsed < min_gap:
            time.sleep(min_gap - elapsed)

        wbi_keys = self.ensure_wbi_keys()
        query = encode_wbi({"web_location": "444.8"}, wbi_keys[0], wbi_keys[1]) if wbi_keys else ""
        url = f"https://api.live.bilibili.com/msg/send?{query}" if query else "https://api.live.bilibili.com/msg/send"

        fields = {
            "bubble": "2",
            "msg": message,
            "color": "16777215",
            "mode": "1",
            "room_type": "0",
            "jumpfrom": "0",
            "reply_mid": "0",
            "reply_attr": "0",
            "replay_dmid": "",
            "statistics": '{"appId":100,"platform":5}',
            "fontsize": "25",
            "rnd": str(int(time.time())),
            "roomid": str(room_id),
            "csrf": self.csrf,
            "csrf_token": self.csrf,
        }
        body, content_type = _build_multipart_form(fields)

        try:
            resp = self._request_json(
                url,
                method="POST",
                body=body,
                extra_headers={"Content-Type": content_type},
                referer=f"https://live.bilibili.com/{room_id}",
                origin="https://live.bilibili.com",
            )
        finally:
            self._last_send_at = time.monotonic()

        code = resp.get("code")
        msg = resp.get("message") or resp.get("msg") or ""
        if (code is not None and code != 0) or msg:
            return {"success": False, "error": msg or f"code {code}", "raw": resp}
        return {"success": True, "raw": resp}
