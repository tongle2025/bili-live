"""Player launcher for IINA (macOS) and mpv."""

import os
import shutil
import subprocess
from typing import List, Optional, Tuple

from .api import USER_AGENT

IINA_CLI_DEFAULT = "/Applications/IINA.app/Contents/MacOS/iina-cli"


class PlayerError(Exception):
    """Raised when no supported player is found or launching fails."""


def resolve_player(preferred: str = "auto") -> Tuple[str, str]:
    """Return (kind, executable_path) where kind is 'iina' or 'mpv'."""
    pref = (preferred or "auto").strip()

    if pref not in ("auto", "iina", "mpv"):
        if os.path.isfile(pref) and os.access(pref, os.X_OK):
            kind = "iina" if "iina" in os.path.basename(pref).lower() else "mpv"
            return kind, pref
        found = shutil.which(pref)
        if found:
            kind = "iina" if "iina" in os.path.basename(found).lower() else "mpv"
            return kind, found
        raise PlayerError(f"找不到指定的播放器: {pref}")

    if pref in ("auto", "iina"):
        if os.path.isfile(IINA_CLI_DEFAULT) and os.access(IINA_CLI_DEFAULT, os.X_OK):
            return "iina", IINA_CLI_DEFAULT
        found_iina = shutil.which("iina-cli") or shutil.which("iina")
        if found_iina:
            return "iina", found_iina
        if pref == "iina":
            raise PlayerError(
                f"未找到 IINA CLI（已检查 {IINA_CLI_DEFAULT} 和 PATH）"
            )

    if pref in ("auto", "mpv"):
        found_mpv = shutil.which("mpv")
        if found_mpv:
            return "mpv", found_mpv
        if pref == "mpv":
            raise PlayerError("未找到 mpv，请先安装或切换播放器")

    raise PlayerError("未找到可用的播放器（支持 IINA 或 mpv）")


def build_player_command(
    stream_url: str,
    title: str = "",
    preferred: str = "auto",
) -> Tuple[str, List[str]]:
    kind, exe = resolve_player(preferred)
    referer = "https://live.bilibili.com/"

    if kind == "iina":
        cmd = [
            exe,
            "--no-stdin",
            f"--mpv-referrer={referer}",
            f"--mpv-user-agent={USER_AGENT}",
        ]
        if title:
            cmd.append(f"--mpv-force-media-title={title}")
        cmd.append(stream_url)
        return kind, cmd

    cmd = [
        exe,
        f"--referrer={referer}",
        f"--user-agent={USER_AGENT}",
    ]
    if title:
        cmd.append(f"--force-media-title={title}")
    cmd.append(stream_url)
    return kind, cmd


def launch_player(
    stream_url: str,
    title: str = "",
    preferred: str = "auto",
) -> Tuple[str, subprocess.Popen]:
    """Launch player in the background without capturing terminal I/O."""
    kind, cmd = build_player_command(stream_url, title=title, preferred=preferred)
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as e:
        raise PlayerError(f"启动播放器失败: {e}") from e
    return kind, proc
