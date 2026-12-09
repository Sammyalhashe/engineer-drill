import base64
import concurrent.futures
import http.client
import io
import json
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from engineer_drill.client import APIClient, APIError
from engineer_drill.config import Config, DrillError, Project
from engineer_drill.deck import seed_cards
from engineer_drill.http_api import MAX_BODY, RunningServer, make_server
from engineer_drill.service import StudyService
from engineer_drill.study import Study
from engineer_drill.transcribe import PNG_MAGIC


class APITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Config(data_dir=Path(self.temp.name))
        self.study = Study(self.config)
        self.addCleanup(self.study.store.close)
        self.card = self.study.store.add(seed_cards()[0])
        self.service = StudyService(self.study)
        self.server = RunningServer(self.service)
        self.addCleanup(self.server.close)
        self.client = APIClient(self.server.url)
        self.addCleanup(self.client.close)

    def raw(self, method, path, body=None, headers=None, server=None):
        host, port = (server or self.server).server.server_address[:2]
        connection = http.client.HTTPConnection(host, port, timeout=10)
        try:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def wait_for_log(self, capture, marker):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if any(marker in record.getMessage() for record in capture.records):
                return
            time.sleep(0.01)
        self.fail(f"Missing log event: {marker}")

    def test_request_arrival_is_logged_before_a_slow_agent_finishes(self):
        question = self.client.next_question()
        entered, release = threading.Event(), threading.Event()

        def slow(*_args):
            entered.set()
            self.assertTrue(release.wait(10))
            return {
                "verdict": "correct",
                "feedback": "Reasoning checked.",
                "suggested_rating": "good",
                "follow_up": "Why?",
            }

        with concurrent.futures.ThreadPoolExecutor() as pool:
            with self.assertLogs("engineer_drill.http_api", level="INFO") as capture:
                with patch.object(self.study.agent, "assess", side_effect=slow):
                    future = pool.submit(self.client.assess, question["id"], "My explanation.")
                    try:
                        self.assertTrue(entered.wait(10))
                        start = next(
                            r.getMessage()
                            for r in capture.records
                            if "request_started" in r.getMessage()
                        )
                        self.assertIn("method=POST path=/v1/questions/{id}/answers", start)
                        request_id = re.search(r"request_id=([a-f0-9]+)", start).group(1)
                        completion = "request_completed request_id=" + request_id
                        self.assertFalse(any(completion in r.getMessage() for r in capture.records))
                    finally:
                        release.set()
                    future.result(10)
                    self.wait_for_log(capture, completion)
                end = next(r.getMessage() for r in capture.records if completion in r.getMessage())
                self.assertIn("status=200", end)
                self.assertRegex(end, r"duration_ms=\d+\.\d+")

    def test_access_logs_redact_headers_queries_bodies_and_exception_messages(self):
        question = self.client.next_question()
        with self.assertLogs("engineer_drill.http_api", level="INFO") as capture:
            status, _ = self.raw(
                "POST",
                "/v1/questions?token=private-query-token",
                json.dumps({"answer": "private-body"}),
                {
                    "Authorization": "Bearer private-header-token",
                    "Content-Type": "application/json",
                },
            )
            self.assertEqual(status, 400)
            self.wait_for_log(capture, "status=400")
            self.assertEqual(self.raw("GET", "/private-path-token")[0], 404)
            self.wait_for_log(capture, "status=404")
            with patch.object(
                self.study.agent, "assess", side_effect=RuntimeError("private-source")
            ):
                with self.assertRaises(APIError) as error:
                    self.client.assess(question["id"], "private-answer")
            self.assertEqual(error.exception.status, 500)
            self.wait_for_log(capture, "status=500")
        logs = "\n".join(capture.output)
        for secret in (
            "private-query-token",
            "private-header-token",
            "private-body",
            "private-path-token",
            "private-source",
            "private-answer",
            question["id"],
        ):
            self.assertNotIn(secret, logs)
        self.assertIn("path=<unknown>", logs)
        self.assertIn("error=invalid_request", logs)
        self.assertIn("error=internal_error error_type=RuntimeError", logs)

    def test_question_hides_answers_and_exposes_metadata(self):
        metadata = self.client.metadata()
        self.assertFalse(metadata["demo"])
        self.assertNotIn("command", metadata)
        question = self.client.next_question()
        self.assertEqual(question["card_id"], self.card["id"])
        self.assertEqual(question["question"], self.card["question"])
        self.assertNotIn("answer", question)
        self.assertNotIn("model_answer", question)
        self.assertNotIn("feedback", question)
        self.assertNotEqual(question["id"], self.card["id"])
        self.assertEqual(self.client.request("GET", "/v1/questions/" + question["id"]), question)
        self.assertEqual(self.client.request("GET", "/health")["status"], "ok")

    def test_assess_uses_stored_question_and_returns_verdict(self):
        question = self.client.next_question()
        review = {
            "verdict": "correct",
            "feedback": "The publication argument is sound.",
            "suggested_rating": "good",
            "follow_up": "Which write is published?",
        }
        with patch.object(self.study.agent, "assess", return_value=review) as assess:
            result = self.client.assess(question["id"], "Use release/acquire.")
        self.assertTrue(result["is_correct"])
        self.assertTrue(result["graded"])
        self.assertEqual(result["verdict"], "correct")
        self.assertEqual(result["model_answer"], self.card["answer"])
        self.assertEqual(assess.call_args.args[0]["answer"], self.card["answer"])
        self.assertEqual(assess.call_args.args[1], "Use release/acquire.")
        presentation = self.study.store.presentation(question["id"])
        self.assertEqual(presentation["answer"], "Use release/acquire.")
        self.assertEqual(self.client.stats()["reviews"], 0)
        rated = self.client.rate(question["id"], "good", "Use release/acquire.")
        self.assertEqual(rated["rating"], "good")
        self.assertEqual(self.client.stats()["reviews"], 1)

    def test_history_lists_in_progress_and_finished_and_resumes_attempts(self):
        opened = self.client.next_question()
        history = self.client.history()
        self.assertEqual([i["id"] for i in history["in_progress"]], [opened["id"]])
        self.assertEqual(history["finished"], [])
        self.assertNotIn("attempt", self.client.question(opened["id"]))

        self.client.reveal(opened["id"], "my draft")
        self.assertEqual(self.client.question(opened["id"])["attempt"]["answer"], "my draft")
        self.assertEqual(len(self.client.history()["in_progress"]), 1)

        self.client.rate(opened["id"], "good", "my draft")
        history = self.client.history()
        self.assertEqual(history["in_progress"], [])
        self.assertEqual(history["finished"][0]["rating"], "good")
        attempt = self.client.question(opened["id"])["attempt"]
        self.assertEqual(attempt["rating"], "good")
        self.assertEqual(attempt["model_answer"], self.card["answer"])

    def test_history_keeps_the_newest_presentation_per_card_and_drops_stale_ones(self):
        first = self.client.next_question()
        second = self.client.next_question()
        self.assertEqual([i["id"] for i in self.client.history()["in_progress"]], [second["id"]])
        self.client.reveal(second["id"], "x")
        self.client.rate(second["id"], "good", "x")
        self.assertEqual(self.client.history()["in_progress"], [])
        self.assertNotEqual(first["id"], second["id"])

    def test_practice_again_presents_the_requested_card(self):
        question = self.client.next_question(card_id=self.card["id"])
        self.assertEqual(question["card_id"], self.card["id"])
        with self.assertRaises(APIError) as caught:
            self.client.next_question(card_id=99999)
        self.assertEqual(caught.exception.status, 404)

    def transcribe(self, image: str) -> dict:
        question = self.client.next_question()
        return self.client.request(
            "POST", f"/v1/questions/{question['id']}/transcribe", {"image": image}
        )

    def test_transcribe_sends_the_png_to_the_vision_model(self):
        self.config.transcribe_url = "http://llm.invalid/v1/chat/completions"
        self.config.transcribe_model = "vision-model"
        png = base64.b64encode(PNG_MAGIC + b"pixels").decode()
        reply = io.BytesIO(
            json.dumps({"choices": [{"message": {"content": " x = 1 \n"}}]}).encode()
        )
        with patch("urllib.request.urlopen", return_value=reply) as urlopen:
            result = self.transcribe(png)
        self.assertEqual(result["text"], "x = 1")
        sent = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(sent["model"], "vision-model")
        content = sent["messages"][0]["content"]
        self.assertIn(self.card["question"][:40], content[0]["text"])
        self.assertEqual(content[1]["image_url"]["url"], "data:image/png;base64," + png)

    def test_transcribe_rejects_bad_images_and_missing_config(self):
        with self.assertRaises(APIError) as caught:
            self.transcribe(base64.b64encode(PNG_MAGIC).decode())
        self.assertEqual(caught.exception.code, "transcribe_unconfigured")
        self.config.transcribe_url = "http://llm.invalid/v1/chat/completions"
        self.config.transcribe_model = "vision-model"
        for image in ("not base64!", base64.b64encode(b"GIF89a").decode(), 7):
            with self.assertRaises(APIError) as caught:
                self.transcribe(image)
            self.assertEqual(caught.exception.status, 400)

    def test_only_transcribe_accepts_large_bodies(self):
        self.config.transcribe_url = "http://llm.invalid/v1/chat/completions"
        self.config.transcribe_model = "vision-model"
        big = base64.b64encode(PNG_MAGIC + b"0" * 300_000).decode()
        reply = io.BytesIO(json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode())
        with patch("urllib.request.urlopen", return_value=reply):
            self.assertEqual(self.transcribe(big)["text"], "ok")
        question = self.client.next_question()
        with self.assertRaises(APIError) as caught:
            self.client.request(
                "POST", f"/v1/questions/{question['id']}/answers", {"answer": "x" * 300_000}
            )
        self.assertEqual(caught.exception.status, 413)

    def test_unknown_exclusion_does_not_block_a_new_question(self):
        question = self.client.next_question(exclude="presentation-from-another-database")
        self.assertEqual(question["card_id"], self.card["id"])

    def test_client_budget_includes_all_sequential_command_timeouts(self):
        self.config.timeout = 1800
        self.config.git_timeout = 7200
        settings = self.client.metadata()
        self.assertGreaterEqual(settings["request_timeout"], 1800 + 7200 + 2 * 90)
        self.assertEqual(self.client.timeout, settings["request_timeout"])

    def test_malformed_server_timeouts_are_recoverable_errors(self):
        for timeout in (None, "180", True, 0, -1, float("inf"), 999999999):
            with self.subTest(timeout=timeout):
                with patch.object(
                    self.client,
                    "request",
                    return_value={"api_version": 1, "request_timeout": timeout},
                ):
                    with self.assertRaisesRegex(DrillError, "request_timeout"):
                        self.client.metadata()

    def test_project_question_and_validation_through_command_adapter(self):
        root = Path(self.temp.name)
        (root / "main.rs").write_text("fn main() {}")
        self.config.projects = [Project("test", path=str(root))]
        self.config.command = [
            sys.executable,
            "-c",
            """
import json,sys
data=json.loads(sys.stdin.read().split("INPUT DATA:\\n",1)[1])
if "learner_answer" in data:
    correct="return" in data["learner_answer"]
    result={"verdict":"correct" if correct else "incorrect", "feedback":"Check main.",
            "suggested_rating":"good" if correct else "again", "follow_up":"What executes next?"}
else:
    excerpt=data["context"]["excerpts"][0]
    result={"question":"What does main do?", "answer":"It returns immediately.", "hints":[],
            "references":[{key:excerpt[key] for key in ("path","start_line","end_line")}]}
print(json.dumps(result))
""",
        ]
        question = self.client.next_question(mode="project")
        self.assertEqual(question["topic"], "project")
        self.assertEqual(question["project"], "test")
        self.assertEqual(question["references"][0]["path"], "main.rs")
        self.assertNotIn("answer", question)
        self.assertTrue(self.client.assess(question["id"], "It returns.")["is_correct"])
        self.assertFalse(self.client.assess(question["id"], "It spins forever.")["is_correct"])

    def test_partial_and_incorrect_are_distinct(self):
        for verdict, rating in (("partial", "hard"), ("incorrect", "again")):
            question = self.client.next_question()
            with patch.object(
                self.study.agent,
                "assess",
                return_value={
                    "verdict": verdict,
                    "feedback": "More reasoning needed.",
                    "suggested_rating": rating,
                    "follow_up": "Why?",
                },
            ):
                result = self.client.assess(question["id"], "My reasoning.")
            self.assertEqual(result["verdict"], verdict)
            self.assertFalse(result["is_correct"])

    def test_review_requires_reveal_and_is_idempotent(self):
        question = self.client.next_question()
        with self.assertRaises(APIError) as error:
            self.client.rate(question["id"], "good", "")
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.client.reveal(question["id"])["model_answer"], self.card["answer"])
        first = self.client.rate(question["id"], "good", "My answer.")
        second = self.client.rate(question["id"], "good", "My answer.")
        self.assertEqual(first, second)
        self.assertEqual(self.client.stats()["reviews"], 1)
        self.assertEqual(self.client.reveal(question["id"])["model_answer"], self.card["answer"])
        with self.assertRaises(APIError) as error:
            self.client.rate(question["id"], "easy", "My answer.")
        self.assertEqual(error.exception.status, 409)
        with self.assertRaises(APIError):
            self.client.assess(question["id"], "Another answer.")

    def test_reveal_without_answer_preserves_submission_and_feedback(self):
        question = self.client.next_question()
        review = {
            "verdict": "correct",
            "feedback": "The ordering argument is sound.",
            "suggested_rating": "good",
            "follow_up": "What is published?",
        }
        with patch.object(self.study.agent, "assess", return_value=review):
            self.client.assess(question["id"], "Release/acquire publishes the writes.")
        before = self.study.store.presentation(question["id"])
        self.client.reveal(question["id"])
        self.assertEqual(self.study.store.presentation(question["id"]), before)

        # An explicitly supplied replacement draft still invalidates old feedback.
        self.client.reveal(question["id"], "")
        after = self.study.store.presentation(question["id"])
        self.assertEqual(after["answer"], "")
        self.assertEqual(after["feedback"], "")

    def test_stale_presentation_cannot_overwrite_a_newer_review(self):
        old = self.client.next_question()
        new = self.client.next_question()
        self.assertEqual(old["card_id"], new["card_id"])
        self.client.reveal(old["id"])
        self.client.reveal(new["id"])
        scheduled = self.client.rate(new["id"], "easy", "My reasoning.")
        with self.assertRaises(APIError) as error:
            self.client.rate(old["id"], "again", "An older answer.")
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(error.exception.code, "stale_presentation")
        self.assertEqual(self.client.stats()["reviews"], 1)
        due = self.study.store.db.execute(
            "SELECT due FROM cards WHERE id = ?", (new["card_id"],)
        ).fetchone()[0]
        self.assertEqual(due, scheduled["due"])
        self.assertEqual(self.client.rate(new["id"], "easy", "My reasoning."), scheduled)

    def test_unicode_answers_fit_the_documented_character_limit(self):
        question = self.client.next_question()
        review = {
            "verdict": "correct",
            "feedback": "Reviewed.",
            "suggested_rating": "good",
            "follow_up": "Why?",
        }
        answer = "😀" * 20000
        with patch.object(self.study.agent, "assess", return_value=review) as assess:
            self.assertTrue(self.client.assess(question["id"], answer)["is_correct"])
            self.assertEqual(assess.call_args.args[1], answer)

    def test_question_ids_survive_server_restart(self):
        question = self.client.next_question()
        self.client.reveal(question["id"], "A saved answer.")
        first = self.client.rate(question["id"], "good", "A saved answer.")
        self.server.close()
        reopened = Study(self.config)
        try:
            with RunningServer(StudyService(reopened)) as server:
                client = APIClient(server.url)
                try:
                    resumed = client.question(question["id"])
                    self.assertEqual(resumed.pop("attempt")["answer"], "A saved answer.")
                    self.assertEqual(resumed, question)
                    self.assertEqual(client.rate(question["id"], "good", "A saved answer."), first)
                    self.assertEqual(client.stats()["reviews"], 1)
                finally:
                    client.close()
        finally:
            reopened.store.close()

    def test_answer_history_and_first_answer_progress_survive_server_restart(self):
        question = self.client.next_question()
        for verdict in ("incorrect", "correct"):
            review = {
                "verdict": verdict,
                "feedback": "Specific feedback on the publication argument.",
                "suggested_rating": "good",
                "follow_up": "Why?",
            }
            with patch.object(self.study.agent, "assess", return_value=review):
                self.client.assess(question["id"], f"My {verdict} attempt")
        # No manual rating is necessary for answer history to persist.
        self.server.close()
        reopened = Study(self.config)
        try:
            with RunningServer(StudyService(reopened)) as server:
                client = APIClient(server.url)
                try:
                    stats = client.stats()
                    self.assertEqual(stats["reviews"], 0)
                    self.assertEqual(stats["learning"]["answer_attempts"], 2)
                    self.assertEqual(stats["learning"]["graded"], 1)
                    self.assertEqual(stats["learning"]["incorrect"], 1)
                    self.assertEqual(stats["recent_results"][0]["verdict"], "incorrect")
                    client.request(
                        "POST", f"/v1/questions/{question['id']}/reviews", {"rating": "easy"}
                    )
                    self.assertEqual(client.stats()["learning"]["correct"], 0)
                finally:
                    client.close()
        finally:
            reopened.store.close()

    def test_invalid_requests_do_not_invoke_backend(self):
        question = self.client.next_question()
        requests = [
            ("/v1/questions", {"mode": "invalid"}, 400),
            ("/v1/questions", {"topic": "unknown"}, 400),
            ("/v1/questions", {"project": "unknown"}, 400),
            ("/v1/questions", {"exclude": 1}, 400),
            ("/v1/questions", {"extra": 1}, 400),
            ("/v1/questions/missing/answers", {"answer": "test"}, 404),
            (f"/v1/questions/{question['id']}/answers", {"answer": ""}, 400),
            (f"/v1/questions/{question['id']}/answers", {"answer": 1}, 400),
            (f"/v1/questions/{question['id']}/answers", {"answer": "\ud800"}, 400),
            (f"/v1/questions/{question['id']}/answers", {"answer": "x" * 20001}, 400),
            (
                f"/v1/questions/{question['id']}/answers",
                {"answer": "test", "model_answer": "forged"},
                400,
            ),
        ]
        with patch.object(self.study.agent, "assess") as assess:
            for path, body, expected in requests:
                with self.subTest(path=path, body=str(body)[:80]):
                    status, payload = self.raw(
                        "POST", path, json.dumps(body), {"Content-Type": "application/json"}
                    )
                    self.assertEqual(status, expected, payload)
            assess.assert_not_called()
        for body in ("{", "[]", "null", b"\xff"):
            status, _ = self.raw(
                "POST", "/v1/questions", body, {"Content-Type": "application/json"}
            )
            self.assertEqual(status, 400)
        self.assertEqual(self.raw("POST", "/v1/questions", "{}")[0], 415)
        self.assertEqual(self.raw("DELETE", "/v1/questions")[0], 405)
        self.assertEqual(
            self.raw(
                "POST", "/v1/questions", "x" * (MAX_BODY + 1), {"Content-Type": "application/json"}
            )[0],
            413,
        )
        self.assertEqual(
            self.raw(
                "POST",
                "/v1/questions",
                "{}",
                {"Content-Type": "application/json", "Origin": "https://example.com"},
            )[0],
            403,
        )
        self.assertEqual(self.raw("GET", "/health", headers={"Host": "example.com"})[0], 403)
        self.assertEqual(self.client.stats()["reviews"], 0)

    def test_backend_error_is_json_and_service_recovers(self):
        question = self.client.next_question()
        with patch.object(self.study.agent, "assess", side_effect=DrillError("Login required")):
            with self.assertRaises(APIError) as error:
                self.client.assess(question["id"], "Test")
        self.assertEqual(error.exception.status, 502)
        self.assertIn("Login required", str(error.exception))
        self.assertEqual(self.client.reveal(question["id"])["model_answer"], self.card["answer"])

    def test_busy_request_does_not_queue_another_model_call(self):
        question = self.client.next_question()
        entered, release = threading.Event(), threading.Event()

        def slow(*_args):
            entered.set()
            self.assertTrue(release.wait(10))
            return {
                "verdict": "partial",
                "feedback": "Keep going.",
                "suggested_rating": "hard",
                "follow_up": "Why?",
            }

        other = APIClient(self.server.url)
        self.addCleanup(other.close)
        with concurrent.futures.ThreadPoolExecutor() as pool:
            with patch.object(self.study.agent, "assess", side_effect=slow) as assess:
                future = pool.submit(self.client.assess, question["id"], "Test")
                try:
                    self.assertTrue(entered.wait(10))
                    with self.assertRaises(APIError) as error:
                        other.assess(question["id"], "Second")
                    self.assertEqual(error.exception.status, 503)
                    self.assertEqual(other.request("GET", "/health")["status"], "ok")
                finally:
                    release.set()
                future.result(10)
                self.assertEqual(assess.call_count, 1)

    def test_client_close_interrupts_request_without_stopping_shared_server(self):
        question = self.client.next_question()
        entered, release = threading.Event(), threading.Event()

        def slow(*_args):
            entered.set()
            release.wait(10)
            return {
                "verdict": "correct",
                "feedback": "Fine.",
                "suggested_rating": "good",
                "follow_up": "Why?",
            }

        with concurrent.futures.ThreadPoolExecutor() as pool:
            with patch.object(self.study.agent, "assess", side_effect=slow):
                future = pool.submit(self.client.assess, question["id"], "Test")
                try:
                    self.assertTrue(entered.wait(10))
                    self.client.close()
                    with self.assertRaises(DrillError):
                        future.result(3)
                finally:
                    release.set()
        other = APIClient(self.server.url)
        self.addCleanup(other.close)
        self.assertEqual(other.request("GET", "/health")["status"], "ok")

    def test_optional_bearer_authentication_and_bind_guard(self):
        with self.assertRaises(DrillError):
            make_server(self.service, "0.0.0.0", 0)
        with RunningServer(self.service, token="test-secret") as server:
            missing = APIClient(server.url)
            good = APIClient(server.url, token="test-secret")
            try:
                with self.assertRaises(APIError) as error:
                    missing.metadata()
                self.assertEqual(error.exception.status, 401)
                self.assertEqual(good.metadata()["api_version"], 1)
                status, response = self.raw(
                    "GET",
                    "/health",
                    headers={"Authorization": "Bearer test-secret", "Host": "drill.example"},
                    server=server,
                )
                self.assertEqual(status, 200, response)
            finally:
                missing.close()
                good.close()

    def test_explicit_unauthenticated_bind_serves_lan_hosts_but_not_browsers(self):
        with RunningServer(self.service, "0.0.0.0", allow_unauthenticated=True) as server:
            client = APIClient(server.url)
            try:
                self.assertEqual(client.metadata()["api_version"], 1)
                status, response = self.raw(
                    "GET", "/health", headers={"Host": "studybox:8765"}, server=server
                )
                self.assertEqual(status, 200, response)
                status, _ = self.raw(
                    "GET",
                    "/health",
                    headers={"Host": "studybox:8765", "Origin": "http://evil.example"},
                    server=server,
                )
                self.assertEqual(status, 403)
            finally:
                client.close()

    def test_demo_reports_ungraded_instead_of_claiming_correctness(self):
        demo = Study(self.config, demo=True)
        try:
            with RunningServer(StudyService(demo)) as server:
                client = APIClient(server.url)
                try:
                    question = client.next_question()
                    with patch.object(demo.agent, "assess") as assess:
                        result = client.assess(question["id"], "Anything")
                    self.assertEqual(result["verdict"], "ungraded")
                    self.assertFalse(result["graded"])
                    self.assertIsNone(result["is_correct"])
                    assess.assert_not_called()
                finally:
                    client.close()
        finally:
            demo.store.close()

    def test_follow_ups_need_a_reveal_and_return_with_the_card(self):
        question = self.client.next_question()
        with patch.object(self.study.agent, "answer_follow_up", return_value="Because x.") as ask:
            with self.assertRaises(APIError) as error:
                self.client.ask_follow_up(question["id"], "Why?")
            self.assertEqual(error.exception.status, 409)
            ask.assert_not_called()

            self.client.reveal(question["id"], "My attempt.")
            result = self.client.ask_follow_up(question["id"], "  Why not seq_cst?  ")
            self.assertEqual(result["question"], "Why not seq_cst?")
            self.assertEqual(result["answer"], "Because x.")
            self.assertEqual(ask.call_args.args[1], "My attempt.")
            self.assertEqual(ask.call_args.args[3], [])

            # Asking stays open after rating; earlier Q&A is passed as context.
            self.client.rate(question["id"], "good", "My attempt.")
            self.client.ask_follow_up(question["id"], "And on ARM?")
            self.assertEqual(ask.call_args.args[3][0]["question"], "Why not seq_cst?")

        later = self.study.store.present(question["card_id"])
        self.assertNotIn("follow_ups", self.client.request("GET", f"/v1/questions/{later}"))
        saved = self.client.reveal(later)["follow_ups"]
        self.assertEqual([f["question"] for f in saved], ["Why not seq_cst?", "And on ARM?"])

    def test_invalid_follow_ups_do_not_invoke_backend(self):
        question = self.client.next_question()
        self.client.reveal(question["id"])
        with patch.object(self.study.agent, "answer_follow_up") as ask:
            for body in ({}, {"question": " "}, {"question": 3}, {"question": "x", "y": 1}):
                status, _ = self.raw(
                    "POST",
                    f"/v1/questions/{question['id']}/follow-ups",
                    json.dumps(body),
                    {"Content-Type": "application/json"},
                )
                self.assertEqual(status, 400)
            ask.assert_not_called()

    def test_demo_rejects_follow_ups(self):
        demo = Study(self.config, demo=True)
        try:
            with RunningServer(StudyService(demo)) as server:
                client = APIClient(server.url)
                try:
                    question = client.next_question()
                    client.reveal(question["id"])
                    with self.assertRaises(APIError) as error:
                        client.ask_follow_up(question["id"], "Why?")
                    self.assertEqual(error.exception.status, 409)
                finally:
                    client.close()
        finally:
            demo.store.close()

    def test_requests_pick_a_configured_model(self):
        self.config.models = {"local": "qwen4", "venice": "deepseek-v4-pro"}
        self.config.default_model = "local"
        settings = self.client.metadata()
        self.assertEqual(settings["models"], ["local", "venice"])
        self.assertEqual(settings["default_model"], "local")
        question = self.client.next_question()
        seen = []
        review = {
            "verdict": "correct",
            "feedback": "Good.",
            "suggested_rating": "good",
            "follow_up": "Why?",
        }

        def assess(card, answer):
            seen.append(self.study.agent.argv())
            return review

        with patch.object(self.study.agent, "assess", side_effect=assess):
            self.client.assess(question["id"], "First.", model="venice")
            self.client.assess(question["id"], "Second.")
        self.assertEqual(seen[0][-2:], ["--model", "deepseek-v4-pro"])
        self.assertEqual(seen[1][-2:], ["--model", "qwen4"])
        self.assertIsNone(self.study.agent.model)

        with patch.object(self.study.agent, "assess") as assess:
            with self.assertRaises(APIError) as error:
                self.client.assess(question["id"], "Third.", model="gpt")
            self.assertEqual(error.exception.status, 400)
            assess.assert_not_called()

    def test_no_configured_models_leaves_the_command_unchanged(self):
        self.assertEqual(self.client.metadata()["models"], [])
        self.assertEqual(self.study.agent.argv(), self.config.command)
        with self.assertRaises(APIError) as error:
            self.client.next_question(model="venice")
        self.assertEqual(error.exception.status, 400)


if __name__ == "__main__":
    unittest.main()
