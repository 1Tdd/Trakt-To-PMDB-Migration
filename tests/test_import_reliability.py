"""Imports must neither lose nor duplicate items, whatever the connection or PMDB's limits do."""
import http.server
import queue
import random
import threading
import time
import unittest
from collections import Counter
from unittest.mock import Mock, patch

import job_control
import main
from fake_pmdb import LOST, UNANSWERED, FakePmdb, Response


def movie(tmdb_id, watched_at="2024-01-01T12:00:00.000Z"):
    return {"type": "movie", "watched_at": watched_at, "movie": {"ids": {"tmdb": tmdb_id, "trakt": tmdb_id}}}


def episode(number, show=1399, season=1, watched_at="2024-01-01T12:00:00.000Z", ids=None):
    return {"type": "episode", "watched_at": watched_at, "show": {"ids": ids or {"tmdb": show, "trakt": show}},
            "episode": {"season": season, "number": number}}


def entry(kind, tmdb_id, listed_at="2024-01-01T12:00:00.000Z"):
    return {"type": kind, "listed_at": listed_at, kind: {"ids": {"tmdb": tmdb_id}}}


def trakt_list(name, *items, privacy="private"):
    return {"name": name, "description": "", "privacy": privacy, "items": list(items)}


class ReliabilityTest(unittest.TestCase):
    def setUp(self):
        self.start(FakePmdb())

    def start(self, pmdb):
        self.pmdb = pmdb
        for patcher in (patch.object(main, "session", pmdb), patch.object(main, "pause", pmdb.sleep),
                        patch.dict("os.environ", {"domain": "https://migration.test", "log_to_console": "false"})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_stage(self, stage, *args, **datasets):
        self.context = main.build_sync_context("test-only-pmdb-key", queue.Queue(), {
            name.replace("_", "-"): rows for name, rows in datasets.items()})
        return stage(self.context, *args)

    def import_movies(self, *rows):
        return self.run_stage(main.sync_movie_watch_history, watched_history=list(rows))

    def import_lists(self, *lists):
        return self.run_stage(main.sync_lists, lists_lists=list(lists))

    def events(self, kind="log"):
        return [event for event in self.context.event_queue.queue if event["type"] == kind]

    def messages(self, level=None):
        return "\n".join(event["message"] for event in self.events() if level in (None, event["level"]))

    def fail_once(self, fault, method, path, after=0):
        """Apply one fault to the request number after+1 that matches."""
        seen = []

        def decide(verb, where, body):
            if (verb, where) == (method, path):
                seen.append(body)
                if len(seen) == after + 1:
                    return fault
        self.pmdb.fault = decide


class HistoryTests(ReliabilityTest):
    def test_one_lost_connection_does_not_end_the_stage(self):
        self.fail_once(LOST, "POST", "/watched", after=2)
        self.assertTrue(self.import_movies(*[movie(number) for number in range(1, 11)]))
        self.assertEqual([play[0] for play in self.pmdb.play_dates()], list(range(1, 11)))

    def test_unanswered_play_is_checked_before_it_is_sent_again(self):
        self.fail_once(UNANSWERED, "POST", "/watched", after=2)
        self.assertTrue(self.import_movies(*[movie(number) for number in range(1, 11)]))
        self.assertEqual(len(self.pmdb.plays), 10)
        self.assertEqual(len(self.pmdb.sent("POST", "/watched")), 10)

    def test_rate_limited_play_is_sent_again_after_the_requested_wait(self):
        self.fail_once(429, "POST", "/watched")
        self.assertTrue(self.import_movies(movie(1), movie(2)))
        self.assertEqual(len(self.pmdb.plays), 2)
        self.assertEqual(self.pmdb.waits, [7])

    def test_repeating_an_import_adds_only_what_is_missing(self):
        rows = [movie(1), movie(1, "2025-06-01T20:00:00.000Z"), movie(2)]
        self.assertTrue(self.import_movies(*rows))
        self.assertTrue(self.import_movies(*rows))
        self.assertEqual(len(self.pmdb.plays), 3)
        self.assertIn("0 added, 3 already in PMDB", self.messages())
        self.assertTrue(self.import_movies(*rows, movie(3)))
        self.assertEqual(len(self.pmdb.plays), 4)

    def test_equal_plays_in_the_export_are_all_kept(self):
        # Marking a season as watched twice gives plays with the same date.
        rows = [movie(1), movie(1), movie(2, "1970-01-01T00:00:00.000Z"), movie(2, "1970-01-01T00:00:00.000Z")]
        self.fail_once(LOST, "POST", "/watched", after=1)
        self.assertTrue(self.import_movies(*rows))
        self.assertTrue(self.import_movies(*rows))
        self.assertEqual(self.pmdb.play_dates(), [(1, None, None, "2024-01-01T12:00:00.000Z")] * 2 + [(2, None, None, "unknown")] * 2)

    def test_existing_plays_match_in_any_date_format(self):
        for stored in ("2024-01-01T12:00:00Z", "2024-01-01 12:00:00.000Z", "2024-01-01T12:00:00+00:00", "2024-01-01T13:00:00.5+01:00"):
            with self.subTest(stored=stored):
                self.pmdb.plays = [{"media_type": "movie", "tmdb_id": 1, "season": 0, "episode": 0, "watched_at": stored}]
                self.assertTrue(self.import_movies(movie(1)))
                self.assertEqual(len(self.pmdb.plays), 1)

    def test_existing_history_is_read_completely(self):
        rows = [movie(number) for number in range(1, 1202)]
        self.assertTrue(self.import_movies(*rows))
        self.pmdb.requests.clear()
        self.assertTrue(self.import_movies(*rows))
        self.assertEqual(len(self.pmdb.sent("GET", "/watched")), 3)
        self.assertEqual(self.pmdb.sent("POST"), [])

    def test_nothing_is_sent_when_existing_history_cannot_be_read(self):
        self.pmdb.fault = lambda method, path, body: 500 if method == "GET" else None
        self.assertFalse(self.import_movies(movie(1)))
        self.assertEqual(self.pmdb.sent("POST"), [])
        self.assertIn("could create duplicates", self.messages("error"))

    def test_outage_stops_the_stage_and_then_the_next_ones_at_once(self):
        self.pmdb.fault = lambda method, path, body: LOST if method == "POST" else None
        self.assertFalse(self.import_movies(*[movie(number) for number in range(1, 101)]))
        self.assertEqual(len(self.pmdb.sent("POST")), len(main.OUTAGE_DELAYS) + 1)
        self.assertEqual(self.pmdb.waits, list(main.OUTAGE_DELAYS))
        self.assertIn("PMDB stopped responding. Repeat this stage to continue", self.messages("error"))
        self.pmdb.fault = lambda method, path, body: 502
        self.context.trakt_data = {"hidden-dropped": [entry("show", 5)]}
        self.pmdb.requests.clear()
        self.assertFalse(main.sync_dropped_shows(self.context))
        self.assertEqual(len(self.pmdb.requests), 1)

    def test_server_errors_for_one_show_do_not_block_the_others(self):
        self.pmdb.fault = lambda method, path, body: 500 if method == "POST" and body["tmdb_id"] == 13 else None
        rows = [episode(number, show=13) for number in range(1, 31)] + [episode(1, show=14)]
        self.assertFalse(self.run_stage(main.sync_show_watch_history, watched_history=rows))
        self.assertEqual(self.pmdb.play_dates(), [(14, 1, 1, "2024-01-01T12:00:00.000Z")])
        self.assertIn("PMDB did not store a play of show TMDB 13 S1E30", self.messages("error"))
        self.assertIn("1 added, 0 already in PMDB, 30 not imported", self.messages("error"))

    def test_refused_play_is_named_and_not_sent_again(self):
        self.pmdb.fault = lambda method, path, body: 400 if body and body["tmdb_id"] == 2 else None
        self.assertFalse(self.import_movies(movie(1), movie(2), movie(3)))
        self.assertEqual(len(self.pmdb.sent("POST")), 3)
        self.assertIn("PMDB refused a play of movie TMDB 2 (status 400)", self.messages("error"))

    def test_rejected_key_stops_at_once(self):
        self.pmdb.fault = lambda method, path, body: 401
        self.assertFalse(self.import_movies(movie(1), movie(2)))
        self.assertEqual(len(self.pmdb.requests), 1)
        self.assertIn("no longer accepts this API key", self.messages("error"))

    def test_missing_tmdb_id_is_looked_up_once_per_title(self):
        self.pmdb.mappings["tv", 77] = 1399
        rows = [episode(number, ids={"trakt": show}) for show in (77, 78) for number in range(1, 51)]
        self.assertFalse(self.run_stage(main.sync_show_watch_history, watched_history=rows))
        self.assertEqual(len(self.pmdb.sent("GET", "/mappings/lookup")), 2)
        self.assertEqual({play["tmdb_id"] for play in self.pmdb.plays}, {1399})
        self.assertEqual(len(self.pmdb.plays), 50)
        self.assertEqual(self.messages("error").count("show Trakt 78"), 1)

    def test_answer_that_is_not_json_is_an_error_not_a_crash(self):
        self.pmdb.fault = lambda method, path, body: Response(200) if method == "POST" else None
        self.assertFalse(self.import_movies(movie(1)))


class ListTests(ReliabilityTest):
    def test_lists_beyond_the_hourly_limit_are_created_after_waiting(self):
        self.start(FakePmdb(lists_per_hour=10))
        self.assertTrue(self.import_lists(*[trakt_list(f"List {number}", entry("movie", number)) for number in range(1, 26)]))
        self.assertEqual([row["name"] for row in self.pmdb.lists], [f"List {number}" for number in range(1, 26)])
        self.assertEqual(len(self.pmdb.waits), 2)
        waiting = self.events("waiting")
        self.assertEqual([event["message"] for event in waiting],
                         ["PMDB is limiting new lists. Continuing automatically in about 60 minute(s)."] * 2)
        self.assertAlmostEqual(waiting[0]["until"], time.time() + 3600, delta=60)

    def test_repeating_an_import_reuses_and_completes_earlier_lists(self):
        full = trakt_list("Best", entry("movie", 1), entry("show", 2), entry("movie", 3))
        self.pmdb.add_list("Best", [("movie", 1)])
        self.assertTrue(self.import_lists(full))
        self.assertTrue(self.import_lists(full))
        self.assertEqual(self.pmdb.list_contents("Best"), [[("movie", 1), ("tv", 2), ("movie", 3)]])
        self.assertIn("List 'Best': 0 added, 3 already in PMDB, 0 not imported.", self.messages())

    def test_most_complete_copy_of_a_list_is_used(self):
        self.pmdb.add_list("Best", [("movie", 1)])
        self.pmdb.add_list("Best", [("movie", 1), ("movie", 2)])
        self.assertTrue(self.import_lists(trakt_list("Best", entry("movie", 1), entry("movie", 2), entry("movie", 3))))
        self.assertEqual(self.pmdb.list_contents("Best"), [[("movie", 1)], [("movie", 1), ("movie", 2), ("movie", 3)]])

    def test_unrelated_list_with_the_same_name_is_left_alone(self):
        self.pmdb.add_list("Favourites", [("movie", 900)])
        for _ in range(2):
            self.assertTrue(self.import_lists(trakt_list("Favourites", entry("movie", 1))))
            self.assertEqual(self.pmdb.list_contents("Favourites"), [[("movie", 900)], [("movie", 1)]])

    def test_two_lists_with_one_name_stay_apart_when_repeated(self):
        lists = [trakt_list("Best", entry("movie", 1), entry("movie", 2)), trakt_list("Best", entry("movie", 8), entry("movie", 9))]
        for order in (1, -1):  # PMDB may return its lists in either order.
            self.assertTrue(self.import_lists(*lists))
            self.assertEqual(sorted(self.pmdb.list_contents("Best")), [[("movie", 1), ("movie", 2)], [("movie", 8), ("movie", 9)]])
            self.pmdb.lists = self.pmdb.lists[::-1]

    def test_overlapping_lists_with_one_name_keep_their_own_items(self):
        short, long = (trakt_list("Best", *[entry("movie", number) for number in range(1, size + 1)]) for size in (2, 3))
        self.pmdb.add_list("Best", [("movie", 1), ("movie", 2)])  # An earlier import stopped after the first list.
        for longest_first in (False, True, False):  # PMDB may return its lists in any order.
            self.pmdb.lists.sort(key=lambda row: len(self.pmdb.items[row["id"]]), reverse=longest_first)
            self.assertTrue(self.import_lists(short, long, short))
            self.assertEqual(sorted(map(len, self.pmdb.list_contents("Best"))), [2, 2, 3])

    def test_list_created_without_an_answer_is_not_created_twice(self):
        for fault, expected_requests in ((UNANSWERED, 1), (LOST, 2)):
            with self.subTest(fault=fault):
                self.start(FakePmdb())
                self.fail_once(fault, "POST", "/lists")
                self.assertTrue(self.import_lists(trakt_list("Best", entry("movie", 1))))
                self.assertEqual(self.pmdb.list_contents("Best"), [[("movie", 1)]])
                self.assertEqual(len(self.pmdb.sent("POST", "/lists")), expected_requests)

    def test_new_list_is_filled_in_one_request_and_in_order(self):
        rows = [entry("movie", number, f"2024-01-01T00:{number // 60:02}:{number % 60:02}.000Z") for number in range(1, 701)]
        self.assertTrue(self.import_lists(trakt_list("Long", *reversed(rows))))
        self.assertEqual(self.pmdb.list_contents("Long"), [[("movie", number) for number in range(1, 701)]])
        self.assertEqual(len(self.pmdb.sent("PUT")), 1)
        self.assertEqual(sum(1 for method, path, _ in self.pmdb.requests if (method, path[:7]) == ("POST", "/lists/")), 200)

    def test_list_with_items_is_never_replaced(self):
        self.pmdb.add_list("Best", [("movie", 1), ("movie", 500)])
        self.assertTrue(self.import_lists(trakt_list("Best", entry("movie", 1), entry("movie", 2))))
        self.assertEqual(self.pmdb.list_contents("Best"), [[("movie", 1), ("movie", 500), ("movie", 2)]])
        self.assertEqual(self.pmdb.sent("PUT"), [])

    def test_one_refused_item_does_not_block_the_rest_of_its_list(self):
        def refuse(method, path, body):
            sent = (body or {}).get("items", [body or {}])
            return 400 if any(item.get("tmdb_id") == 2 for item in sent) else None
        self.pmdb.fault = refuse
        self.assertFalse(self.import_lists(trakt_list("Best", entry("movie", 1), entry("movie", 2), entry("movie", 3))))
        self.assertEqual(self.pmdb.list_contents("Best"), [[("movie", 1), ("movie", 3)]])
        self.assertIn("List 'Best': could not add movie TMDB 2 (status 400).", self.messages("error"))

    def test_people_and_episodes_are_skipped_without_failing(self):
        person = {"type": "person", "person": {"ids": {"trakt": 5}}}
        single = {"type": "episode", "show": {"ids": {"tmdb": 1399}}, "episode": {"season": 1, "number": 1}}
        self.assertTrue(self.import_lists(trakt_list("Mixed", entry("movie", 1), person, single), trakt_list("Actors", person)))
        self.assertEqual(self.pmdb.list_contents("Mixed"), [[("movie", 1)]])
        self.assertEqual(self.pmdb.list_contents("Actors"), [])
        self.assertIn("List 'Mixed': skipped 2 item(s) that are not whole movies or shows (person: 1, episode: 1)", self.messages("warning"))
        self.assertTrue(self.run_stage(main.sync_watchlist, lists_watchlist=[entry("show", 2), single]))
        self.assertEqual([item["tmdb_id"] for item in self.pmdb.items[self.pmdb.lists[-1]["id"]]], [2])

    def test_new_watchlist_is_private_and_existing_one_is_found_on_any_page(self):
        self.assertTrue(self.run_stage(main.sync_watchlist, lists_watchlist=[entry("movie", 1)]))
        self.assertFalse(self.pmdb.lists[0]["is_public"])
        for number in range(600):
            self.pmdb.lists.insert(0, {"id": f"other_{number}", "name": "x", "type": "custom"})
        self.assertTrue(self.run_stage(main.sync_watchlist, lists_watchlist=[entry("movie", 1), entry("movie", 2)]))
        self.assertEqual(len(self.pmdb.sent("POST", "/lists")), 1)

    def test_progress_never_moves_backwards(self):
        lists = [trakt_list(f"List {size}", *[entry("movie", number) for number in range(1, size + 1)]) for size in (3, 40, 0, 7)]
        self.pmdb.add_list("List 40", [("movie", 1)])
        self.assertTrue(self.import_lists(*lists))
        done = [(event["completed"], event["total"]) for event in self.events("item_progress")]
        self.assertEqual(done, sorted(done))
        self.assertEqual(done[-1], (50, 50))

    def test_show_dropped_before_still_counts_as_imported(self):
        self.pmdb.dropped = [7]
        self.assertTrue(self.run_stage(main.sync_dropped_shows, hidden_dropped=[entry("show", 7), entry("show", 8)]))
        self.assertEqual(self.pmdb.dropped, [7, 8])
        self.assertIn("Dropped shows: 1 added, 1 already in PMDB, 0 not imported.", self.messages("info"))

    def test_refused_dropped_show_is_counted_and_does_not_block_the_others(self):
        self.pmdb.fault = lambda method, path, body: 400 if body and body["tmdb_id"] == 7 else None
        rows = [entry("show", 7), {"type": "show", "show": {"ids": {}}}, entry("show", 8)]
        self.assertFalse(self.run_stage(main.sync_dropped_shows, hidden_dropped=rows))
        self.assertEqual(self.pmdb.dropped, [8])
        self.assertIn("Could not mark show TMDB 7 as dropped (status 400)", self.messages("error"))
        self.assertIn("Dropped shows: 1 added, 0 already in PMDB, 2 not imported.", self.messages("error"))


class WaitingTests(ReliabilityTest):
    def limited(self, headers):
        self.pmdb.fault = lambda method, path, body: Response(429, {}, headers) if len(self.pmdb.requests) == 1 else None

    def test_retry_after_accepts_seconds_dates_and_nonsense(self):
        for value, expected in (("12", 12), ("0", 1), ("Wed, 21 Oct 2015 07:28:00 GMT", 1), ("soon", 5), (None, 5), ("inf", 5)):
            with self.subTest(value=value):
                self.pmdb.waits.clear()
                self.pmdb.requests.clear()
                self.limited({"Retry-After": value} if value else {})
                self.assertTrue(self.import_movies(movie(1)))
                self.assertEqual(self.pmdb.waits, [expected])

    def test_long_wait_leaves_time_for_the_remaining_stages(self):
        for seconds_left, wait, finishes in ((7200, 3600, True), (5000, 3600, False), (60, 10, True), (float("inf"), 90000, False)):
            with self.subTest(seconds_left=seconds_left, wait=wait), patch.object(main, "seconds_left", return_value=seconds_left):
                self.pmdb.requests.clear()
                self.limited({"Retry-After": str(wait)})
                self.assertEqual(self.import_movies(movie(1)), finishes)
                self.assertEqual("lasts too long" in self.messages("error"), not finishes)

    def test_endless_rate_limit_ends_the_stage(self):
        self.pmdb.fault = lambda method, path, body: 429
        self.assertFalse(self.import_movies(movie(1)))
        self.assertEqual(len(self.pmdb.waits), main.MAX_RATE_LIMIT_WAITS)


class PauseTests(unittest.TestCase):
    def bound(self, control):
        job_control.bind(control)
        self.addCleanup(job_control.bind, None)
        self.addCleanup(job_control.shutdown_requested.clear)

    def test_cancelling_ends_a_wait(self):
        control = job_control.JobControl()
        self.bound(control)
        threading.Timer(0.05, control.cancelled.set).start()
        with self.assertRaisesRegex(job_control.MigrationStopped, "stopped by the user"):
            job_control.pause(3600)

    def test_deadline_ends_a_wait(self):
        self.bound(job_control.JobControl(max_seconds=0.05))
        with patch.object(job_control, "min", lambda *values: 0.06, create=True), self.assertRaisesRegex(job_control.MigrationStopped, "6-hour"):
            job_control.pause(3600)

    def test_server_stop_ends_long_waits_only(self):
        self.bound(job_control.JobControl())
        job_control.shutdown_requested.set()
        job_control.pause(0.01)
        with self.assertRaisesRegex(job_control.MigrationStopped, "restarting"):
            job_control.pause(3600)

    def test_only_a_long_wait_leaves_the_place_of_the_job_to_others(self):
        for seconds, leaves_place in ((3600, True), (30, False)):
            control, seen = job_control.JobControl(), []
            control.cancelled = Mock(wait=lambda _: seen.append(control.waiting), is_set=lambda: bool(seen))
            self.bound(control)
            with self.assertRaises(job_control.MigrationStopped):
                job_control.pause(seconds)
            self.assertEqual(seen, [leaves_place])
            self.assertFalse(control.waiting)


class SharedSessionTests(unittest.TestCase):
    def test_cookies_of_one_account_never_reach_another(self):
        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                received.append(self.headers.get("Cookie"))
                self.send_response(200)
                self.send_header("Set-Cookie", "sid=first-account; Path=/")
                self.send_header("Content-Length", "0")
                self.end_headers()

        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server, main.BoundedSession() as shared:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                for _ in range(2):
                    shared.get(f"http://127.0.0.1:{server.server_port}/").close()
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(received, [None, None])


class RandomFaultTests(ReliabilityTest):
    """Repeat an import under random faults until it succeeds, then compare PMDB with the export."""

    def export(self, dice):
        dates = [f"2024-01-0{day}T12:00:00.000Z" for day in range(1, 4)] + ["1970-01-01T00:00:00.000Z"]
        history = [movie(dice.randint(1, 15), dice.choice(dates)) for _ in range(40)]
        history += [episode(dice.randint(1, 9), show=dice.randint(1, 4), season=dice.randint(0, 2), watched_at=dice.choice(dates)) for _ in range(40)]
        lists = [trakt_list(dice.choice(["Same name", f"List {number}"]), *[
            entry("movie", 100 * number + item) for item in range(dice.randint(1, 12))]) for number in range(1, 15)]
        return {"watched-history": history, "lists-lists": lists, "lists-watchlist": [entry("show", number) for number in range(1, 20)]}

    def test_final_state_equals_the_export(self):
        for seed in range(40):
            with self.subTest(seed=seed):
                dice = random.Random(seed)
                self.start(FakePmdb(lists_per_hour=10))
                data = self.export(dice)
                self.pmdb.fault = lambda *request: dice.choices([None, LOST, UNANSWERED, 429, 500, 502], [70, 6, 6, 6, 6, 6])[0]
                for attempt in range(60):
                    context = main.build_sync_context("test-only-pmdb-key", queue.Queue(), data)
                    results = [stage(context) for stage in (main.sync_watchlist, main.sync_show_watch_history,
                                                            main.sync_movie_watch_history, main.sync_lists)]
                    if all(results):
                        break
                else:
                    self.fail("The import never succeeded")
                expected = Counter((row["type"], (row.get("movie") or row.get("show"))["ids"]["tmdb"],
                                    (row.get("episode") or {}).get("season"), (row.get("episode") or {}).get("number"),
                                    None if row["watched_at"].startswith("1970") else row["watched_at"]) for row in data["watched-history"])
                stored = Counter(("movie" if play["media_type"] == "movie" else "episode", play["tmdb_id"], play["season"],
                                  play["episode"], play["watched_at"]) for play in self.pmdb.plays)
                self.assertEqual(stored, expected)
                self.assertEqual(
                    sorted((row["name"], sorted(("movie", item["movie"]["ids"]["tmdb"]) for item in row["items"])) for row in data["lists-lists"]),
                    sorted((row["name"], sorted((item["media_type"], item["tmdb_id"]) for item in self.pmdb.items[row["id"]]))
                           for row in self.pmdb.lists if row["type"] == "custom"))
                self.assertEqual(sum(row["type"] == "watchlist" for row in self.pmdb.lists), 1)


if __name__ == "__main__":
    unittest.main()
