"""Local configuration storage for cookies, saved rooms, and player preferences."""

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "bili-live" / "config.json"

DEFAULT_CONFIG: Dict[str, Any] = {
    "cookies": {},
    "rooms": [],
    "player": "auto",
    "default_qn": 10000,
}


class ConfigStore:
    def __init__(self, path: Optional[Path] = None) -> None:
        env_path = os.environ.get("BILI_LIVE_CONFIG")
        self.path = Path(env_path) if (path is None and env_path) else (path or DEFAULT_CONFIG_PATH)
        self.data: Dict[str, Any] = self._load()

    def _load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return json.loads(json.dumps(DEFAULT_CONFIG))
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return json.loads(json.dumps(DEFAULT_CONFIG))
        merged = json.loads(json.dumps(DEFAULT_CONFIG))
        if isinstance(loaded, dict):
            merged.update(loaded)
        return merged

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    @property
    def cookies(self) -> Dict[str, str]:
        return self.data.setdefault("cookies", {})

    @cookies.setter
    def cookies(self, value: Dict[str, str]) -> None:
        self.data["cookies"] = dict(value)

    @property
    def rooms(self) -> List[Dict[str, Any]]:
        return self.data.setdefault("rooms", [])

    @property
    def player(self) -> str:
        return str(self.data.get("player") or "auto")

    @player.setter
    def player(self, value: str) -> None:
        self.data["player"] = value

    @property
    def default_qn(self) -> int:
        return int(self.data.get("default_qn") or 10000)

    @default_qn.setter
    def default_qn(self, value: int) -> None:
        self.data["default_qn"] = int(value)

    def upsert_room(
        self,
        room_id: int,
        name: str = "",
        short_id: int = 0,
        uid: int = 0,
        url: str = "",
    ) -> Dict[str, Any]:
        for room in self.rooms:
            if room.get("room_id") == room_id:
                if name:
                    room["name"] = name
                if short_id:
                    room["short_id"] = short_id
                if uid:
                    room["uid"] = uid
                if url:
                    room["url"] = url
                self.save()
                return room
        entry = {
            "room_id": room_id,
            "short_id": short_id or room_id,
            "uid": uid,
            "name": name or f"房间 {room_id}",
            "url": url or f"https://live.bilibili.com/{short_id or room_id}",
        }
        self.rooms.append(entry)
        self.save()
        return entry

    def remove_room(self, query: str) -> Optional[Dict[str, Any]]:
        q = query.strip()
        for idx, room in enumerate(self.rooms):
            if (
                str(room.get("room_id")) == q
                or str(room.get("short_id")) == q
                or str(room.get("name", "")).lower() == q.lower()
            ):
                removed = self.rooms.pop(idx)
                self.save()
                return removed
        return None

    def find_room(self, query: str) -> Optional[Dict[str, Any]]:
        q = query.strip()
        if q.isdecimal():
            idx = int(q)
            if 1 <= idx <= len(self.rooms):
                return self.rooms[idx - 1]
        for room in self.rooms:
            if (
                str(room.get("room_id")) == q
                or str(room.get("short_id")) == q
                or str(room.get("name", "")).lower() == q.lower()
            ):
                return room
        return None
