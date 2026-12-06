"""Tests for the radio dispatch bulletin: one question per last-boat window."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from threading import Thread

from service.application import Application
from service.domain import dispatch, workflow
from service.http_api import ApiServer
from service.errors import ServiceError
from service.scenario import load_steps, play
from tests.ferry_fixture import FerryCase, PersistedCase, sailing

REPO_ROOT = Path(__file__).resolve().parents[1]

STORY_COUNTERS = [
    {"counter": "West柜台", "origin": "West", "destination": "Reef", "waiting": [
        {"boat": "甲", "passengers": 10, "consequence": "slow_boat", "alternative": "慢船"}]},
    {"counter": "Pier柜台", "origin": "Pier", "destination": "Reef", "waiting": [
        {"boat": "乙", "passengers": 2, "consequence": "no_service"}]},
]


def load_radio_world(case):
    case.dispatch("create-schedule", {"label": "last-radio-window"})
    case.dispatch("upload-schedule", {"release": 1, "sailings": [
        {"boat": "甲", "origin": "West", "destination": "Reef",
         "departure": 505, "arrival": 560, "carrier": "Coastal"},
        {"boat": "慢船", "origin": "West", "destination": "Reef",
         "departure": 520, "arrival": 650, "carrier": "Coastal"},
        {"boat": "乙", "origin": "Pier", "destination": "Reef",
         "departure": 510, "arrival": 545, "carrier": "Harbor"},
    ]})
    case.dispatch("publish-schedule", {"release": 1})
    case.dispatch("ingest-notices", {"notices": [
        {"boat": "甲", "sequence": 1, "state": "running", "received": 400},
        {"boat": "乙", "sequence": 1, "state": "running", "received": 400},
    ]})


class StorySelectionTests(FerryCase):
    def setUp(self):
        super().setUp()
        load_radio_world(self)

    def test_yi_is_asked_first_though_jia_has_ten_times_more_people(self):
        result = dispatch.plan(self.db, {"now": 500, "notice_max_age": 90,
                                          "counters": STORY_COUNTERS})
        self.assertEqual(result["status"], "ask")
        self.assertEqual(result["ask_first"], "乙")
        self.assertEqual(result["waiting"], ["甲"])
        self.assertEqual(result["ask_queue"], ["乙", "甲"])
        self.assertEqual(result["exempt"], [])
        # The decision aliases all point at the same first call.
        for field in ("first", "selected", "primary", "first_boat"):
            self.assertEqual(result[field], "乙", field)
        self.assertEqual(result["waiting_boats"], ["甲"])

        by_boat = {entry["boat"]: entry for entry in result["candidates"]}
        self.assertEqual(by_boat["乙"]["consequence"], "no_service")
        self.assertEqual(by_boat["乙"]["severity_rank"], 0)
        self.assertEqual(by_boat["甲"]["consequence"], "slow_boat")
        self.assertEqual(by_boat["甲"]["severity_rank"], 1)

        yi_trial = by_boat["乙"]["trials"][0]
        self.assertEqual(yi_trial["engine"], "journeys")
        self.assertEqual(yi_trial["open_top"], "乙")
        self.assertIsNone(yi_trial["closed_top"])
        self.assertFalse(yi_trial["same_first_choice"])

        jia_trial = by_boat["甲"]["trials"][0]
        self.assertEqual((jia_trial["open_top"], jia_trial["closed_top"]),
                         ("甲", "慢船"))
        self.assertFalse(jia_trial["same_first_choice"])
        # The closed trial actually costs more time on the slow replacement.
        self.assertGreater(jia_trial["closed_duration"], jia_trial["open_duration"])

        note = result["duty_note"]
        self.assertIn("先问乙", note)
        self.assertIn("2 人今晚无船", note)
        self.assertIn("甲还得等", note)
        self.assertIn("10 人换坐慢船", note)
        self.assertIn("同一时段电台只能叫出一艘", note)

    def test_counter_and_batch_input_order_does_not_change_priority(self):
        # The 甲 counter is listed first and the point batch puts 甲 first too;
        # severity (stranded two vs slow reroute ten) still puts 乙 on air.
        reversed_counters = list(reversed(STORY_COUNTERS))
        result = dispatch.plan(self.db, {"now": 500, "counters": reversed_counters})
        self.assertEqual(result["ask_queue"], ["乙", "甲"])
        point = dispatch.point(self.db, {"slot": 500, "calls": [
            {"call_id": "jia", "boat": "甲", "passengers": 10,
             "consequence": "slow_boat"},
            {"call_id": "yi", "boat": "乙", "passengers": 2,
             "consequence": "no_service"},
        ]})
        self.assertEqual(point["transmitted_boat"], "乙")
        self.assertEqual(point["queued_boats"], ["甲"])

    def test_bulletin_action_exposes_the_dispatch_selection(self):
        payload = {"now": 500, "sailings": ["甲", "乙", "unknown"],
                   "counters": STORY_COUNTERS}
        result = workflow.bulletin(self.db, payload)
        self.assertEqual(result["selected_sequences"],
                         {"甲": 1, "乙": 1, "unknown": None})
        self.assertEqual(result["ask_first"], "乙")
        self.assertEqual(result["waiting"], ["甲"])
        self.assertEqual(result["dispatch"]["ask_first"], "乙")
        # The original bulletin contract is untouched without counters.
        classic = workflow.bulletin(self.db, {"now": 500, "sailings": ["甲"]})
        self.assertEqual(classic["selected_sequences"], {"甲": 1})
        self.assertNotIn("ask_first", classic)
        self.assertNotIn("dispatch", classic)

    def test_fresh_report_boat_leaves_the_stale_candidate_pool(self):
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "乙", "sequence": 2, "state": "running", "received": 495}]})
        result = dispatch.plan(self.db, {"now": 500, "counters": STORY_COUNTERS})
        boats = {entry["boat"]: entry for entry in result["candidates"]}
        self.assertNotIn("乙", boats)
        excluded = {row["boat"]: row for row in result["excluded"]}
        self.assertEqual(excluded["乙"]["reason"], "report_is_current")
        self.assertEqual(result["ask_first"], "甲")
        self.assertEqual(result["waiting"], [])

    def test_consensus_first_choice_is_exempt_from_asking(self):
        # Y is the fast top choice regardless of X; asking about X cannot
        # change the counter's first itinerary.
        self.dispatch("create-schedule", {"label": "dominant"})
        self.dispatch("upload-schedule", {"release": 2, "sailings": [
            sailing("Y", "West", "Reef", 430, 460),
            sailing("X", "West", "Reef", 480, 600),
        ]})
        self.dispatch("publish-schedule", {"release": 2, "expected_active": 1})
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "X", "sequence": 1, "state": "running", "received": 300}]})
        payload = {"now": 420, "counters": [
            {"counter": "C1", "origin": "West", "destination": "Reef", "waiting": [
                {"boat": "X", "passengers": 3, "consequence": "slow_boat"}]}]}
        result = dispatch.plan(self.db, payload)
        self.assertEqual(result["exempt"], ["X"])
        self.assertEqual(result["ask_worthy"], [])
        self.assertIsNone(result["ask_first"])
        self.assertEqual(result["status"], "no_query")
        entry = result["candidates"][0]
        self.assertTrue(entry["consensus"])
        self.assertEqual(entry["trials"][0]["open_top"], "Y")
        self.assertEqual(entry["trials"][0]["closed_top"], "Y")
        self.assertIn("免问", result["duty_note"])

    def test_request_only_payload_works_without_loaded_state(self):
        # A fresh in-memory database (no schedule, no feed) still resolves the
        # story from the counter payload's explicit impact annotations.
        fresh = sqlite3.connect(":memory:")
        fresh.row_factory = sqlite3.Row
        try:
            workflow.configure(fresh)
            result = dispatch.plan(fresh, {"now": 500, "counters": STORY_COUNTERS})
            self.assertEqual(result["ask_first"], "乙")
            self.assertEqual(result["waiting"], ["甲"])
            self.assertTrue(all(t["engine"] == "request"
                                for e in result["candidates"] for t in e["trials"]))
        finally:
            fresh.close()

    def test_chinese_state_and_consequence_vocabulary_is_accepted(self):
        result = dispatch.plan(self.db, {"now": 500, "counters": [
            {"counter": "柜台一", "waiting": [
                {"boat": "甲", "passengers": 10, "consequence": "换坐慢船",
                 "alternative": "慢船"}]},
            {"counter": "柜台二", "waiting": [
                {"boat": "乙", "passengers": 2, "consequence": "今晚无船"}]}]})
        self.assertEqual(result["ask_first"], "乙")
        reply = dispatch.record_reply(self.db, {
            "call_id": dispatch.place_call(self.db, {"slot": 501, "boat": "乙"})["call_id"],
            "state": "停航"})
        self.assertEqual(reply["answer_state"], "cancelled")
        self.assertEqual(reply["answer_label"], "停航")

    def test_dict_keyed_counters_and_journey_legs_are_accepted(self):
        # Counters supplied as a mapping id -> spec; itineraries as full
        # find-journeys style objects with legs[].sailing.
        payload = {"now": 500, "counters": {
            "West": {"origin": "West", "destination": "Reef", "journeys": [
                {"key": "甲/慢船", "legs": [{"sailing": "甲"}, {"sailing": "慢船"}],
                 "passengers": 10, "consequence": "slow_boat", "alternative": "慢船"}]},
            "Pier": {"origin": "Pier", "destination": "Reef", "waiting": [
                {"key": "乙", "legs": [{"sailing": "乙"}], "passengers": 2,
                 "consequence": "no_service"}]},
        }}
        result = dispatch.plan(self.db, payload)
        self.assertEqual(result["ask_first"], "乙")
        self.assertEqual(result["waiting"], ["甲"])
        by_boat = {e["boat"]: e for e in result["candidates"]}
        self.assertIn("甲", by_boat)
        self.assertIn("慢船", by_boat)
        # The 慢船 leg is itself a referenced boat and stale? It has no notice
        # and is aggregated, so it appears as a missing-report candidate that
        # shares the 甲 demand's trial evidence only via its own demand rows...
        # The key decision remains 乙 first.
        self.assertEqual(result["ask_queue"][0], "乙")


class CallSlotTests(FerryCase):
    def test_one_call_owns_each_slot_and_the_second_queues(self):
        first = dispatch.place_call(self.db, {"call_id": "c1", "slot": 500, "boat": "乙"})
        self.assertEqual(first["status"], "calling")
        self.assertTrue(first["transmitted"])
        self.assertEqual(first["queue_position"], 0)

        second = dispatch.place_call(self.db, {"call_id": "c2", "slot": 500, "boat": "甲"})
        self.assertEqual(second["status"], "queued")
        self.assertFalse(second["transmitted"])
        self.assertEqual(second["queue_position"], 1)
        self.assertEqual(second["occupies_slot_by"]["call_id"], "c1")

        other_slot = dispatch.place_call(self.db, {"call_id": "c3", "slot": 501, "boat": "甲"})
        self.assertEqual(other_slot["status"], "calling")

    def test_repeated_call_id_is_the_same_original_call(self):
        dispatch.place_call(self.db, {"call_id": "c1", "slot": 500, "boat": "乙"})
        again = dispatch.place_call(self.db, {"call_id": "c1", "slot": 500, "boat": "乙"})
        self.assertFalse(again["created"])
        self.assertEqual(again["status"], "calling")
        self.assertEqual(self.db.execute("SELECT count(*) FROM dispatch_call").fetchone()[0], 1)

    def test_point_batch_serializes_by_priority(self):
        result = dispatch.point(self.db, {"slot": 500, "calls": [
            {"call_id": "jia", "boat": "甲", "passengers": 10,
             "consequence": "slow_boat"},
            {"call_id": "yi", "boat": "乙", "passengers": 2,
             "consequence": "no_service"}]})
        self.assertEqual(result["slot_capacity"], 1)
        self.assertEqual(result["transmitted_call_id"], "yi")
        self.assertEqual(result["queued_call_ids"], ["jia"])

    def test_promote_moves_queued_call_to_next_free_slot(self):
        dispatch.place_call(self.db, {"call_id": "c1", "slot": 500, "boat": "乙"})
        queued = dispatch.place_call(self.db, {"call_id": "c2", "slot": 500, "boat": "甲"})
        self.assertEqual(queued["status"], "queued")
        promoted = dispatch.promote(self.db, {"call_id": "c2"})
        self.assertTrue(promoted["promoted"])
        self.assertEqual(promoted["slot"], 501)
        self.assertEqual(promoted["status"], "calling")
        board = dispatch.board(self.db)
        self.assertEqual({c["call_id"]: c["status"] for c in board["calls"]},
                         {"c1": "calling", "c2": "calling"})
        self.assertEqual(board["queue"], [])

    def test_promote_to_occupied_slot_is_rejected(self):
        dispatch.place_call(self.db, {"call_id": "c1", "slot": 500, "boat": "乙"})
        dispatch.place_call(self.db, {"call_id": "c2", "slot": 500, "boat": "甲"})
        dispatch.place_call(self.db, {"call_id": "c3", "slot": 540, "boat": "丙"})
        with self.assertRaises(ValueError):
            dispatch.promote(self.db, {"call_id": "c2", "slot": 540})

    def test_unknown_promote_is_rejected(self):
        with self.assertRaises(ValueError):
            dispatch.promote(self.db, {"call_id": "ghost"})


class ReplyCorrelationTests(FerryCase):
    def setUp(self):
        super().setUp()
        dispatch.place_call(self.db, {"call_id": "c-yi", "slot": 500, "boat": "乙"})

    def test_reply_is_correlated_with_original_call(self):
        result = dispatch.record_reply(self.db, {
            "call_id": "c-yi", "reply_id": "r1", "state": "开船", "arrived_at": 505})
        self.assertTrue(result["correlated"])
        self.assertEqual(result["answer_source"], "reply")
        self.assertEqual(result["answer_state"], "running")
        self.assertEqual(result["answer_label"], "开船")
        self.assertEqual(
            self.db.execute("SELECT status FROM dispatch_call WHERE call_id='c-yi'").fetchone()[0],
            "answered")
        rows = self.db.execute("SELECT * FROM dispatch_reply WHERE call_id='c-yi'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "running")

    def test_late_reply_record_still_belongs_to_the_original_call(self):
        result = dispatch.record_reply(self.db, {
            "call_id": "c-yi", "reply_id": "late", "state": "cancelled",
            "sequence": 1, "received": 498, "arrived_at": 520, "late": True})
        self.assertTrue(result["late"])
        self.assertEqual(result["call_id"], "c-yi")
        self.assertEqual(self.db.execute("SELECT count(*) FROM dispatch_call").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM dispatch_reply").fetchone()[0], 1)

    def test_reply_without_original_call_is_refused_not_duplicated(self):
        with self.assertRaises(ValueError):
            dispatch.record_reply(self.db, {"call_id": "ghost", "state": "running"})

    def test_reply_boat_must_match_the_called_boat(self):
        with self.assertRaises(ValueError):
            dispatch.record_reply(self.db, {"call_id": "c-yi", "boat": "甲", "state": "running"})

    def test_newer_boat_report_answers_the_counter_instead_of_late_reply(self):
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "乙", "sequence": 2, "state": "running", "received": 515}]})
        result = dispatch.record_reply(self.db, {
            "call_id": "c-yi", "reply_id": "late", "state": "cancelled",
            "sequence": 1, "received": 498, "arrived_at": 520, "late": True})
        self.assertTrue(result["superseded"])
        self.assertEqual(result["answer_source"], "latest_notice")
        self.assertEqual(result["answer_state"], "running")
        self.assertEqual(result["answer_label"], "开船")
        board = dispatch.board(self.db, {"now": 520})
        self.assertEqual(board["answers"]["乙"]["source"], "latest_notice")
        self.assertEqual(board["answers"]["乙"]["sequence"], 2)

    def test_reply_at_equal_sequence_is_the_radio_answer(self):
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "乙", "sequence": 1, "state": "running", "received": 400}]})
        result = dispatch.record_reply(self.db, {
            "call_id": "c-yi", "state": "running", "sequence": 1,
            "received": 543, "arrived_at": 545})
        self.assertEqual(result["answer_source"], "reply")
        self.assertFalse(result["superseded"])

    def test_duplicate_reply_id_is_idempotent(self):
        payload = {"call_id": "c-yi", "reply_id": "dup", "state": "running"}
        first = dispatch.record_reply(self.db, payload)
        second = dispatch.record_reply(self.db, payload)
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM dispatch_reply").fetchone()[0], 1)

    def test_unknown_state_is_rejected(self):
        with self.assertRaises(ValueError):
            dispatch.record_reply(self.db, {"call_id": "c-yi", "state": "maybe"})


class ConcurrentPointCallTests(PersistedCase):
    def test_sixteen_concurrent_counter_calls_emit_one_transmission(self):
        app = self.application()

        def place(index):
            return app.dispatch("dispatch-call", {
                "call_id": f"c{index}", "slot": 500,
                "boat": "甲" if index % 2 else "乙"})

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(place, range(16)))
        statuses = [result["status"] for result, _replayed in results]
        self.assertEqual(statuses.count("calling"), 1)
        self.assertEqual(statuses.count("queued"), 15)
        board, _ = app.dispatch("dispatch-board", {})
        self.assertEqual(sum(1 for c in board["calls"] if c["status"] == "calling"), 1)
        self.assertEqual(len(board["queue"]), 15)
        # Every call is persisted exactly once.
        self.assertEqual(len(board["calls"]), 16)


class PersistenceAndValidationTests(PersistedCase):
    def test_call_and_reply_state_survives_application_restart(self):
        app = self.application()
        app.dispatch("create-schedule", {"label": "w"})
        app.dispatch("upload-schedule", {"release": 1, "sailings": [
            sailing("乙", "Pier", "Reef", 510, 545, "Harbor")]})
        app.dispatch("publish-schedule", {"release": 1})
        app.dispatch("ingest-notices", {"notices": [
            {"boat": "乙", "sequence": 1, "state": "running", "received": 400}]})
        plan, _ = app.dispatch("dispatch-plan", {"now": 500, "counters": STORY_COUNTERS})
        self.assertEqual(plan["ask_first"], "乙")
        app.dispatch("dispatch-call", {"call_id": "c-yi", "slot": 500, "boat": "乙"})
        app.dispatch("dispatch-reply",
                     {"call_id": "c-yi", "state": "running", "received": 501})

        restored = self.application()
        board, _ = restored.dispatch("dispatch-board", {"now": 505})
        self.assertEqual(len(board["calls"]), 1)
        self.assertEqual(board["calls"][0]["status"], "answered")
        self.assertEqual(board["answers"]["乙"]["source"], "reply")

    def test_missing_counters_is_a_422_business_error(self):
        app = self.application()
        with self.assertRaises(ServiceError) as context:
            app.dispatch("dispatch-plan", {"now": 500})
        self.assertEqual(context.exception.status, 422)
        self.assertEqual(context.exception.code, "invalid_action_input")

    def test_bad_minute_is_a_422_business_error(self):
        app = self.application()
        with self.assertRaises(ServiceError):
            app.dispatch("dispatch-plan", {"now": "4:20", "counters": STORY_COUNTERS})

    def test_action_aliases_resolve_to_the_same_handler(self):
        app = self.application()
        for action in ("dispatch-bulletin", "radio-brief", "dispatch", "select-boat"):
            result, _ = app.dispatch(action, {"now": 500, "counters": STORY_COUNTERS})
            self.assertEqual(result["ask_first"], "乙", action)
        result, _ = app.dispatch("radio-reply", {
            "call_id": app.dispatch("radio-call", {"slot": 500, "boat": "乙"})[0]["call_id"],
            "state": "running"})
        self.assertEqual(result["answer_state"], "running")


class DispatchFixtureScenarioTests(unittest.TestCase):
    def test_dispatch_demo_fixture_replays_with_expectations(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "dispatch.sqlite3",
                          workflow.configure, workflow.ACTIONS)
        steps = load_steps(REPO_ROOT / "fixtures" / "dispatch-demo.json")
        result = play(app, steps)
        self.assertEqual(result["passed"], len(steps))
        self.assertTrue(all(step.action in workflow.ACTIONS for step in steps))

    def test_demo_fixture_documents_the_story_answer(self):
        payload = json.loads((REPO_ROOT / "fixtures" / "dispatch-demo.json").read_text(
            encoding="utf-8"))
        plan_step = next(step for step in payload if step["action"] == "dispatch-plan")
        self.assertEqual(plan_step["expect"]["ask_first"], "乙")
        self.assertEqual(plan_step["expect"]["waiting"], ["甲"])


class DispatchHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        app = Application(Path(cls.directory.name) / "api.sqlite3",
                            workflow.configure, workflow.ACTIONS)
        load_radio_world_app(app)
        cls.api = ApiServer(("127.0.0.1", 0), app)
        cls.addClassCleanup(cls.api.server_close)
        worker = Thread(target=cls.api.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)

    def request(self, method, path, body=None):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        self.addCleanup(conn.close)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        conn.request(method, path, data, headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_actions_discovery_lists_dispatch_actions(self):
        status, body = self.request("GET", "/v1/actions")
        self.assertEqual(status, 200)
        for name in ("dispatch-plan", "dispatch-call", "dispatch-point",
                     "dispatch-reply", "dispatch-board", "dispatch-promote"):
            self.assertIn(name, body["actions"])

    def test_post_dispatch_plan_over_http(self):
        status, body = self.request("POST", "/v1/actions/dispatch-plan",
                                   {"now": 500, "counters": STORY_COUNTERS})
        self.assertEqual(status, 200, body)
        self.assertFalse(body["replayed"])
        self.assertEqual(body["result"]["ask_first"], "乙")
        self.assertEqual(body["result"]["waiting"], ["甲"])

    def test_post_dispatch_error_returns_422(self):
        status, body = self.request("POST", "/v1/actions/dispatch-reply",
                                    {"call_id": "missing", "state": "running"})
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "invalid_action_input")


def load_radio_world_app(app):
    app.dispatch("create-schedule", {"label": "radio"})
    app.dispatch("upload-schedule", {"release": 1, "sailings": [
        {"boat": "甲", "origin": "West", "destination": "Reef",
         "departure": 505, "arrival": 560, "carrier": "Coastal"},
        {"boat": "慢船", "origin": "West", "destination": "Reef",
         "departure": 520, "arrival": 650, "carrier": "Coastal"},
        {"boat": "乙", "origin": "Pier", "destination": "Reef",
         "departure": 510, "arrival": 545, "carrier": "Harbor"},
    ]})
    app.dispatch("publish-schedule", {"release": 1})
    app.dispatch("ingest-notices", {"notices": [
        {"boat": "甲", "sequence": 1, "state": "running", "received": 400},
        {"boat": "乙", "sequence": 1, "state": "running", "received": 400},
    ]})


if __name__ == "__main__":
    unittest.main()
