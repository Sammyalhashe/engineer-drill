import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import Button, DataTable, Input, Markdown, Select, Static, TextArea

from engineer_drill.app import DrillApp, HistoryScreen
from engineer_drill.client import APIClient, APIError
from engineer_drill.config import Config, DrillError
from engineer_drill.deck import seed_cards
from engineer_drill.http_api import RunningServer
from engineer_drill.service import StudyService
from engineer_drill.study import Study


class TuiTests(unittest.IsolatedAsyncioTestCase):
    async def test_embedded_server_requires_a_private_token(self):
        with tempfile.TemporaryDirectory() as temp:
            study = Study(Config(data_dir=Path(temp)), demo=True)
            try:
                app = DrillApp(study)
                async with app.run_test(size=(100, 35)):
                    await self.wait_ready(app)
                    anonymous = APIClient(app._embedded.url)
                    try:
                        with self.assertRaises(APIError) as error:
                            await asyncio.to_thread(anonymous.metadata)
                        self.assertEqual(error.exception.status, 401)
                    finally:
                        anonymous.close()
            finally:
                study.store.close()

    async def test_tui_connects_to_existing_server_and_leaves_it_running(self):
        with tempfile.TemporaryDirectory() as temp:
            study = Study(Config(data_dir=Path(temp)), demo=True)
            try:
                with RunningServer(StudyService(study)) as server:
                    app = DrillApp(APIClient(server.url))
                    async with app.run_test(size=(100, 35)) as pilot:
                        await self.wait_ready(app)
                        self.assertNotIn("answer", app.card)
                        await pilot.press("ctrl+r")
                        await self.wait_ready(app)
                        self.assertTrue(app.model_answer)
                    check = APIClient(server.url)
                    try:
                        self.assertEqual(check.request("GET", "/health")["status"], "ok")
                        study.runner.check_active()
                    finally:
                        check.close()
            finally:
                study.store.close()

    async def wait_ready(self, app):
        for _ in range(1000):
            if not app.busy:
                return
            await asyncio.sleep(0.02)
        self.fail("App worker did not finish")

    async def test_answer_reveal_rate_and_next(self):
        with tempfile.TemporaryDirectory() as temp:
            study = Study(Config(data_dir=Path(temp)), demo=True)
            try:
                app = DrillApp(study)
                async with app.run_test(size=(110, 45)) as pilot:
                    await self.wait_ready(app)
                    self.assertIsNotNone(app.card)
                    self.assertFalse(app.query_one("#ratings").display)
                    first_id = app.card["id"]
                    app.query_one("#answer", TextArea).load_text(
                        "I think the ownership rules matter."
                    )
                    app.action_hint()
                    self.assertEqual(app.hints_shown, 1)
                    await pilot.press("ctrl+r")
                    await self.wait_ready(app)
                    await pilot.pause()
                    self.assertTrue(app.query_one("#ratings").display)
                    await pilot.press("alt+3")
                    await self.wait_ready(app)
                    await pilot.pause()
                    self.assertEqual(study.store.stats()["reviews"], 1)
                    self.assertTrue(app.query_one("#rate-good", Button).disabled)
                    app.action_rate("good")
                    self.assertEqual(study.store.stats()["reviews"], 1)
                    await pilot.press("ctrl+n")
                    await self.wait_ready(app)
                    self.assertNotEqual(app.card["id"], first_id)
                    self.assertEqual(app.query_one("#answer", TextArea).text, "")
                    app.action_stats()
                    await pilot.pause()
                    await pilot.press("escape")
            finally:
                study.store.close()

    async def test_agent_feedback_and_recoverable_error(self):
        with tempfile.TemporaryDirectory() as temp:
            study = Study(Config(data_dir=Path(temp)))
            card = study.store.add(seed_cards()[0])
            try:
                app = DrillApp(study)
                async with app.run_test(size=(110, 45)) as pilot:
                    await self.wait_ready(app)
                    self.assertEqual(app.card["card_id"], card["id"])
                    app.action_assess()
                    self.assertFalse(app.revealed)
                    app.query_one("#answer", TextArea).load_text("  Use release and acquire.\n")
                    review = {
                        "feedback": "Explain happens-before too.",
                        "suggested_rating": "hard",
                        "follow_up": "What gets published?",
                    }
                    with patch.object(study.agent, "assess", return_value=review):
                        app.action_assess()
                        await self.wait_ready(app)
                    self.assertTrue(app.revealed)
                    self.assertIn("happens-before", app.review_feedback)
                    self.assertEqual(study.store.stats()["reviews"], 0)
                    app.action_reveal()
                    await self.wait_ready(app)
                    app.action_rate("good")
                    await self.wait_ready(app)
                    saved = study.store.db.execute(
                        "SELECT answer, feedback FROM reviews"
                    ).fetchone()
                    self.assertEqual(saved["answer"], "Use release and acquire.")
                    self.assertEqual(json.loads(saved["feedback"])["verdict"], "partial")
                    with patch.object(study, "next_card", side_effect=DrillError("Retry me")):
                        app.action_next_card()
                        await self.wait_ready(app)
                    self.assertIn("Retry me", str(app.query_one("#status", Static).render()))
                    self.assertFalse(app.query_one("#working").display)
                    self.assertEqual(app.card["card_id"], card["id"])
                    self.assertFalse(app.query_one("#next", Button).disabled)
                    await pilot.pause()
            finally:
                study.store.close()

    async def test_filters_and_small_terminal(self):
        with tempfile.TemporaryDirectory() as temp:
            study = Study(Config(data_dir=Path(temp)), demo=True)
            try:
                app = DrillApp(study)
                async with app.run_test(size=(80, 24)) as pilot:
                    await self.wait_ready(app)
                    app.query_one("#topic", Select).value = "rust"
                    app.action_next_card()
                    await self.wait_ready(app)
                    self.assertEqual(app.card["topic"], "rust")
                    self.assertIsInstance(app.query_one("#question"), Markdown)
                    await pilot.pause()
            finally:
                study.store.close()

    async def test_progress_screen_shows_graded_history_in_a_small_terminal(self):
        with tempfile.TemporaryDirectory() as temp:
            study = Study(Config(data_dir=Path(temp)))
            card = study.store.add(seed_cards()[0])
            presentation = study.store.present(card["id"])
            study.store.record_assessment(
                presentation,
                "My explanation",
                {"verdict": "incorrect", "feedback": "Explain happens-before."},
            )
            try:
                app = DrillApp(study)
                async with app.run_test(size=(80, 24)) as pilot:
                    await self.wait_ready(app)
                    app.action_stats()
                    for _ in range(1000):
                        await pilot.pause()
                        if app.screen.query("#progress-report"):
                            break
                        await asyncio.sleep(0.02)
                    report = app.screen.report()
                    self.assertIn("1 first graded answers", report)
                    self.assertIn("**Incorrect:** 1", report)
                    self.assertIn("Explain happens-before.", report)
                    self.assertIn("Suggested practice", report)
                    self.assertIsInstance(app.screen.query_one("#progress-report"), Markdown)
                    await pilot.press("escape")
                    self.assertIsNotNone(app.card)
            finally:
                study.store.close()

    async def test_history_resumes_in_progress_and_reviews_finished(self):
        with tempfile.TemporaryDirectory() as temp:
            study = Study(Config(data_dir=Path(temp)), demo=True)
            try:
                app = DrillApp(study)
                async with app.run_test(size=(120, 45)) as pilot:
                    await self.wait_ready(app)
                    finished_id = app.card["id"]
                    app.query_one("#answer", TextArea).load_text("Finished attempt.")
                    app.action_reveal()
                    await self.wait_ready(app)
                    app.action_rate("good")
                    await self.wait_ready(app)
                    app.action_next_card()
                    await self.wait_ready(app)
                    open_id = app.card["id"]
                    app.query_one("#answer", TextArea).load_text("Half done.")
                    app.action_reveal()
                    await self.wait_ready(app)

                    app.action_history()
                    await self.wait_ready(app)
                    await pilot.pause()
                    self.assertIsInstance(app.screen, HistoryScreen)
                    self.assertEqual(app.screen.query_one("#in_progress", DataTable).row_count, 1)
                    self.assertEqual(app.screen.query_one("#finished", DataTable).row_count, 1)
                    await pilot.press("escape")
                    await pilot.pause()

                    app._open_history_item(finished_id)
                    await self.wait_ready(app)
                    self.assertEqual(app.card["id"], finished_id)
                    self.assertEqual(app.query_one("#answer", TextArea).text, "Finished attempt.")
                    self.assertTrue(app.rated)
                    self.assertTrue(app.query_one("#practice").display)
                    self.assertEqual(study.store.stats()["reviews"], 1)

                    app.action_practice()
                    await self.wait_ready(app)
                    self.assertNotEqual(app.card["id"], finished_id)
                    self.assertFalse(app.rated)
                    self.assertFalse(app.query_one("#practice").display)

                    app._open_history_item(open_id)
                    await self.wait_ready(app)
                    self.assertEqual(app.query_one("#answer", TextArea).text, "Half done.")
                    self.assertTrue(app.revealed)
                    self.assertFalse(app.rated)
            finally:
                study.store.close()

    async def test_follow_up_questions_after_reveal(self):
        with tempfile.TemporaryDirectory() as temp:
            study = Study(Config(data_dir=Path(temp)))
            study.store.add(seed_cards()[0])
            try:
                app = DrillApp(study)
                async with app.run_test(size=(110, 45)):
                    await self.wait_ready(app)
                    self.assertFalse(app.query_one("#follow-up-row").display)
                    app.action_reveal()
                    await self.wait_ready(app)
                    self.assertTrue(app.query_one("#follow-up-row").display)
                    app.query_one("#follow-up", Input).value = "Why acquire on the load?"
                    with patch.object(
                        study.agent, "answer_follow_up", return_value="It pairs with release."
                    ):
                        app.action_follow_up()
                        await self.wait_ready(app)
                    self.assertEqual(app.query_one("#follow-up", Input).value, "")
                    self.assertEqual(app.follow_ups[0]["answer"], "It pairs with release.")
                    rendered = app.query_one("#feedback", Markdown).source
                    self.assertIn("Your follow-ups", rendered)
                    self.assertIn("Why acquire on the load?", rendered)
            finally:
                study.store.close()

    async def test_revealing_an_edited_draft_clears_previous_feedback(self):
        with tempfile.TemporaryDirectory() as temp:
            study = Study(Config(data_dir=Path(temp)))
            study.store.add(seed_cards()[0])
            try:
                app = DrillApp(study)
                async with app.run_test(size=(110, 45)):
                    await self.wait_ready(app)
                    app.query_one("#answer", TextArea).load_text("My first explanation.")
                    review = {
                        "verdict": "partial",
                        "feedback": "Explain the ordering.",
                        "suggested_rating": "hard",
                        "follow_up": "Why?",
                    }
                    with patch.object(study.agent, "assess", return_value=review):
                        app.action_assess()
                        await self.wait_ready(app)
                    self.assertTrue(app.review_feedback)
                    app.query_one("#answer", TextArea).load_text("A revised explanation.")
                    app.action_reveal()
                    await self.wait_ready(app)
                    self.assertEqual(app.review_feedback, "")
                    self.assertTrue(app.model_answer)
                    app.action_rate("hard")
                    await self.wait_ready(app)
                    self.assertEqual(
                        study.store.db.execute("SELECT feedback FROM reviews").fetchone()[0], ""
                    )
            finally:
                study.store.close()

    async def test_quit_cancels_pending_agent(self):
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "started"
            config = Config(
                data_dir=Path(temp),
                command=[
                    sys.executable,
                    "-c",
                    f"from pathlib import Path; import time; Path({str(marker)!r}).touch(); time.sleep(30)",
                ],
            )
            study = Study(config)
            try:
                app = DrillApp(study)
                async with app.run_test(size=(100, 35)) as pilot:
                    for _ in range(1000):
                        if marker.exists():
                            break
                        await asyncio.sleep(0.02)
                    self.assertTrue(marker.exists())
                    await pilot.press("ctrl+q")
            finally:
                study.runner.cancel()
                study.store.close()


if __name__ == "__main__":
    unittest.main()
