import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import queue
import re
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from unittest.mock import AsyncMock, Mock, patch

os.environ["domain"] = "https://migration.test"

from fastapi.testclient import TestClient
from fastapi import Response
import main
import webserver

KEY = "test-only-job-owner-credential"
HEADERS = {"Origin": "https://migration.test", "X-Requested-With": "TraktMigration"}
STAGE_FUNCTIONS = ("sync_watchlist", "sync_lists", "sync_show_watch_history", "sync_movie_watch_history", "sync_dropped_shows", "sync_resume_points")


class MigrationJobTests(unittest.TestCase):
    def setUp(self):
        webserver.auth_budget = webserver.RateBudget()
        webserver.running_jobs.clear()
        webserver.completed_jobs.clear()
        webserver.sessions.clear()
        webserver.shutdown_requested.clear()
        self.client = TestClient(webserver.app, base_url="https://migration.test")

    def tearDown(self):
        webserver.running_jobs.clear()
        webserver.completed_jobs.clear()
        webserver.sessions.clear()

    def login(self, key=KEY):
        with patch.object(webserver, "check_pmdb_token", return_value=True):
            response = self.client.post("/pmdb/auth", headers={**HEADERS, "Authorization": "Bearer " + key})
        self.assertEqual(response.status_code, 200)

    def run_job(self, options, overrides=None, job_id="finished-job"):
        events = queue.Queue()
        context = main.build_sync_context(KEY, events, {
            "user-profile": {"username": "fixture"}, "watched-playback": [],
            "watched-history": [], "lists-watchlist": [], "lists-lists": [], "hidden-dropped": [],
        })
        webserver.add_job(job_id, events, KEY)
        with contextlib.ExitStack() as stack:
            mocks = {}
            for name in STAGE_FUNCTIONS:
                behavior = (overrides or {}).get(name, {"return_value": True})
                mocks[name] = stack.enter_context(patch.object(webserver, name, **behavior))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            webserver.migrate_data(context, options, events, job_id)
        records = []
        while not events.empty():
            records.append(events.get_nowait())
        return records, mocks, context

    def test_false_stage_is_failed_and_other_selected_stages_continue(self):
        records, mocks, context = self.run_job(
            {"sync_watchlist_choice": True, "sync_show_resume_points_choice": True, "sync_movie_resume_points_choice": True},
            {"sync_watchlist": {"return_value": False}},
        )
        result = records[-1]
        self.assertEqual(result["type"], "complete")
        self.assertFalse(result["success"])
        self.assertEqual(result["failed_steps"], ["sync_watchlist_choice"])
        self.assertEqual([row["status"] for row in result["steps"]], ["failed", "skipped", "skipped", "skipped", "skipped", "completed", "completed"])
        self.assertEqual(mocks["sync_resume_points"].call_count, 2)
        self.assertIsNone(context.pmdb_headers)
        self.assertIsNone(context.trakt_data)
        self.assertEqual(webserver.running_jobs, [])

    def test_none_result_cannot_be_reported_as_success(self):
        records, _, _ = self.run_job({"sync_watchlist_choice": True}, {"sync_watchlist": {"return_value": None}})
        self.assertFalse(records[-1]["success"])

    def test_nonselected_stages_are_skipped_and_never_called(self):
        records, mocks, _ = self.run_job({"sync_movie_resume_points_choice": True})
        self.assertTrue(records[-1]["success"])
        for name, function in mocks.items():
            self.assertEqual(function.call_count, 1 if name == "sync_resume_points" else 0)
        self.assertEqual(records[-1]["steps"][-1]["status"], "completed")
        self.assertEqual([entry["progress"] for entry in records if entry["type"] == "progress"], [14, 29, 43, 57, 71, 86, 100])

    def test_network_timeout_is_reported_without_retry_or_secret_and_continues(self):
        records, mocks, _ = self.run_job(
            {"sync_watchlist_choice": True, "sync_lists_choice": True},
            {"sync_watchlist": {"side_effect": webserver.RequestException(KEY)}},
        )
        self.assertFalse(records[-1]["success"])
        self.assertEqual(mocks["sync_watchlist"].call_count, 1)
        self.assertEqual(mocks["sync_lists"].call_count, 1)
        self.assertNotIn(KEY, json.dumps(records))

    def test_unexpected_exception_marks_remaining_selected_stages_not_run(self):
        records, mocks, _ = self.run_job(
            {"sync_watchlist_choice": True, "sync_lists_choice": True, "sync_movie_resume_points_choice": True},
            {"sync_watchlist": {"side_effect": RuntimeError(KEY)}},
        )
        result = records[-1]
        self.assertEqual(result["type"], "critical")
        self.assertFalse(result["success"])
        self.assertEqual(result["failed_steps"], ["sync_watchlist_choice", "sync_lists_choice", "sync_movie_resume_points_choice"])
        self.assertEqual({row["option"]: row["status"] for row in result["steps"]}["sync_lists_choice"], "not-run")
        mocks["sync_lists"].assert_not_called()
        self.assertNotIn(KEY, json.dumps(result))

    def test_stage_order_matches_the_page_and_protects_dropped_shows(self):
        records, _, _ = self.run_job({"sync_watchlist_choice": True})
        order = [row["id"] for row in records[-1]["steps"]]
        script = (Path(webserver.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
        self.assertEqual(order, re.findall(r'"([^"]+)"', re.search(r"MIGRATION_STAGE_IDS = \[(.*?)\]", script)[1]))
        # Adding a show to a list un-drops it, and new lists can wait an hour for PMDB's limit.
        self.assertLess(order.index("lists"), order.index("dropped-shows"))
        self.assertLess(order.index("movie-history"), order.index("lists"))

    def test_fast_job_completed_before_events_connect_can_be_read_repeatedly(self):
        records, _, _ = self.run_job({"sync_show_resume_points_choice": True})
        self.login()
        for _ in range(2):
            response = self.client.get("/migrate/finished-job/events")
            self.assertEqual(response.status_code, 200)
            self.assertIn('"success": true', response.text)
            self.assertEqual(response.text.count('"type": "complete"'), 1)
            self.assertIn("show-resume", response.text)
            self.assertNotIn(KEY, response.text)
        self.assertEqual(webserver.completed_jobs["finished-job"]["terminal_event"], records[-1])

    def test_final_summary_counts_the_items_of_each_stage(self):
        def import_lists(context):
            first = main.report_totals(context, "First list", 2, 1, 0)
            return main.report_totals(context, "Second list", 1, 0, 1) and first

        options = {"sync_watchlist_choice": True, "sync_lists_choice": True, "sync_dropped_shows_choice": True}
        records, _, _ = self.run_job(options, {
            "sync_lists": {"side_effect": import_lists},
            "sync_dropped_shows": {"side_effect": lambda context: main.report_totals(context, "Dropped shows", 2, 3, 0)},
        })
        self.assertEqual({row["id"]: row["totals"] for row in records[-1]["steps"] if "totals" in row},
                         {"lists": {"added": 3, "present": 1, "failed": 1}, "dropped-shows": {"added": 2, "present": 3, "failed": 0}})
        self.login()
        self.assertIn('"totals": {"added": 2, "present": 3, "failed": 0}', self.client.get("/migrate/finished-job/events").text)

    def test_completed_result_is_owned_and_retains_no_plaintext_credentials(self):
        self.run_job({"sync_watchlist_choice": True})
        self.assertNotIn(KEY, json.dumps(webserver.completed_jobs))
        self.assertNotIn("pmdb_api_key", webserver.completed_jobs["finished-job"])
        self.login("test-only-another-account-credential")
        self.assertEqual(self.client.get("/migrate/finished-job/events").status_code, 403)

    def test_completed_result_expires_and_cache_is_bounded(self):
        with patch.object(webserver.time, "monotonic", return_value=1000):
            for number in range(webserver.MAX_COMPLETED_JOBS + 1):
                job_id = f"bounded-{number}"
                webserver.add_job(job_id, queue.Queue(), KEY)
                webserver.finish_job(job_id, {"type": "complete", "success": True})
        self.assertEqual(len(webserver.completed_jobs), webserver.MAX_COMPLETED_JOBS)
        self.assertNotIn("bounded-0", webserver.completed_jobs)
        with patch.object(webserver.time, "monotonic", return_value=1000 + webserver.COMPLETED_JOB_TTL):
            self.assertIsNone(webserver.get_completed_job("bounded-1"))
        self.assertEqual(len(webserver.completed_jobs), 0)

    def test_page_can_ask_why_it_cannot_follow_a_job(self):
        webserver.add_job("known-job", webserver.create_event_queue(), KEY)
        self.addCleanup(webserver.sessions.clear)

        def ask(job_id, key=None):
            client = TestClient(webserver.app, base_url="https://migration.test")
            if key:
                client.cookies.set(webserver.session_cookie_name, webserver.sessions.create(key))
            response = client.get(f"/migrate/{job_id}")
            return response.status_code, response.json().get("running")

        self.assertEqual(ask("lost-job"), (404, None))  # After a restart nobody has a session.
        self.assertEqual(ask("lost-job", KEY), (404, None))
        self.assertEqual(ask("known-job"), (401, None))
        self.assertEqual(ask("known-job", "test-only-other-key"), (403, None))
        self.assertEqual(ask("known-job", KEY), (200, True))
        webserver.finish_job("known-job", {"type": "complete", "success": True})
        self.assertEqual(ask("known-job", KEY), (200, False))

    def test_progress_counts_never_push_messages_out_of_the_history(self):
        events = webserver.create_event_queue()
        webserver.enqueue_event(events, {"type": "log", "message": "early error"})
        for step in range(1, 8):
            for count in range(1000):
                webserver.enqueue_event(events, {"type": "item_progress", "step": step, "completed": count})
            webserver.enqueue_event(events, {"type": "progress", "step": step})
        replayed = events.read_after(0)
        self.assertEqual(replayed[0][1]["message"], "early error")
        self.assertEqual([event["completed"] for _, event in replayed if event["type"] == "item_progress"], [999] * 7)
        # A page that stayed connected still receives the newest count.
        cursor = replayed[-1][0]
        webserver.enqueue_event(events, {"type": "item_progress", "completed": 1})
        webserver.enqueue_event(events, {"type": "item_progress", "completed": 2})
        self.assertEqual([event["completed"] for _, event in events.read_after(cursor)], [2])

    def test_two_streams_receive_same_events_without_consuming_each_other(self):
        events = webserver.create_event_queue()
        webserver.add_job("broadcast", events, KEY)
        for event in ({"type": "progress", "step": 1}, {"type": "complete", "success": True}):
            events.put_nowait(event)

        async def collect():
            async def read():
                request = Mock(headers={}, cookies={webserver.session_cookie_name: webserver.sessions.create(KEY)})
                request.is_disconnected = AsyncMock(return_value=False)
                stream = webserver.stream_sync_job("broadcast", KEY, request)
                return [chunk async for chunk in stream.body_iterator]
            return await asyncio.gather(read(), read())

        first, second = asyncio.run(collect())
        self.assertEqual(first, second)
        self.assertEqual(len(first), 2)
        self.assertIn("id: 1", first[0])
        self.assertIn('"type": "complete"', first[-1])

    def test_reconnect_resumes_after_last_event_id(self):
        events = webserver.create_event_queue()
        webserver.add_job("reconnect", events, KEY)
        events.put_nowait({"type": "progress"})
        events.put_nowait({"type": "complete"})

        async def read():
            request = Mock(headers={"last-event-id": "1"}, cookies={webserver.session_cookie_name: webserver.sessions.create(KEY)})
            request.is_disconnected = AsyncMock(return_value=False)
            stream = webserver.stream_sync_job("reconnect", KEY, request)
            return [chunk async for chunk in stream.body_iterator]

        chunks = asyncio.run(read())
        self.assertEqual(len(chunks), 1)
        self.assertIn("id: 2", chunks[0])

    def test_slow_clients_retain_recent_events_with_bounded_memory(self):
        events = webserver.create_event_queue()
        for index in range(600):
            events.put_nowait({"type": "progress", "step": index})
        self.assertEqual(events.qsize(), 500)
        history = events.read_after(0)
        self.assertEqual(len(history), 500)
        self.assertEqual(history[0][1]["step"], 100)
        self.assertEqual(history[-1][1]["step"], 599)
        webserver.enqueue_event(events, {"type": "complete"})
        self.assertEqual(events.read_after(600)[0][1]["type"], "complete")

    def test_logout_revokes_an_already_open_stream(self):
        events = webserver.create_event_queue()
        webserver.add_job("revoked", events, KEY)
        events.put_nowait({"type": "progress"})
        events.put_nowait({"type": "complete"})
        token = webserver.sessions.create(KEY)

        async def read():
            request = Mock(headers={}, cookies={webserver.session_cookie_name: token})
            request.is_disconnected = AsyncMock(return_value=False)
            stream = webserver.stream_sync_job("revoked", KEY, request).body_iterator
            first = await anext(stream)
            webserver.sessions.revoke(token)
            rest = [chunk async for chunk in stream]
            return first, rest

        first, rest = asyncio.run(read())
        self.assertIn('"type": "progress"', first)
        self.assertEqual(len(rest), 1)
        self.assertIn("session_expired", rest[0])
        self.assertIsNotNone(webserver.get_running_job("revoked"))

    def test_global_job_capacity_blocks_new_workers(self):
        for number in range(webserver.MAX_ACTIVE_JOBS):
            webserver.add_job(str(number), queue.Queue(), "other-key-" + str(number))
        self.login()
        with patch.object(webserver, "create_sync_job") as create:
            result = self.client.post("/migrate", headers=HEADERS,
                json={"trakt_data": {"user-profile": {"username": "fixture"}}})
        self.assertEqual(result.status_code, 503)
        create.assert_not_called()

    def test_jobs_waiting_for_pmdb_leave_room_for_others(self):
        def start_with_waiting_jobs(count):
            webserver.running_jobs.clear()
            for number in range(count):
                webserver.add_job(str(number), queue.Queue(), "other-key-" + str(number))
                webserver.get_running_job(str(number))["control"].waiting = True
            with patch.object(webserver, "create_sync_job", return_value=("new", queue.Queue(), Mock())):
                return self.client.post("/migrate", headers=HEADERS, json={"trakt_data": {}}).status_code
        self.login()
        self.assertEqual(start_with_waiting_jobs(webserver.MAX_ACTIVE_JOBS), 200)
        self.assertEqual(start_with_waiting_jobs(webserver.MAX_JOBS), 503)

    def test_concurrent_requests_for_one_owner_start_only_one_job(self):
        entered_startup = threading.Event()
        release_startup = threading.Event()
        second_requested = threading.Event()
        original_context = main.build_sync_context
        options = webserver.sync_options(trakt_data={"user-profile": {"username": "fixture"}})

        def delayed_context(*args):
            entered_startup.set()
            if not release_startup.wait(5):
                raise AssertionError("Test did not release migration startup")
            return original_context(*args)

        def submit(response, is_second=False):
            if is_second:
                second_requested.set()
            return webserver.request_data_migration(options, response, None)

        first_response, second_response = Response(), Response()
        worker = Mock()
        # No worker or API operation is started: keep the registered fixture job active.
        with patch.object(webserver, "session_key", return_value=KEY), \
                patch.object(webserver, "build_sync_context", side_effect=delayed_context) as build, \
                patch.object(webserver, "create_sync_job", side_effect=lambda ctx, choices, events: ("concurrent-fixture", events, worker)):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(submit, first_response)
                self.assertTrue(entered_startup.wait(5))
                second = executor.submit(submit, second_response, True)
                try:
                    self.assertTrue(second_requested.wait(5))
                    with self.assertRaises(FutureTimeout):
                        second.result(timeout=0.05)
                finally:
                    release_startup.set()
                first_result, second_result = first.result(timeout=5), second.result(timeout=5)

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 409)
        self.assertEqual(first_result["job_id"], second_result["job_id"])
        self.assertEqual(len(webserver.running_jobs), 1)
        build.assert_called_once()
        worker.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
