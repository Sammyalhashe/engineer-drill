import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engineer_drill.agent import Agent
from engineer_drill.config import Config, DrillError, Project, load_config
from engineer_drill.deck import seed_cards
from engineer_drill.learning import summarize
from engineer_drill.projects import Context
from engineer_drill.service import StudyService
from engineer_drill.store import Store
from engineer_drill.study import Study


def assessment(verdict, feedback="Explain the ordering."):
    return {
        "verdict": verdict,
        "feedback": feedback,
        "suggested_rating": "good" if verdict == "correct" else "hard",
        "follow_up": "Which operation publishes the data?",
        "graded": verdict != "ungraded",
    }


class LearningTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "history.sqlite3"
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())

    def card(self, topic="concurrency", project=None, feature=""):
        return self.store.add(
            {
                **seed_cards()[0],
                "kind": "project" if project else "knowledge",
                "topic": topic,
                "project": project.identity if project else "",
                "context": {"project": project.name} if project else None,
                "feature": feature,
            }
        )

    def attempt(self, card, verdict, *, presentation=None, feedback="Explain the ordering."):
        presentation = presentation or self.store.present(card["id"])
        self.store.record_assessment(
            presentation, "My private answer", assessment(verdict, feedback)
        )
        return presentation

    def reopen(self):
        self.store.close()
        self.store = Store(self.path)

    def test_retries_are_immutable_but_do_not_inflate_first_answer_progress(self):
        card = self.card()
        presentation = self.attempt(card, "incorrect")
        self.attempt(card, "correct", presentation=presentation)
        self.assertEqual(self.store.stats()["learning"]["answer_attempts"], 2)
        self.assertEqual(self.store.stats()["learning"]["incorrect"], 1)
        self.assertEqual(self.store.stats()["learning"]["correct"], 0)
        due = self.store.review(presentation, "easy")["due"]
        # Editing/revealing the latest draft must not erase actual assessments.
        self.store.save_submission(presentation, "Edited draft")
        self.reopen()
        stats = self.store.stats()
        self.assertEqual(stats["learning"]["answer_attempts"], 2)
        self.assertEqual(stats["learning"]["graded"], 1)
        self.assertEqual(stats["learning"]["incorrect"], 1)
        self.assertEqual(stats["learning"]["solid"], 1)
        self.assertEqual(self.store.review(presentation, "easy")["due"], due)
        answers = self.store.db.execute(
            "SELECT answer,payload FROM assessments ORDER BY id"
        ).fetchall()
        self.assertEqual([r["answer"] for r in answers], ["My private answer"] * 2)
        self.assertEqual(
            [json.loads(r["payload"])["verdict"] for r in answers], ["incorrect", "correct"]
        )

    def test_later_first_answers_track_recovery_and_a_subsequent_gap(self):
        card = self.card()
        self.attempt(card, "partial")
        self.assertEqual(self.store.stats()["learning"]["needs_work"], 1)
        self.attempt(card, "correct")
        learning = self.store.stats()["learning"]
        self.assertEqual((learning["needs_work"], learning["recovered"]), (0, 1))
        self.attempt(card, "incorrect")
        learning = self.store.stats()["learning"]
        self.assertEqual((learning["needs_work"], learning["recovered"]), (1, 0))
        self.assertEqual(learning["graded"], 3)
        self.assertEqual(learning["reviews"], 0)  # Assessment needs no manual rating.

    def test_trends_compare_separate_first_answers_and_need_sufficient_evidence(self):
        card = self.card()
        for verdict in ["incorrect"] * 3 + ["correct"] * 2:
            self.attempt(card, verdict)
        self.assertEqual(self.store.stats()["learning"]["trend"], "insufficient_history")
        self.attempt(card, "correct")
        learning = self.store.stats()["learning"]
        self.assertEqual(learning["trend"], "improving")
        self.assertEqual(learning["trend_window"], 3)
        self.assertEqual(
            (learning["previous_correct_rate"], learning["recent_correct_rate"]), (0, 1)
        )
        for _ in range(6):
            self.attempt(card, "incorrect")
        self.assertEqual(self.store.stats()["learning"]["trend"], "declining")

    def test_self_ratings_and_ungraded_answers_never_claim_correctness(self):
        card = self.card()
        for _ in range(3):
            presentation = self.attempt(card, "ungraded")
            self.store.review(presentation, "easy")
        learning = self.store.stats()["learning"]
        self.assertEqual(learning["graded"], 0)
        self.assertIsNone(learning["correct_rate"])
        self.assertEqual(learning["solid"], 3)
        self.assertEqual(learning["evidence"], "self_ratings")
        self.assertEqual(learning["trend"], "insufficient_history")
        # A valid-looking verdict explicitly marked ungraded must also be excluded.
        presentation = self.store.present(card["id"])
        self.store.record_assessment(
            presentation, "test", {**assessment("correct"), "graded": False}
        )
        self.assertEqual(self.store.stats()["learning"]["graded"], 0)

    def test_exact_twenty_point_trend_changes_are_not_lost_to_rounding(self):
        lower = ["correct"] * 8 + ["incorrect"] * 2
        higher = ["correct"] * 10
        for verdicts, expected in ((lower + higher, "improving"), (higher + lower, "declining")):
            with self.subTest(expected=expected):
                result = summarize([{"card_id": 1, "verdict": v} for v in verdicts], [])
                self.assertEqual(result["trend"], expected)

    def test_reports_group_projects_and_features_without_exposing_identities(self):
        project = Project("queue", path="/private/checkout")
        self.attempt(self.card("rust", project, "shutdown"), "incorrect")
        self.attempt(self.card("rust", project, "enqueue"), "correct")
        self.attempt(self.card("c++"), "partial")
        report = self.store.stats()
        self.assertEqual(report["projects"][0]["project"], "queue")
        self.assertEqual(report["projects"][0]["graded"], 2)
        self.assertEqual(
            {r["feature"]: r["correct"] for r in report["features"]}, {"shutdown": 0, "enqueue": 1}
        )
        self.assertEqual({r["topic"]: r["graded"] for r in report["topics"]}, {"rust": 2, "c++": 1})
        self.assertTrue(any(r.get("feature") == "shutdown" for r in report["recommended_practice"]))
        self.assertNotIn("/private/checkout", json.dumps(report))
        self.assertNotIn("My private answer", json.dumps(report))

    def test_history_context_is_scoped_and_bounded(self):
        project = Project("queue", path="/private/checkout")
        card = self.card("rust", project, "shutdown")
        for _ in range(8):
            self.attempt(card, "partial", feedback="x" * 5000)
        self.attempt(
            self.card("rust", Project("other", path="/other"), "shutdown"),
            "incorrect",
            feedback="UNRELATED PROJECT",
        )
        self.attempt(
            self.card("rust", project, "enqueue"), "incorrect", feedback="UNRELATED FEATURE"
        )
        self.attempt(self.card("c++"), "incorrect", feedback="UNRELATED TOPIC")
        history = self.store.learning_profile().context(
            kind="project", project=project.identity, feature="shutdown"
        )
        self.assertEqual(history["summary"]["graded"], 8)
        self.assertEqual(len(history["recent_attempts"]), 5)
        self.assertEqual(len(history["recent_attempts"][0]["feedback"]), 1200)
        self.assertNotIn("UNRELATED", json.dumps(history))
        self.assertNotIn("My private answer", json.dumps(history))

    def test_existing_feedback_imports_once_and_preserves_schedule(self):
        card = self.card()
        presentation = self.store.present(card["id"])
        # Simulate v1, where only the latest grade was saved with the presentation/review.
        payload = json.dumps({"id": presentation, **assessment("partial")})
        self.store.save_submission(presentation, "Legacy answer", payload)
        due = self.store.review(presentation, "hard")["due"]
        pending = self.store.present(card["id"])
        self.store.save_submission(pending, "Pending answer", json.dumps(assessment("correct")))
        self.store.db.execute("PRAGMA user_version = 1")
        self.store.db.commit()
        self.reopen()
        self.assertEqual(self.store.stats()["learning"]["answer_attempts"], 2)
        self.assertTrue(all(a["imported"] for a in self.store.stats()["recent_results"]))
        self.assertEqual(self.store.review(presentation, "hard")["due"], due)
        self.reopen()
        self.assertEqual(self.store.stats()["learning"]["answer_attempts"], 2)
        # Also reconcile new v1 writes after a rollback without resetting the schema version.
        new = self.store.present(card["id"])
        self.store.save_submission(
            new, "After rollback", json.dumps({"id": new, **assessment("incorrect")})
        )
        self.store.review(new, "again")
        self.reopen()
        self.assertEqual(self.store.stats()["learning"]["answer_attempts"], 3)
        self.reopen()
        self.assertEqual(self.store.stats()["learning"]["answer_attempts"], 3)

    def test_legacy_review_without_presentation_has_a_stable_import_identity(self):
        card = self.card()
        self.store.rate(card["id"], "good", "Old answer", json.dumps(assessment("correct")))
        self.reopen()
        self.reopen()
        self.assertEqual(self.store.stats()["learning"]["correct"], 1)


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.study = Study(
            Config(data_dir=self.root, topics=("rust", "c++", "firmware")), rng=random.Random(42)
        )
        self.addCleanup(self.study.store.close)

    def history(self, topic, verdict, *, project=None, feature="", feedback="A specific gap"):
        card = self.study.store.add(
            {
                **seed_cards()[0],
                "topic": topic,
                "kind": "project" if project else "knowledge",
                "project": project.identity if project else "",
                "feature": feature,
                "context": {"project": project.name} if project else None,
            }
        )
        for _ in range(3):
            presentation = self.study.store.present(card["id"])
            self.study.store.record_assessment(
                presentation, "answer", assessment(verdict, feedback)
            )
        return card

    def test_new_questions_weight_weak_topics_and_request_harder_strong_questions(self):
        self.history("rust", "incorrect")
        self.history("c++", "correct")
        self.assertEqual(
            self.study.store.learning_profile().context(topic="c++")["summary"]["practice_goal"],
            "stretch",
        )
        with (
            patch.object(self.study.store, "due", return_value=None),
            patch.object(self.study.rng, "choices", wraps=self.study.rng.choices) as choices,
            patch.object(self.study.agent, "generate", return_value=seed_cards()[0]) as generate,
        ):
            self.study.next_card("knowledge")
        self.assertEqual(choices.call_args.kwargs["weights"], [4, 1, 2])
        context = generate.call_args.kwargs["learning_history"]
        self.assertIn(context["summary"]["practice_goal"], ("reinforce", "stretch", "explore"))
        # Explicit filters always win over learned weights.
        with (
            patch.object(self.study.store, "due", return_value=None),
            patch.object(self.study.agent, "generate", return_value=seed_cards()[0]) as generate,
        ):
            card = self.study.next_card("knowledge", "rust")
        self.assertEqual(card["topic"], "rust")
        self.assertEqual(
            generate.call_args.kwargs["learning_history"]["summary"]["practice_goal"], "reinforce"
        )

    def test_project_feature_selection_and_prompt_history_stay_within_the_selected_area(self):
        project = Project("queue", path=str(self.root), features=("shutdown", "enqueue"))
        other = Project("other", path="/unrelated")
        self.study.config.projects = [project, other]
        self.history(
            "project", "incorrect", project=project, feature="shutdown", feedback="Shutdown gap"
        )
        self.history(
            "project", "correct", project=project, feature="enqueue", feedback="Enqueue success"
        )
        self.history(
            "project", "incorrect", project=other, feature="shutdown", feedback="Unrelated repo"
        )
        self.history("rust", "incorrect", feedback="Unrelated knowledge")
        context = Context(project.name, "revision", [])
        # Fix the random draw while inspecting the weights actually used by selection.
        with (
            patch.object(self.study.store, "due", return_value=None),
            patch.object(
                self.study.rng, "choices", side_effect=lambda population, **_: [population[0]]
            ) as choices,
            patch("engineer_drill.study.project_root", return_value=self.root),
            patch("engineer_drill.study.collect_context", return_value=context),
            patch.object(self.study.agent, "generate", return_value=seed_cards()[0]) as generate,
        ):
            self.study.next_card("project", project_name="queue")
        self.assertEqual(choices.call_args_list[0].args[0], [project])
        self.assertEqual(choices.call_args_list[1].kwargs["weights"], [4, 1])
        learning = generate.call_args.kwargs["learning_history"]
        self.assertEqual(learning["summary"]["graded"], 3)
        self.assertIn("Shutdown gap", json.dumps(learning))
        self.assertNotIn("Enqueue success", json.dumps(learning))
        self.assertNotIn("Unrelated", json.dumps(learning))

    def test_disabling_adaptation_keeps_history_but_uses_uniform_selection(self):
        self.history("rust", "incorrect")
        self.study.config.adaptive = False
        with (
            patch.object(self.study.store, "due", return_value=None),
            patch.object(self.study.rng, "choices", wraps=self.study.rng.choices) as choices,
            patch.object(self.study.agent, "generate", return_value=seed_cards()[0]) as generate,
        ):
            self.study.next_card("knowledge")
        self.assertIsNone(choices.call_args.kwargs["weights"])
        self.assertIsNone(generate.call_args.kwargs["learning_history"])
        self.assertEqual(self.study.store.stats()["learning"]["graded"], 3)
        self.assertFalse(StudyService(self.study).metadata()["adaptive"])

    def test_agent_adapter_receives_learning_context(self):
        history = {"summary": {"practice_goal": "reinforce"}, "recent_attempts": []}
        agent = Agent(self.study.config)
        with patch.object(agent, "request", return_value=seed_cards()[0]) as request:
            agent.generate("rust", [], learning_history=history)
        self.assertEqual(request.call_args.args[1]["learning_history"], history)

    def test_adaptive_configuration_requires_a_boolean(self):
        path = self.root / "config.toml"
        self.assertTrue(load_config(path).adaptive)
        path.write_text("[study]\nadaptive = false\n")
        self.assertFalse(load_config(path).adaptive)
        for value in ('"false"', "0", "[]"):
            path.write_text(f"[study]\nadaptive = {value}\n")
            with self.assertRaisesRegex(DrillError, "adaptive"):
                load_config(path)


if __name__ == "__main__":
    unittest.main()
