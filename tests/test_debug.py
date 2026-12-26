import contextlib
import io
import os
import unittest
from unittest.mock import patch

import debug
import main
from fake_pmdb import FakePmdb


class ClearHistoryTests(unittest.TestCase):
    def setUp(self):
        self.pmdb = FakePmdb()
        self.pmdb.plays = [{"id": f"play_{number}", "media_type": media_type, "tmdb_id": number % 40, "watched_at": None}
                           for media_type in ("movie", "tv") for number in range(600)]
        for patcher in (patch.object(main, "session", self.pmdb), patch.object(main, "pause", self.pmdb.sleep),
                        patch.object(debug, "check_pmdb_token", return_value=True),
                        patch.dict(os.environ, {"pmdb_api_key": "test-only-pmdb-key"})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_tool(self, answer=None):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch("builtins.input", side_effect=[answer]) as self.prompt:
            return debug.clear_watch_history(), output.getvalue()

    def test_everything_is_deleted_after_confirmation(self):
        code, output = self.run_tool("DELETE")
        self.assertEqual((code, self.pmdb.plays), (0, []))
        self.assertIn("all 1200 plays of 80 movies and shows", output)
        self.assertIn("did not come from Trakt", output)
        self.assertEqual(len(self.pmdb.sent("DELETE")), 80)

    def test_any_other_answer_deletes_nothing(self):
        for answer in ("", "y", "yes", "delete", "DELETE everything"):
            with self.subTest(answer=answer):
                self.assertEqual(self.run_tool(answer), (1, unittest.mock.ANY))
                self.assertEqual(self.pmdb.sent("DELETE"), [])
        self.assertEqual(len(self.pmdb.plays), 1200)

    def test_nothing_is_asked_without_a_key_or_a_history(self):
        with patch.dict(os.environ, {"pmdb_api_key": ""}):
            self.assertEqual(self.run_tool()[0], 1)
        for answer in ({"return_value": False}, {"side_effect": debug.PmdbUnavailable("PMDB answered with status 403")}):
            with patch.object(debug, "check_pmdb_token", **answer):
                self.assertEqual(self.run_tool()[0], 1)
        self.assertEqual(self.pmdb.requests, [])
        self.pmdb.plays = []
        self.assertEqual(self.run_tool()[0], 0)
        self.prompt.assert_not_called()

    def test_remaining_plays_are_reported(self):
        self.pmdb.fault = lambda method, path, body: 500 if method == "DELETE" else None
        code, output = self.run_tool("DELETE")
        self.assertEqual(code, 1)
        self.assertIn("1200 plays could not be deleted", output)
        self.pmdb.fault = lambda method, path, body: 401 if method == "DELETE" else None
        code, output = self.run_tool("DELETE")
        self.assertEqual(code, 1)
        self.assertIn("still there", output)


if __name__ == "__main__":
    unittest.main()
