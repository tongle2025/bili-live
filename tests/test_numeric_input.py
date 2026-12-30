import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from bili_live.cli import main
from bili_live.config import ConfigStore


class TestNumericInput(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "config.json"
        self.store = ConfigStore(self.path)
        self.store.upsert_room(42, name="主播")

    def run_cli(self, args, *inputs):
        output = io.StringIO()
        with patch.dict(os.environ, BILI_LIVE_CONFIG=str(self.path)), \
                patch("bili_live.cli._make_client") as make_client, \
                patch("builtins.input", side_effect=inputs), redirect_stdout(output):
            make_client.return_value.csrf = ""
            make_client.return_value.get_room_info.return_value = {}
            make_client.return_value.get_stream_info.return_value = {}
            code = main(args)
        return code, output.getvalue()

    def test_lookup(self):
        self.assertIsNone(self.store.find_room("²"))
        self.assertEqual(self.store.find_room("１")["room_id"], 42)
        self.store.upsert_room(43, name="²")
        self.assertEqual(self.store.find_room("²")["room_id"], 43)

    def test_rm(self):
        self.assertEqual(self.run_cli(["rm", "²"])[0], 1)
        self.assertEqual(ConfigStore(self.path).rooms, self.store.rooms)
        self.assertEqual(self.run_cli(["rm", "1"])[0], 0)
        self.assertEqual(ConfigStore(self.path).rooms, [])

    def test_interactive_delete(self):
        code, output = self.run_cli([], "d", "²", "q")
        self.assertEqual(code, 0)
        self.assertIn("未找到对应房间", output)
        self.assertEqual(ConfigStore(self.path).rooms, self.store.rooms)

    def test_quality(self):
        code, output = self.run_cli(["watch", "1", "--no-play"], "/qn ²", "/qn 400", "/qn", "/q")
        self.assertEqual(code, 0)
        self.assertIn("用法：/qn 10000", output.splitlines())
        self.assertIn("(400)", output)
