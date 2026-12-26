import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import main
import requests
import user
from fake_pmdb import FakePmdb
from trakt_export import ExportError, read_export

KEY = "test-only-pmdb-key"
STAGES = ("sync_watchlist", "sync_lists", "sync_show_watch_history", "sync_movie_watch_history", "sync_dropped_shows", "sync_resume_points")


def rows(kind, count, first=1, **fields):
    return [{"type": kind, **fields, kind: {"title": f"{kind} {number}", "ids": {"trakt": number, "tmdb": number}}}
            for number in range(first, first + count)]


class CliTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "my export.zip"
        self.output = io.StringIO()
        self.enter(contextlib.redirect_stdout(self.output))
        # The domain comes from .env.example and must not silence the command line.
        self.enter(patch.dict(os.environ, {"pmdb_api_key": KEY, "domain": "http://127.0.0.1:8000", "log_to_console": "false"}))
        self.token_check = self.enter(patch.object(user, "check_pmdb_token", return_value=True))

    def enter(self, manager):
        value = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return value

    def write_zip(self, files):
        with zipfile.ZipFile(self.path, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content if isinstance(content, (str, bytes)) else json.dumps(content))
        return str(self.path)

    def run_cli(self, *answers, arguments=None):
        with patch("builtins.input", side_effect=answers) as self.prompts:
            return user.run_cli([str(self.path)] if arguments is None else arguments)


class ExportReaderTests(CliTestCase):
    def test_folders_and_split_datasets_are_merged_like_on_the_website(self):
        data = read_export(self.write_zip({
            "trakt-user/user-profile.json": {"username": "someone"},
            "trakt-user/watched/watched-history-1.json": rows("movie", 2),
            "trakt-user\\watched\\watched-history-2.JSON": rows("movie", 1, first=3),
            "trakt-user/watched-history-notes.txt": "not a dataset",
            "trakt-user/watched-shows.json": [{"ignored": True}],
            "trakt-user/lists-lists.json": [{"name": "A", "ids": {"trakt": 12}}, {"name": "B", "ids": {"trakt": 123}}, {"name": "C", "ids": {"trakt": 9}}],
            "trakt-user/lists-list-12-1.json": rows("movie", 1),
            "trakt-user/lists-list-12_2.json": rows("movie", 1, first=2),
            "trakt-user/lists-list-123.json": [],
        }))
        self.assertEqual([row["movie"]["ids"]["tmdb"] for row in data["watched-history"]], [1, 2, 3])
        self.assertEqual(data["user-profile"]["username"], "someone")
        self.assertNotIn("watched-shows", data)
        self.assertEqual([len(trakt_list["items"]) if "items" in trakt_list else None for trakt_list in data["lists-lists"]], [2, 0, None])

    def test_unusable_files_are_explained(self):
        cases = {
            "supported Trakt datasets": {"user-profile.json": {"username": "someone"}},
            "watched-history.json is not valid JSON": {"watched-history.json": "{oops"},
            "watched-history.json does not have the expected format": {"watched-history.json": {"not": "a list"}},
        }
        for message, files in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(ExportError, message):
                read_export(self.write_zip(files))
        self.path.write_bytes(b"not a zip")
        with self.assertRaisesRegex(ExportError, "could not be opened as a ZIP"):
            read_export(str(self.path))
        with self.assertRaisesRegex(ExportError, "does not exist"):
            read_export(str(self.path) + ".missing")


class CliTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.stages = {name: self.enter(patch.object(user, name, return_value=True)) for name in STAGES}
        self.write_zip({"user-profile.json": {"username": "someone"}, "lists-watchlist.json": rows("movie", 1),
                        "watched-history.json": [], "lists-lists.json": [], "watched-playback.json": []})

    def called(self):
        return {name for name, stage in self.stages.items() if stage.called}

    def test_everything_is_imported_from_the_export(self):
        self.assertEqual(self.run_cli("y"), 0)
        self.assertEqual(self.called(), set(STAGES) - {"sync_dropped_shows"})
        context = self.stages["sync_watchlist"].call_args.args[0]
        self.assertEqual(context.pmdb_headers, {"Authorization": "Bearer " + KEY})
        self.assertEqual(len(context.trakt_data["lists-watchlist"]), 1)
        self.assertEqual([call.args for call in self.stages["sync_resume_points"].call_args_list], [(context, "episodes"), (context, "movies")])

    def test_only_datasets_in_the_export_are_offered(self):
        self.write_zip({"hidden-dropped.json": rows("show", 1), "lists-lists.json": []})
        self.assertEqual(self.run_cli("yes"), 0)
        self.assertEqual(self.called(), {"sync_dropped_shows", "sync_lists"})
        self.assertIn("Import everything (lists, dropped shows)?", self.prompts.call_args.args[0])
        self.assertIn("Not in this export: watchlist, show watch history, movie watch history, show resume points, movie resume points.",
                      self.output.getvalue())

    def test_only_selected_stages_run(self):
        self.assertEqual(self.run_cli("n", "n", "n", "Y ", "n", "n", "n"), 0)
        self.assertEqual(self.called(), {"sync_movie_watch_history"})
        self.assertEqual(self.run_cli("n", *["n"] * 6), 0)
        self.assertIn("Nothing selected.", self.output.getvalue())

    def test_path_can_be_typed_with_quotes(self):
        self.assertEqual(self.run_cli(f' "{self.path}" ', "y", arguments=[]), 0)
        self.stages["sync_watchlist"].assert_called_once()

    def test_nothing_starts_without_key_export_or_accepted_key(self):
        with patch.dict(os.environ, {"pmdb_api_key": " "}):
            self.assertEqual(self.run_cli(), 1)
        self.assertEqual(self.run_cli(arguments=["missing.zip"]), 1)
        self.token_check.assert_not_called()
        self.token_check.return_value = False
        self.assertEqual(self.run_cli(), 1)
        self.token_check.side_effect = user.PmdbUnavailable("PMDB answered with status 403")
        self.assertEqual(self.run_cli(), 1)
        self.assertIn("status 403", self.output.getvalue())
        self.assertEqual(self.called(), set())

    def test_failed_stage_is_named_and_the_others_still_run(self):
        self.stages["sync_watchlist"].return_value = False
        self.assertEqual(self.run_cli("y"), 1)
        self.stages["sync_lists"].assert_called_once()
        self.assertIn("Not fully imported: watchlist.", self.output.getvalue())

    def test_unexpected_errors_do_not_reveal_details(self):
        self.stages["sync_watchlist"].side_effect = requests.Timeout(KEY)
        self.assertEqual(self.run_cli("y"), 1)
        self.assertNotIn(KEY, self.output.getvalue())
        self.assertIn("Migration failed (Timeout)", self.output.getvalue())

    def test_names_the_console_cannot_show_do_not_stop_an_import(self):
        # Output redirected to a file on Windows, for example, cannot hold every character.
        code = "import main; main.log('List \\u65e5\\u672c: 1 added.'); print('still running')"
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30, cwd=Path(main.__file__).parent,
                                env={**os.environ, "log_to_console": "true", "PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"})
        self.assertEqual((result.returncode, result.stdout.splitlines()), (0, ["SYSTEM: [INFO] List ??: 1 added.", "still running"]), result.stderr)

    def test_interrupting_explains_how_to_continue(self):
        self.stages["sync_lists"].side_effect = KeyboardInterrupt
        self.assertEqual(self.run_cli("y"), 1)
        self.assertIn("Run the same command again to continue", self.output.getvalue())


class CliImportTests(CliTestCase):
    """Run the real stages against the fake PMDB."""

    def setUp(self):
        super().setUp()
        self.pmdb = FakePmdb()
        self.enter(patch.object(main, "session", self.pmdb))
        self.enter(patch.object(main, "pause", self.pmdb.sleep))

    def test_large_export_arrives_completely_and_only_once(self):
        watched_at = "2024-01-01T12:00:00.000Z"
        episodes = [{**row, "type": "episode", "episode": {"season": 1, "number": number}} for number in (1, 2)
                    for row in rows("show", 125, watched_at=watched_at)]
        self.write_zip({
            "watched-history-1.json": rows("movie", 250, watched_at=watched_at),
            "watched-history-2.json": rows("movie", 250, watched_at="2025-01-01T12:00:00.000Z") + episodes,
            "lists-watchlist.json": rows("movie", 250),
            "lists-lists.json": [{"name": "Long", "privacy": "public", "ids": {"trakt": 5}}],
            "lists-list-5.json": rows("show", 250),
            "watched-playback.json": rows("movie", 60, progress=40),
        })
        for _ in range(2):
            self.assertEqual(self.run_cli("y"), 0, self.output.getvalue())
            self.assertEqual(len(self.pmdb.plays), 750)
            self.assertEqual(sorted((row["name"], row["is_public"], len(self.pmdb.items[row["id"]])) for row in self.pmdb.lists),
                             [("Long", True, 250), ("Watchlist", False, 250)])
            self.assertEqual(len(self.pmdb.resume), 60)

    def test_problems_are_printed_even_with_the_example_configuration(self):
        self.write_zip({"lists-watchlist.json": rows("movie", 2)})
        self.pmdb.fault = lambda method, path, body: 400 if (body or {}).get("tmdb_id") == 2 else None
        self.assertEqual(self.run_cli("y"), 1)
        self.assertIn("Watchlist: could not add movie TMDB 2 (status 400).", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
