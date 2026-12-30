"""Interactive CLI and subcommands for bili-live."""

import argparse
import concurrent.futures
import readline  # noqa: F401 - enables line editing & history in input()
import sys
from typing import Any, Dict, List, Optional, Tuple

from .api import (
    LIVE_STATUS_LABELS,
    QN_LABELS,
    BiliApiError,
    BiliClient,
    extract_room_number,
    parse_cookie_string,
    split_danmaku,
)
from .browser_cookies import (
    SUPPORTED_BROWSERS,
    BrowserCookieError,
    pull_browser_cookies,
)
from .config import ConfigStore
from .player import PlayerError, launch_player


def _status_badge(status: Optional[int]) -> str:
    if status == 1:
        return "🟢 直播中"
    if status == 2:
        return "🟡 轮播中"
    if status == 0:
        return "⚫ 未开播"
    return "⚪ 未知  "


def _qn_name(qn: int) -> str:
    return QN_LABELS.get(qn, str(qn))


def _make_client(store: ConfigStore) -> BiliClient:
    client = BiliClient(store.cookies)
    if store.cookies and (not store.cookies.get("buvid3") or not store.cookies.get("buvid4")):
        try:
            if client.ensure_buvid():
                store.cookies = client.cookies
                store.save()
        except BiliApiError:
            pass
    return client


def _fetch_rooms_status(client: BiliClient, rooms: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not rooms:
        return []

    def _query(room: Dict[str, Any]) -> Dict[str, Any]:
        item = dict(room)
        try:
            info = client.get_room_info(room["room_id"])
            item["live_status"] = info.get("live_status", 0)
            item["title"] = info.get("title", "")
            item["online"] = info.get("online", 0)
        except BiliApiError as e:
            item["live_status"] = None
            item["title"] = f"[获取失败: {e}]"
            item["online"] = 0
        return item

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(rooms))) as pool:
        return list(pool.map(_query, rooms))


def _print_room_table(statuses: List[Dict[str, Any]]) -> None:
    if not statuses:
        print("暂无常看直播间。输入 a 添加，或直接输入房间号/链接观看。")
        return
    print()
    for idx, r in enumerate(statuses, start=1):
        badge = _status_badge(r.get("live_status"))
        name = r.get("name") or f"房间 {r['room_id']}"
        title = r.get("title") or ""
        short_id = r.get("short_id") or r["room_id"]
        print(f"  [{idx}] {badge}  {name} ({short_id})  {title}")
    print()


def _save_and_verify_cookies(store: ConfigStore, cookies: Dict[str, str], source: str = "") -> bool:
    missing = [k for k in ("SESSDATA", "bili_jct") if not cookies.get(k)]
    if missing:
        print(f"⚠️  Cookie 缺少必要字段: {', '.join(missing)}，未保存。")
        return False

    client = BiliClient(cookies)
    try:
        client.ensure_buvid()
    except BiliApiError:
        pass
    store.cookies = client.cookies
    store.save()

    src_note = f"（来源：{source}）" if source else ""
    try:
        nav = client.get_nav()
        if nav["is_login"]:
            print(f"✅ Cookie 已保存到 {store.path}{src_note}（已登录：{nav['uname']} / UID {nav['mid']}）")
        else:
            print(f"⚠️  Cookie 已保存到 {store.path}{src_note}，但登录状态检测为未登录，请确认浏览器已登录 B 站。")
    except BiliApiError as e:
        print(f"⚠️  Cookie 已保存{src_note}，但校验失败：{e}")
    return True


def _pull_cookie_flow(store: ConfigStore, browser: str = "auto", profile: Optional[str] = None) -> bool:
    try:
        cookies, source = pull_browser_cookies(browser=browser, profile=profile)
    except BrowserCookieError as e:
        print(f"❌ {e}")
        return False
    return _save_and_verify_cookies(store, cookies, source=source)


def _prompt_set_cookie(store: ConfigStore) -> None:
    print("选择 Cookie 获取方式：[1] 自动从浏览器拉取（默认）  [2] 手动粘贴 Cookie")
    try:
        mode = input("选择 [1/2]> ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消。")
        return

    if mode in ("", "1"):
        print(f"指定浏览器（直接回车自动检测；可选：{', '.join(SUPPORTED_BROWSERS)}）：")
        try:
            browser = input("浏览器 [auto]> ").strip() or "auto"
        except (EOFError, KeyboardInterrupt):
            print("\n已取消。")
            return
        _pull_cookie_flow(store, browser=browser)
        return

    print("请粘贴 B 站 Cookie（至少包含 SESSDATA 和 bili_jct，可直接从浏览器 DevTools 复制）：")
    try:
        raw = input("Cookie> ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消。")
        return
    if not raw:
        print("未输入内容，已取消。")
        return
    cookies = parse_cookie_string(raw)
    _save_and_verify_cookies(store, cookies)


def _add_room_flow(store: ConfigStore, client: BiliClient, raw_target: str, alias: str = "") -> Optional[Dict[str, Any]]:
    num = extract_room_number(raw_target)
    if num is None:
        print(f"❌ 无法解析房间号：{raw_target}")
        return None
    try:
        init = client.room_init(num)
        real_id = int(init["room_id"])
        short_id = int(init.get("short_id") or real_id)
        uid = int(init.get("uid") or 0)
        uname = alias.strip()
        if not uname and uid:
            uname = client.get_anchor_name(uid)
        entry = store.upsert_room(
            room_id=real_id,
            name=uname or f"房间 {real_id}",
            short_id=short_id,
            uid=uid,
            url=f"https://live.bilibili.com/{short_id}",
        )
        print(f"✅ 已添加：{entry['name']} (room_id={real_id})")
        return entry
    except BiliApiError as e:
        print(f"❌ 获取房间信息失败：{e}")
        return None


def _open_stream(
    store: ConfigStore,
    client: BiliClient,
    room_id: int,
    display_name: str,
    title: str,
    qn: int,
    line_idx: int = 0,
) -> Tuple[Optional[Dict[str, Any]], int]:
    try:
        stream = client.get_stream_info(room_id, qn=qn)
    except BiliApiError as e:
        print(f"❌ 获取直播流失败：{e}")
        return None, line_idx

    if stream.get("live_status") != 1:
        status_text = LIVE_STATUS_LABELS.get(stream.get("live_status", 0), "未开播")
        print(f"ℹ️  当前直播间状态：{status_text}（仍可在下方直接发送弹幕）")
        return stream, 0

    urls = stream.get("urls") or []
    if not urls:
        print("❌ 未获取到可用流地址")
        return stream, 0

    line_idx = line_idx % len(urls)
    stream_url = urls[line_idx]
    media_title = f"{display_name} - {title}" if title else display_name
    try:
        kind, _ = launch_player(stream_url, title=media_title, preferred=store.player)
        cur_qn = _qn_name(stream.get("current_qn", qn))
        fmt = stream.get("format", "")
        print(f"▶️  已拉起 {kind.upper()} 播放 [{cur_qn} / {fmt} / 线路 {line_idx + 1}/{len(urls)}]")
    except PlayerError as e:
        print(f"❌ {e}")
    return stream, line_idx


def _send_message_with_split(
    client: BiliClient,
    room_id: int,
    text: str,
    max_units: int,
) -> None:
    segments = split_danmaku(text, max_units=max_units)
    if not segments:
        return
    total = len(segments)
    for i, seg in enumerate(segments, start=1):
        prefix = f"[{i}/{total}] " if total > 1 else ""
        try:
            res = client.send_danmaku(room_id, seg)
        except BiliApiError as e:
            print(f"❌ {prefix}发送失败：{e}")
            return
        if res["success"]:
            print(f"✅ {prefix}已发送：{seg}")
        else:
            print(f"❌ {prefix}被拒绝：{res['error']}")
            return


def _enter_room_session(
    store: ConfigStore,
    client: BiliClient,
    room_id: int,
    display_name: str = "",
    auto_play: bool = True,
    qn: Optional[int] = None,
) -> str:
    """Enter a room: launch player and loop for danmaku input. Returns 'switch' or 'quit'."""
    target_qn = qn or store.default_qn
    title = ""
    try:
        info = client.get_room_info(room_id)
        title = info.get("title") or ""
        if not display_name:
            uid = info.get("uid") or 0
            display_name = (client.get_anchor_name(uid) if uid else "") or f"房间 {room_id}"
    except BiliApiError:
        display_name = display_name or f"房间 {room_id}"

    print(f"\n=== {display_name} ({room_id}) {title} ===")

    if not client.csrf:
        print("⚠️  当前未配置 Cookie，仅可观看（高画质和发弹幕需要先配置 Cookie）")

    # Warm up WBI keys & max danmaku length
    max_units = 40
    if client.csrf:
        client.ensure_wbi_keys()
        max_units = client.get_danmaku_max_units(room_id)

    stream_info: Optional[Dict[str, Any]] = None
    line_idx = 0
    if auto_play:
        stream_info, line_idx = _open_stream(
            store, client, room_id, display_name, title, target_qn, line_idx=0
        )

    print("直接输入内容回车发送弹幕；命令：/play 重开播放  /qn 切画质  /line 切线路  /switch 换房间  /q 退出")

    while True:
        try:
            text = input(f"[{display_name}]> ").strip()
        except EOFError:
            print()
            return "quit"
        except KeyboardInterrupt:
            print("\n返回房间列表…")
            return "switch"

        if not text:
            continue

        if text in ("/q", "/quit", "/exit"):
            return "quit"
        if text in ("/switch", "/list", "/back"):
            return "switch"
        if text in ("/help", "/h"):
            print(
                "可用命令：\n"
                "  /play, /reopen   重新拉流并打开播放器\n"
                "  /qn [数值]       查看或切换画质（如 /qn 10000 原画, /qn 400 蓝光）\n"
                "  /line            切换到下一条 CDN 线路并重开播放器\n"
                "  /status          查看房间状态与登录信息\n"
                "  /switch, /list   返回直播间列表\n"
                "  /q, /quit        退出程序"
            )
            continue
        if text in ("/play", "/reopen"):
            stream_info, line_idx = _open_stream(
                store, client, room_id, display_name, title, target_qn, line_idx=line_idx
            )
            continue
        if text == "/line":
            line_idx += 1
            stream_info, line_idx = _open_stream(
                store, client, room_id, display_name, title, target_qn, line_idx=line_idx
            )
            continue
        if text.startswith("/qn"):
            parts = text.split()
            if len(parts) == 1:
                accept = (stream_info or {}).get("accept_qn") or []
                if accept:
                    desc = ", ".join(f"{q}({_qn_name(q)})" for q in accept)
                    print(f"当前画质：{_qn_name(target_qn)} ({target_qn})；可选：{desc}")
                else:
                    print(f"当前目标画质：{_qn_name(target_qn)} ({target_qn})，用法：/qn 10000")
            elif parts[1].isdecimal():
                target_qn = int(parts[1])
                stream_info, line_idx = _open_stream(
                    store, client, room_id, display_name, title, target_qn, line_idx=0
                )
            else:
                print("用法：/qn 10000")
            continue
        if text == "/status":
            try:
                info = client.get_room_info(room_id)
                st = _status_badge(info.get("live_status"))
                print(f"房间：{display_name} ({room_id}) | {st} | {info.get('title', '')}")
            except BiliApiError as e:
                print(f"获取房间状态失败：{e}")
            if client.csrf:
                try:
                    nav = client.get_nav()
                    print(f"账号：{nav['uname'] or '未登录'} (UID {nav['mid']}) | 弹幕上限：{max_units // 2} 字")
                except BiliApiError as e:
                    print(f"获取登录态失败：{e}")
            continue

        _send_message_with_split(client, room_id, text, max_units=max_units)


def _interactive_home(store: ConfigStore, client: BiliClient) -> None:
    if not store.cookies:
        print("提示：尚未配置 B 站 Cookie，输入 c 可立即配置（用于原画流和发弹幕）。")

    while True:
        statuses = _fetch_rooms_status(client, store.rooms)
        _print_room_table(statuses)
        print("操作：输入序号进入房间 | 直接输入房间号/链接 | a 添加 | d 删除 | r 刷新 | c 配置Cookie | q 退出")
        try:
            choice = input("bili-live> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return

        if not choice:
            continue
        low = choice.lower()
        if low in ("q", "quit", "exit"):
            return
        if low in ("r", "refresh"):
            continue
        if low in ("c", "cookie"):
            _prompt_set_cookie(store)
            client = _make_client(store)
            continue
        if low in ("a", "add"):
            try:
                raw_target = input("直播间链接或房间号> ").strip()
                if not raw_target:
                    continue
                alias = input("自定义别名（直接回车自动获取主播名）> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                continue
            _add_room_flow(store, client, raw_target, alias=alias)
            continue
        if low in ("d", "del", "rm"):
            try:
                target = input("输入要删除的序号 / 房间号 / 别名> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                continue
            if not target:
                continue
            if target.isdecimal() and 1 <= int(target) <= len(store.rooms):
                removed = store.rooms.pop(int(target) - 1)
                store.save()
                print(f"🗑️  已删除：{removed['name']} ({removed['room_id']})")
            else:
                removed = store.remove_room(target)
                if removed:
                    print(f"🗑️  已删除：{removed['name']} ({removed['room_id']})")
                else:
                    print("❌ 未找到对应房间")
            continue

        # Select by index / alias / room URL
        found = store.find_room(choice)
        if found:
            action = _enter_room_session(
                store, client, int(found["room_id"]), display_name=found.get("name", "")
            )
            if action == "quit":
                return
            continue

        num = extract_room_number(choice)
        if num is not None:
            try:
                init = client.room_init(num)
                real_id = int(init["room_id"])
            except BiliApiError as e:
                print(f"❌ 房间号无效或获取失败：{e}")
                continue
            action = _enter_room_session(store, client, real_id)
            if action == "quit":
                return
            continue

        print("未识别的输入，请输入序号、房间号/链接，或操作字母。")


def _resolve_target_room(store: ConfigStore, client: BiliClient, target: str) -> Tuple[int, str]:
    found = store.find_room(target)
    if found:
        return int(found["room_id"]), str(found.get("name") or "")
    num = extract_room_number(target)
    if num is None:
        raise BiliApiError(f"无法识别房间：{target}")
    init = client.room_init(num)
    return int(init["room_id"]), ""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bili-live",
        description="B 站直播列表 + IINA 播放 + 终端发弹幕工具",
    )
    sub = parser.add_subparsers(dest="command")

    # cookie
    p_cookie = sub.add_parser("cookie", help="管理 B 站 Cookie")
    cookie_sub = p_cookie.add_subparsers(dest="cookie_cmd")
    p_cpull = cookie_sub.add_parser("pull", aliases=["browser", "sync"], help="自动从本地浏览器拉取 B 站 Cookie")
    p_cpull.add_argument(
        "browser",
        nargs="?",
        default="auto",
        help=f"浏览器名称（默认 auto；可选：{', '.join(SUPPORTED_BROWSERS)}）",
    )
    p_cpull.add_argument("--profile", default=None, help="指定浏览器 Profile 名称（如 Default / Profile 1）")
    p_cset = cookie_sub.add_parser("set", help="手动设置 Cookie")
    p_cset.add_argument("value", nargs="?", help="Cookie 字符串（省略则交互式输入）")
    cookie_sub.add_parser("status", help="检查当前登录状态")
    cookie_sub.add_parser("clear", help="清除已保存的 Cookie")

    # list
    sub.add_parser("list", help="查看常看直播间及开播状态")

    # add
    p_add = sub.add_parser("add", help="添加常看直播间")
    p_add.add_argument("target", help="直播间链接或房间号")
    p_add.add_argument("-n", "--name", default="", help="自定义别名")

    # rm
    p_rm = sub.add_parser("rm", help="删除常看直播间")
    p_rm.add_argument("target", help="房间号、别名或列表序号")

    # watch
    p_watch = sub.add_parser("watch", help="直接进入指定直播间（播放 + 发弹幕）")
    p_watch.add_argument("target", help="序号、别名、房间号或链接")
    p_watch.add_argument("--no-play", action="store_true", help="不拉起播放器，仅进入发弹幕终端")
    p_watch.add_argument("--qn", type=int, default=None, help="指定画质（默认 10000 原画）")

    # send
    p_send = sub.add_parser("send", help="单次发送一条弹幕")
    p_send.add_argument("target", help="序号、别名、房间号或链接")
    p_send.add_argument("message", nargs="+", help="弹幕内容")

    # player
    p_player = sub.add_parser("player", help="查看或设置默认播放器（auto/iina/mpv/路径）")
    p_player.add_argument("value", nargs="?", help="播放器名称或路径")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    store = ConfigStore()
    client = _make_client(store)

    if args.command is None:
        _interactive_home(store, client)
        return 0

    if args.command == "cookie":
        if args.cookie_cmd in ("pull", "browser", "sync"):
            return 0 if _pull_cookie_flow(store, browser=args.browser, profile=args.profile) else 1
        if args.cookie_cmd == "set":
            if args.value:
                cookies = parse_cookie_string(args.value)
                return 0 if _save_and_verify_cookies(store, cookies) else 1
            _prompt_set_cookie(store)
            return 0
        if args.cookie_cmd == "clear":
            store.cookies = {}
            store.save()
            print("🗑️  已清除 Cookie。")
            return 0
        # status (default)
        if not store.cookies:
            print(f"未配置 Cookie（配置文件：{store.path}）")
            return 1
        try:
            nav = client.get_nav()
            if nav["is_login"]:
                print(f"✅ 已登录：{nav['uname']} (UID {nav['mid']})")
                return 0
            print("❌ Cookie 已失效或未登录")
            return 1
        except BiliApiError as e:
            print(f"❌ 检查失败：{e}")
            return 1

    if args.command == "list":
        statuses = _fetch_rooms_status(client, store.rooms)
        _print_room_table(statuses)
        return 0

    if args.command == "add":
        return 0 if _add_room_flow(store, client, args.target, alias=args.name) else 1

    if args.command == "rm":
        removed = None
        if args.target.isdecimal() and 1 <= int(args.target) <= len(store.rooms):
            removed = store.rooms.pop(int(args.target) - 1)
            store.save()
        else:
            removed = store.remove_room(args.target)
        if removed:
            print(f"🗑️  已删除：{removed['name']} ({removed['room_id']})")
            return 0
        print("❌ 未找到对应房间")
        return 1

    if args.command == "watch":
        try:
            room_id, name = _resolve_target_room(store, client, args.target)
        except BiliApiError as e:
            print(f"❌ {e}")
            return 1
        _enter_room_session(
            store, client, room_id, display_name=name, auto_play=not args.no_play, qn=args.qn
        )
        return 0

    if args.command == "send":
        try:
            room_id, _ = _resolve_target_room(store, client, args.target)
        except BiliApiError as e:
            print(f"❌ {e}")
            return 1
        client.ensure_wbi_keys()
        max_units = client.get_danmaku_max_units(room_id)
        _send_message_with_split(client, room_id, " ".join(args.message), max_units=max_units)
        return 0

    if args.command == "player":
        if args.value:
            store.player = args.value
            store.save()
            print(f"✅ 默认播放器已设置为：{store.player}")
        else:
            print(f"当前默认播放器：{store.player}")
        return 0

    parser.print_help()
    return 0
