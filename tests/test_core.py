import concurrent.futures
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from engineer_drill.agent import Agent, parse_object
from engineer_drill.command import CommandRunner
from engineer_drill.config import Config, DrillError, Project, load_config, normalize_repo, xdg_path
from engineer_drill.deck import seed_cards
from engineer_drill.projects import (
    Context,
    Excerpt,
    allowed,
    collect_context,
    project_root,
    sync_project,
)
from engineer_drill.store import StalePresentation, Store
from engineer_drill.study import Study


class ConfigTests(unittest.TestCase):
    def test_default_uses_existing_agent(self):
        with tempfile.TemporaryDirectory() as temp:
            config = load_config(Path(temp) / "missing.toml")
        self.assertEqual(config.command[0], "claude")
        self.assertIn("--strict-mcp-config", config.command)
        self.assertEqual(config.project_probability, 0.5)

    def test_relative_path_and_custom_adapter(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.toml"
            path.write_text(
                '[agent]\ncommand=["my-adapter"]\n[[projects]]\nname="test"\npath="src"\n'
            )
            config = load_config(path)
            self.assertEqual(config.projects[0].path, str((Path(temp) / "src").resolve()))
            self.assertEqual(config.command, ["my-adapter"])

    def test_project_config_preserves_default_agent_empty_argument(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.toml"
            path.write_text('[[projects]]\nname="test"\npath="src"\n')
            config = load_config(path)
            index = config.command.index("--tools")
            self.assertEqual(config.command[index + 1], "")

    def test_named_models_default_to_the_first_and_keep_the_command(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.toml"
            path.write_text('[agent.models]\nlocal = "qwen4"\nvenice = "deepseek-v4-pro"\n')
            config = load_config(path)
            self.assertEqual(config.models, {"local": "qwen4", "venice": "deepseek-v4-pro"})
            self.assertEqual(config.default_model, "local")
            self.assertEqual(config.command[0], "claude")

    def test_shipped_example_is_valid(self):
        config = load_config(Path(__file__).resolve().parents[1] / "config.example.toml")
        self.assertEqual(config.command[0], "claude")
        self.assertEqual(config.projects[0].name, "local-project")

    def test_rejects_invalid_configs(self):
        for contents in (
            "[agent]\ncommand=[]",
            "[agent]\ntimeout=0",
            "[agent]\ntimeout=true",
            "[git]\ntimeout=0",
            "[git]\ntimeout=true",
            "[study]\nproject_probability=2",
            "[study]\ntopics=[]",
            "[study]\nmax_context_chars=1",
            '[[projects]]\nname="a"\npath="x"\nrepo="https://github.com/o/r"',
            '[[projects]]\nname="a"\npath="x"\n[[projects]]\nname="a"\npath="y"',
            'projects="nope"',
            '[agent]\ncommand="echo"',
            '[agent.models]\nLocal="qwen4"',
            '[agent.models]\nlocal=""',
            '[agent]\ndefault_model="venice"\n[agent.models]\nlocal="qwen4"',
            '[agent]\nmodel_args="--model"',
            '[transcribe]\nurl="ftp://x"\nmodel="m"',
            '[transcribe]\nurl="http://x/v1/chat/completions"',
            '[transcribe]\nurl="http://x"\nmodel="m"\ntimeout=0',
        ):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "config.toml"
                path.write_text(contents)
                with self.assertRaises(DrillError):
                    load_config(path)

    def test_empty_xdg_variable_uses_home_default(self):
        with patch.dict(os.environ, {"XDG_DATA_HOME": ""}):
            self.assertEqual(xdg_path("data"), Path.home() / ".local/share/engineer-drill")

    def test_remote_urls(self):
        for url in (
            "https://github.com/o/r",
            "https://github.example.com/o/r.git",
            "git@github.example.com:o/r.git",
            "ssh://git@github.com/o/r",
        ):
            self.assertEqual(normalize_repo(url), url)
        for url in (
            "-bad",
            "file:///tmp/repo",
            "https://github.com/o/r/tree/main",
            "https://user:token@github.com/o/r",
            "https://github.com/o/r?token=x",
        ):
            with self.subTest(url=url), self.assertRaises(DrillError):
                normalize_repo(url)


class ContextTests(unittest.TestCase):
    def test_source_line_numbers_follow_newlines_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "main.c").write_text("a\fb\nc\u2028d\n")
            context = collect_context(root, Project("test", path=temp), random.Random(0), 3000)
            self.assertIn("2: c\u2028d", context.excerpts[0].content)
            self.assertEqual(context.excerpts[0].end_line, 2)

    def test_invalid_filename_does_not_prevent_reading_valid_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            subprocess.run(["git", "init", "-q", temp], check=True)
            try:
                fd = os.open(os.fsencode(root) + b"/caf\xe9.rs", os.O_CREAT | os.O_WRONLY, 0o600)
            except OSError:
                if sys.platform == "darwin":
                    self.skipTest("This macOS filesystem rejects non-UTF-8 filenames")
                raise
            os.close(fd)
            (root / "main.rs").write_text("fn main() {}")
            context = collect_context(root, Project("test", path=temp), random.Random(0), 3000)
            self.assertEqual([e.path for e in context.excerpts], ["main.rs"])

    def test_fifo_is_skipped_without_blocking_source_reads(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            os.mkfifo(root / "pipe.rs")
            (root / "main.rs").write_text("fn main() {}")
            script = 'from pathlib import Path; import random,sys; from engineer_drill.config import Project; from engineer_drill.projects import collect_context; p=Path(sys.argv[1]); print(collect_context(p,Project("test",path=str(p)),random.Random(0),3000).excerpts[0].path)'
            result = subprocess.run(
                [sys.executable, "-c", script, temp],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            self.assertEqual(result.stdout.strip(), "main.rs")

    def test_token_source_files_remain_eligible(self):
        for name in ("token.rs", "tokenizer.cpp", "token_bucket.rs"):
            self.assertTrue(allowed(Path(name), ()), name)
        self.assertFalse(allowed(Path("access_token.json"), ()))

    def test_clone_uses_configurable_timeout(self):
        with tempfile.TemporaryDirectory() as temp:

            def clone(args, **_kwargs):
                Path(args[-1]).mkdir()
                return ""

            with patch("engineer_drill.projects.git", side_effect=clone) as run:
                project_root(
                    Project("test", repo="https://github.com/o/r"), Path(temp), timeout=1500
                )
            self.assertEqual(run.call_args.kwargs["timeout"], 1500)

    def test_bounds_excludes_and_symlinks(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as outside:
            root = Path(temp)
            (root / "main.rs").write_text("\n".join(f"fn worker_{i}() {{}}" for i in range(500)))
            (root / "secrets.yaml").write_text("a: secret")
            (root / ".env").write_text("SECRET=example")
            (root / "inline.py").write_text('key="ghp_abcdefghijklmnopqrstuvwxyz1234567890"')
            (root / "private").mkdir()
            (root / "private" / "logic.rs").write_text("fn private() {}")
            (Path(outside) / "escape.rs").write_text("fn secret() {}")
            (root / "escape.rs").symlink_to(Path(outside) / "escape.rs")
            project = Project("test", path=temp, exclude=("private/*",))
            context = collect_context(root, project, random.Random(0), 3000, "worker")
            self.assertEqual([e.path for e in context.excerpts], ["main.rs"])
            excerpt = context.excerpts[0]
            self.assertLessEqual(len(excerpt.content), 3000)
            self.assertEqual(
                len(excerpt.content.splitlines()), excerpt.end_line - excerpt.start_line + 1
            )
            self.assertTrue(excerpt.content.startswith(f"{excerpt.start_line}: "))

    def test_gitignore_respected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            subprocess.run(["git", "init", "-q", temp], check=True)
            (root / ".gitignore").write_text("ignored.rs\n")
            (root / "ignored.rs").write_text("fn ignored() {}")
            (root / "main.rs").write_text("fn main() {}")
            context = collect_context(root, Project("test", path=temp), random.Random(1), 3000)
            self.assertEqual([e.path for e in context.excerpts], ["main.rs"])

    def test_empty_project_gives_actionable_error(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            self.assertRaisesRegex(DrillError, "No readable source"),
        ):
            collect_context(Path(temp), Project("test", path=temp), random.Random(), 3000)

    def test_failed_clone_does_not_poison_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp)
            with patch("engineer_drill.projects.git", side_effect=DrillError("auth failed")):
                with self.assertRaisesRegex(DrillError, "auth failed"):
                    project_root(Project("test", repo="https://github.com/o/r"), cache)
            self.assertEqual(list(cache.iterdir()), [])

    def test_git_failure_does_not_bypass_ignore_rules(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".git").mkdir()
            (root / "ignored.rs").write_text("fn ignored() {}")
            with patch("engineer_drill.projects.git", side_effect=DrillError("Git unavailable")):
                with self.assertRaisesRegex(DrillError, "Git unavailable"):
                    collect_context(root, Project("test", path=temp), random.Random(), 3000)

    def test_local_sync_never_changes_checkout(self):
        with patch("engineer_drill.projects.git") as git:
            sync_project(Project("local", path="/some/project"), Path("/cache"))
            git.assert_not_called()


class AgentTests(unittest.TestCase):
    def test_invalid_output_encoding_is_a_recoverable_agent_error(self):
        agent = Agent(
            Config(
                command=[sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes([255]))"]
            )
        )
        with self.assertRaisesRegex(DrillError, "invalid JSON"):
            agent.request("test", {})

    def setUp(self):
        self.agent = Agent(Config())
        self.payload = {
            "question": "Why?",
            "answer": "Because.",
            "hints": ["Think."],
            "references": [],
        }
        self.context = Context("project", "abc", [Excerpt("main.rs", 10, 20, "10: fn main() {}")])

    def sent_prompt(self, call, response: dict) -> str:
        result = subprocess.CompletedProcess([], 0, json.dumps(response), "")
        with patch.object(self.agent.runner, "run", return_value=result) as run:
            call()
        return run.call_args.kwargs["input"]

    def test_prompts_ask_for_concise_plain_answers_without_trivia(self):
        prompt = self.sent_prompt(lambda: self.agent.generate("rust", []), self.payload)
        self.assertIn("teach the idea, not the trivia", prompt)
        self.assertIn("roughly 80-150 words", prompt)
        self.assertIn("only when the answer depends on it", prompt)
        self.assertIsNone(re.search(r"\bE\d{4}\b", prompt))

    def test_grading_does_not_penalise_omitted_trivia(self):
        review = {
            "verdict": "correct",
            "feedback": "Good.",
            "suggested_rating": "good",
            "follow_up": "Why?",
        }
        prompt = self.sent_prompt(
            lambda: self.agent.assess({"question": "q", "answer": "a"}, "mine"), review
        )
        self.assertIn("never mark an answer down for omitting error", prompt)

    def test_follow_up_answers_are_short_unless_depth_is_requested(self):
        prompt = self.sent_prompt(
            lambda: self.agent.answer_follow_up({"question": "q"}, "", "", [], "why?"),
            {"answer": "Because."},
        )
        self.assertIn("Go deeper only if the learner asks", prompt)

    def test_accepts_fenced_json(self):
        self.assertEqual(parse_object('```json\n{"question":"hi"}\n```'), {"question": "hi"})
        for data in ("not json", "[]", "null"):
            with self.assertRaises(DrillError):
                parse_object(data)

    def test_validates_project_citations(self):
        for refs in (
            [],
            [{"path": "fake.rs", "start_line": 10, "end_line": 12}],
            [{"path": "main.rs", "start_line": 1, "end_line": 12}],
            [{"path": "main.rs", "start_line": 10, "end_line": 21}],
            [{"path": "main.rs", "start_line": True, "end_line": 12}],
        ):
            with patch.object(
                self.agent, "request", return_value={**self.payload, "references": refs}
            ):
                with self.subTest(refs=refs), self.assertRaises(DrillError):
                    self.agent.generate("rust", [], self.context)
        refs = [{"path": "main.rs", "start_line": 10, "end_line": 12}]
        with patch.object(self.agent, "request", return_value={**self.payload, "references": refs}):
            self.assertEqual(self.agent.generate("rust", [], self.context)["references"], refs)

    def test_validates_schema_and_knowledge_references(self):
        for changes in ({"answer": ""}, {"hints": "no"}, {"references": ["fake"]}, {"question": 1}):
            with patch.object(self.agent, "request", return_value={**self.payload, **changes}):
                with self.subTest(changes=changes), self.assertRaises(DrillError):
                    self.agent.generate("rust", [])

    def test_command_adapter_receives_stdin_and_neutral_cwd(self):
        cfg = Config(
            command=[
                sys.executable,
                "-c",
                "import sys,json,os; p=sys.stdin.read(); "
                "print(json.dumps({'has_schema': 'Schema:' in p, 'cwd': os.getcwd()}))",
            ]
        )
        result = Agent(cfg).request("Schema: {}", {})
        self.assertTrue(result["has_schema"])
        self.assertIn("engineer-drill-agent-", result["cwd"])
        self.assertFalse(Path(result["cwd"]).exists())

    def test_failed_and_timed_out_command(self):
        for problem in (FileNotFoundError(), subprocess.TimeoutExpired("agent", 1)):
            with patch.object(self.agent.runner, "run", side_effect=problem):
                with self.assertRaises(DrillError):
                    self.agent.request("", {})
        with patch(
            "engineer_drill.command.CommandRunner.run",
            return_value=subprocess.CompletedProcess([], 1, "", "login required"),
        ):
            with self.assertRaisesRegex(DrillError, "login required"):
                self.agent.request("", {})

    def test_agent_failure_logs_exclude_prompts_credentials_and_adapter_output(self):
        self.agent.config.command = ["adapter", "--token", "private-command-token"]
        failure = subprocess.CompletedProcess(
            [], 7, "private-adapter-output", "private-adapter-error"
        )
        with self.assertLogs("engineer_drill.agent", level="INFO") as capture:
            with patch.object(self.agent.runner, "run", return_value=failure):
                with self.assertRaises(DrillError):
                    self.agent.request("private-prompt", {"answer": "private-answer"})
        logs = "\n".join(capture.output)
        self.assertIn("agent_call_started", logs)
        self.assertIn("agent_call_failed reason=nonzero_exit exit_code=7 duration_ms=", logs)
        for secret in (
            "private-command-token",
            "private-adapter-output",
            "private-adapter-error",
            "private-prompt",
            "private-answer",
        ):
            self.assertNotIn(secret, logs)

    def test_assessment_contract(self):
        value = {
            "verdict": "partial",
            "feedback": "Good start",
            "suggested_rating": "hard",
            "follow_up": "Why?",
        }
        with patch.object(self.agent, "request", return_value=value):
            self.assertEqual(self.agent.assess(self.payload, "answer"), value)
        with patch.object(
            self.agent, "request", return_value={**value, "suggested_rating": "excellent"}
        ):
            with self.assertRaises(DrillError):
                self.agent.assess(self.payload, "answer")
        with patch.object(self.agent, "request", return_value={**value, "verdict": "maybe"}):
            with self.assertRaises(DrillError):
                self.agent.assess(self.payload, "answer")
        with patch.object(
            self.agent, "request", return_value={k: v for k, v in value.items() if k != "verdict"}
        ):
            self.assertEqual(self.agent.assess(self.payload, "answer")["verdict"], "partial")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "study.sqlite3")
        self.addCleanup(self.store.close)

    def test_rating_intervals_and_persistence(self):
        card = self.store.add(seed_cards()[0])
        before = time.time()
        due = self.store.rate(card["id"], "again", "my answer", "feedback")
        self.assertAlmostEqual(due - before, 600, delta=2)
        due = self.store.rate(card["id"], "good", "better answer", "")
        self.assertAlmostEqual(due - time.time(), 2 * 86400, delta=2)
        due = self.store.rate(card["id"], "easy", "complete answer", "")
        self.assertAlmostEqual(due - time.time(), 6.4 * 86400, delta=2)
        stats = self.store.stats()
        self.assertEqual((stats["reviews"], stats["due"]), (3, 0))
        self.assertEqual(stats["topics"][0]["solid"], 2)
        self.assertEqual(
            self.store.db.execute("SELECT answer FROM reviews ORDER BY id LIMIT 1").fetchone()[0],
            "my answer",
        )

    def test_legacy_history_migrates_without_replaying_completed_ratings(self):
        card = self.store.add(seed_cards()[0])
        completed = self.store.present(card["id"])
        self.store.save_submission(completed, "A saved answer.", "Saved feedback.")
        scheduled = self.store.review(completed, "good")
        pending = self.store.present(card["id"])
        self.store.save_submission(pending, "An older draft.")
        self.store.db.executescript("""
            ALTER TABLE presentations RENAME TO newer_presentations;
            CREATE TABLE presentations (
                id TEXT PRIMARY KEY,
                card_id INTEGER NOT NULL REFERENCES cards(id),
                created REAL NOT NULL,
                revealed INTEGER NOT NULL DEFAULT 0,
                answer TEXT NOT NULL DEFAULT '',
                feedback TEXT NOT NULL DEFAULT '',
                rating TEXT,
                due REAL
            );
            INSERT INTO presentations
            SELECT id, card_id, created, revealed, answer, feedback, rating, due
            FROM newer_presentations;
            DROP TABLE newer_presentations;
            PRAGMA user_version = 0;
        """)
        migrated = Store(Path(self.temp.name) / "study.sqlite3")
        try:
            self.assertEqual(migrated.review(completed, "good"), scheduled)
            self.assertEqual(migrated.presentation(completed)["feedback"], "Saved feedback.")
            with self.assertRaises(StalePresentation):
                migrated.review(pending, "again")
            self.assertEqual(migrated.stats()["reviews"], 1)
            fresh = migrated.present(card["id"])
            migrated.save_submission(fresh, "A new answer.")
            migrated.review(fresh, "good")
            self.assertEqual(migrated.stats()["reviews"], 2)
        finally:
            migrated.close()

    def test_rollback_can_insert_an_unversioned_presentation(self):
        card = self.store.add(seed_cards()[0])
        with self.store.db:
            # Earlier app generations don't supply the new schedule version.
            self.store.db.execute(
                "INSERT INTO presentations(id, card_id, created, revealed) VALUES(?,?,?,1)",
                ("from-older-generation", card["id"], time.time()),
            )
        with self.assertRaises(StalePresentation):
            self.store.review("from-older-generation", "good")
        self.assertEqual(self.store.stats()["reviews"], 0)

    def test_due_filters_mode_topic_project_and_current_card(self):
        card = self.store.add({**seed_cards()[0], "kind": "project", "project": "p:/src/p"})
        args = dict(mode="mixed", topic="all", projects={"p:/src/p"}, rng=random.Random(0))
        self.assertEqual(self.store.due(**args)["id"], card["id"])
        for changes in (
            {"mode": "knowledge"},
            {"topic": "rust"},
            {"projects": set()},
            {"exclude": card["id"]},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(self.store.due(**{**args, **changes}))

    def test_invalid_rating_does_not_write_review(self):
        card = self.store.add(seed_cards()[0])
        with self.assertRaises(ValueError):
            self.store.rate(card["id"], "perfect", "", "")
        self.assertEqual(self.store.stats()["reviews"], 0)


class CommandTests(unittest.TestCase):
    def test_cancellation_stops_running_command_and_prevents_new_work(self):
        runner = CommandRunner()
        ready = threading.Event()
        popen = subprocess.Popen

        def started(*args, **kwargs):
            process = popen(*args, **kwargs)
            ready.set()
            return process

        with concurrent.futures.ThreadPoolExecutor() as pool:
            with patch("engineer_drill.command.subprocess.Popen", side_effect=started):
                future = pool.submit(
                    runner.run, [sys.executable, "-c", "import time; time.sleep(30)"]
                )
                self.assertTrue(ready.wait(timeout=20))
                runner.cancel()
                with self.assertRaisesRegex(DrillError, "Session closed"):
                    future.result(timeout=20)
        with self.assertRaisesRegex(DrillError, "Session closed"):
            runner.run([sys.executable, "-c", "print('should not start')"])

    def test_timeout_reaps_command(self):
        runner = CommandRunner()
        with self.assertRaises(subprocess.TimeoutExpired):
            runner.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.05)


class StudyTests(unittest.TestCase):
    def test_exhausted_demo_uses_all_topics_and_excludes_current_card(self):
        study = self.study(demo=True)
        for row in study.store.db.execute("SELECT id FROM cards").fetchall():
            study.store.rate(row[0], "good", "", "")
        previous, topics = None, set()
        for _ in range(100):
            card = study.next_card(exclude=previous)
            self.assertNotEqual(card["id"], previous)
            previous = card["id"]
            topics.add(card["topic"])
        self.assertEqual(topics, {c["topic"] for c in seed_cards()})
        self.assertEqual(study.store.stats()["cards"], 18)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Config(
            data_dir=Path(self.temp.name), cache_dir=Path(self.temp.name) / "cache"
        )

    def study(self, demo=False):
        study = Study(self.config, demo=demo, rng=random.Random(5))
        self.addCleanup(study.store.close)
        return study

    def test_mixed_without_projects_uses_knowledge(self):
        study = self.study()
        with patch.object(study.agent, "generate", return_value=seed_cards()[0]) as generate:
            card = study.next_card()
        self.assertEqual(card["kind"], "knowledge")
        self.assertIsNone(generate.call_args.args[2])

    def test_due_review_precedes_generation(self):
        study = self.study()
        card = study.store.add(seed_cards()[0])
        with patch.object(study.agent, "generate") as generate:
            self.assertEqual(study.next_card()["id"], card["id"])
            generate.assert_not_called()

    def test_project_generation_passes_feature_and_snapshot(self):
        (Path(self.temp.name) / "main.rs").write_text("fn main() {}")
        self.config.projects = [Project("example", path=self.temp.name, features=("startup",))]
        study = self.study()
        with patch.object(study.agent, "generate", return_value=seed_cards()[0]) as generate:
            card = study.next_card(mode="project")
        self.assertEqual(generate.call_args.args[3], "startup")
        self.assertEqual(card["kind"], "project")
        self.assertEqual(card["topic"], "project")
        self.assertEqual(card["context"]["excerpts"][0]["path"], "main.rs")

    def test_demo_is_separate_and_never_calls_agent(self):
        study = self.study(demo=True)
        with patch.object(study.agent, "generate") as generate:
            card = study.next_card(topic="rust")
            self.assertEqual(card["topic"], "rust")
            generate.assert_not_called()
        self.assertFalse((self.config.data_dir / "study.sqlite3").exists())
        with self.assertRaises(DrillError):
            study.next_card(mode="project")

    def test_project_mode_needs_projects(self):
        with self.assertRaisesRegex(DrillError, "No projects configured"):
            self.study().next_card(mode="project")

    def test_project_to_feedback_through_real_command_adapter(self):
        (Path(self.temp.name) / "main.rs").write_text("fn main() {}")
        self.config.projects = [Project("test", path=self.temp.name)]
        script = """
import json,sys
data = json.loads(sys.stdin.read().split("INPUT DATA:\\n", 1)[1])
if "learner_answer" in data:
    result = {"feedback": "Explain startup.", "suggested_rating": "good", "follow_up": "What runs first?"}
else:
    excerpt = data["context"]["excerpts"][0]
    result = {"question": "What does main do?", "answer": "It returns immediately.", "hints": [],
              "references": [{k: excerpt[k] for k in ("path", "start_line", "end_line")}]}
print(json.dumps(result))
"""
        self.config.command = [sys.executable, "-c", script]
        study = self.study()
        card = study.next_card(mode="project", topic="rust")
        self.assertEqual(card["references"][0]["path"], "main.rs")
        feedback = study.agent.assess(card, "It returns.")
        study.store.rate(card["id"], "good", "It returns.", json.dumps(feedback))
        with closing(Store(self.config.data_dir / "study.sqlite3")) as reopened:
            self.assertEqual(reopened.stats()["reviews"], 1)


if __name__ == "__main__":
    unittest.main()
