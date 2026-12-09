from __future__ import annotations

import json
import random
import sqlite3
import time
import uuid
from pathlib import Path

from .learning import VERDICTS, LearningProfile, feedback_object

RATINGS = ("again", "hard", "good", "easy")


class StalePresentation(ValueError):
    pass


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # The TUI serializes work; slow generation runs on a worker thread.
        self.db = sqlite3.connect(path, timeout=10, check_same_thread=False)
        path.chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS cards (
                id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                topic TEXT NOT NULL,
                project TEXT NOT NULL,
                payload TEXT NOT NULL,
                due REAL NOT NULL,
                interval REAL NOT NULL DEFAULT 0,
                reviews INTEGER NOT NULL DEFAULT 0,
                created REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS cards_due ON cards(due);
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY,
                card_id INTEGER NOT NULL REFERENCES cards(id),
                at REAL NOT NULL,
                rating TEXT NOT NULL,
                answer TEXT NOT NULL,
                feedback TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS presentations (
                id TEXT PRIMARY KEY,
                card_id INTEGER NOT NULL REFERENCES cards(id),
                card_reviews INTEGER NOT NULL DEFAULT -1,
                created REAL NOT NULL,
                revealed INTEGER NOT NULL DEFAULT 0,
                answer TEXT NOT NULL DEFAULT '',
                feedback TEXT NOT NULL DEFAULT '',
                rating TEXT,
                due REAL
            );
            CREATE TABLE IF NOT EXISTS assessments (
                id INTEGER PRIMARY KEY,
                presentation_id TEXT,
                card_id INTEGER NOT NULL REFERENCES cards(id),
                at REAL NOT NULL,
                answer TEXT NOT NULL,
                payload TEXT NOT NULL,
                imported INTEGER NOT NULL DEFAULT 0,
                legacy_review_id INTEGER UNIQUE
            );
            CREATE INDEX IF NOT EXISTS assessments_presentation ON assessments(presentation_id);
            CREATE TABLE IF NOT EXISTS follow_ups (
                id INTEGER PRIMARY KEY,
                card_id INTEGER NOT NULL REFERENCES cards(id),
                presentation_id TEXT,
                at REAL NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS follow_ups_card ON follow_ups(card_id);
        """)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("PRAGMA user_version").fetchone()[0] < 1:
                columns = {
                    row["name"] for row in self.db.execute("PRAGMA table_info(presentations)")
                }
                if "card_reviews" not in columns:
                    # Legacy pending presentations have no trustworthy schedule
                    # version. Keep their history, but require a fresh question
                    # before rating. Completed ratings remain safe to replay.
                    self.db.execute(
                        "ALTER TABLE presentations ADD COLUMN card_reviews INTEGER NOT NULL DEFAULT -1"
                    )
                self.db.execute("PRAGMA user_version = 1")
            if self.db.execute("PRAGMA user_version").fetchone()[0] < 2:
                self.db.execute("PRAGMA user_version = 2")
            # Reconcile on startup too: an older binary may have added reviews
            # after a rollback. Existing assessments remain the authoritative log.
            self._import_assessments()

    def _import_assessments(self) -> None:
        imported_presentations = {
            row[0]
            for row in self.db.execute(
                "SELECT DISTINCT presentation_id FROM assessments WHERE presentation_id IS NOT NULL"
            )
        }
        for row in self.db.execute("SELECT * FROM reviews ORDER BY at, id").fetchall():
            payload = feedback_object(row["feedback"])
            if not payload:
                continue
            presentation_id = payload.get("id")
            if (
                not isinstance(presentation_id, str)
                or not self.db.execute(
                    "SELECT 1 FROM presentations WHERE id = ? AND card_id = ?",
                    (presentation_id, row["card_id"]),
                ).fetchone()
            ):
                presentation_id = None
            if presentation_id in imported_presentations:
                continue
            self.db.execute(
                "INSERT OR IGNORE INTO assessments "
                "(presentation_id,card_id,at,answer,payload,imported,legacy_review_id) "
                "VALUES(?,?,?,?,?,1,?)",
                (
                    presentation_id,
                    row["card_id"],
                    row["at"],
                    row["answer"],
                    row["feedback"],
                    row["id"],
                ),
            )
            if presentation_id:
                imported_presentations.add(presentation_id)
        for row in self.db.execute("SELECT * FROM presentations WHERE feedback != ''").fetchall():
            if row["id"] in imported_presentations or not feedback_object(row["feedback"]):
                continue
            self.db.execute(
                "INSERT INTO assessments(presentation_id,card_id,at,answer,payload,imported) "
                "VALUES(?,?,?,?,?,1)",
                (row["id"], row["card_id"], row["created"], row["answer"], row["feedback"]),
            )

    def close(self) -> None:
        self.db.close()

    @staticmethod
    def decode(row: sqlite3.Row) -> dict:
        return {
            **json.loads(row["payload"]),
            "id": row["id"],
            "kind": row["kind"],
            "topic": row["topic"],
            "project": row["project"],
        }

    def add(self, card: dict) -> dict:
        now = time.time()
        with self.db:
            cursor = self.db.execute(
                "INSERT INTO cards(kind, topic, project, payload, due, created) VALUES(?,?,?,?,?,?)",
                (card["kind"], card["topic"], card.get("project", ""), json.dumps(card), now, now),
            )
        return {**card, "id": cursor.lastrowid}

    def get(self, card_id: int) -> dict:
        row = self.db.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if row is None:
            raise KeyError(card_id)
        return self.decode(row)

    def present(self, card_id: int) -> str:
        presentation_id = str(uuid.uuid4())
        with self.db:
            cursor = self.db.execute(
                "INSERT INTO presentations(id, card_id, created, card_reviews) "
                "SELECT ?, id, ?, reviews FROM cards WHERE id = ?",
                (presentation_id, time.time(), card_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(card_id)
        return presentation_id

    def presentation(self, presentation_id: str) -> dict:
        row = self.db.execute(
            "SELECT * FROM presentations WHERE id = ?",
            (presentation_id,),
        ).fetchone()
        if row is None:
            raise KeyError(presentation_id)
        return dict(row)

    def history(self, limit: int = 30) -> dict:
        # Newest presentation per card. A presentation rated on a card that has
        # since been reviewed again can no longer be rated, so it is not in progress.
        def listing(condition: str) -> list[dict]:
            rows = self.db.execute(
                "SELECT * FROM (SELECT p.id, p.card_id, p.created, p.revealed, p.rating, p.due,"
                " c.topic, c.payload, ROW_NUMBER() OVER ("
                "  PARTITION BY p.card_id ORDER BY p.created DESC) AS recency"
                " FROM presentations p JOIN cards c ON c.id = p.card_id"
                f" WHERE {condition}) WHERE recency = 1 ORDER BY created DESC LIMIT ?",
                (limit,),
            )
            return [
                {
                    "id": r["id"],
                    "card_id": r["card_id"],
                    "topic": r["topic"],
                    "question": json.loads(r["payload"])["question"][:200],
                    "opened": r["created"],
                    "revealed": bool(r["revealed"]),
                    **({"rating": r["rating"], "due": r["due"]} if r["rating"] else {}),
                }
                for r in rows
            ]

        return {
            "in_progress": listing("p.rating IS NULL AND p.card_reviews = c.reviews"),
            "finished": listing("p.rating IS NOT NULL"),
        }

    def save_submission(self, presentation_id: str, answer: str, feedback: str = "") -> None:
        with self.db:
            self.db.execute(
                "UPDATE presentations SET revealed = 1, answer = ?, feedback = ? WHERE id = ?",
                (answer, feedback, presentation_id),
            )

    def add_follow_up(self, presentation_id: str, card_id: int, question: str, answer: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO follow_ups(card_id,presentation_id,at,question,answer) VALUES(?,?,?,?,?)",
                (card_id, presentation_id, time.time(), question, answer),
            )

    def follow_ups(self, card_id: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT question, answer, at FROM follow_ups WHERE card_id = ? ORDER BY id",
            (card_id,),
        )
        return [dict(row) for row in rows]

    def record_assessment(self, presentation_id: str, answer: str, result: dict) -> None:
        # Preserve every actual answer/assessment, including retries and answers
        # never given a manual rating. The presentation keeps the latest view.
        payload = json.dumps({**result, "id": presentation_id})
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            presentation = self.presentation(presentation_id)
            if presentation["rating"] is not None:
                raise ValueError("This question presentation has already been rated")
            self.db.execute(
                "INSERT INTO assessments(presentation_id,card_id,at,answer,payload) VALUES(?,?,?,?,?)",
                (presentation_id, presentation["card_id"], time.time(), answer, payload),
            )
            self.db.execute(
                "UPDATE presentations SET revealed=1, answer=?, feedback=? WHERE id=?",
                (answer, payload, presentation_id),
            )

    def review(self, presentation_id: str, rating: str, answer: str | None = None) -> dict:
        # A retried HTTP request must not count as a second review. The schedule
        # update and presentation marker commit together, including after restart.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            presentation = self.presentation(presentation_id)
            if presentation["rating"] is not None:
                if presentation["rating"] != rating:
                    raise ValueError("This question presentation has already been rated")
                return {"rating": rating, "due": presentation["due"]}
            current = self.db.execute(
                "SELECT reviews FROM cards WHERE id = ?", (presentation["card_id"],)
            ).fetchone()
            if current is None or current["reviews"] != presentation["card_reviews"]:
                raise StalePresentation("This card has a newer review; request another question")
            if not presentation["revealed"]:
                raise ValueError("Submit an answer or reveal the model answer before rating")
            submitted = presentation["answer"] if answer is None else answer
            feedback = presentation["feedback"] if submitted == presentation["answer"] else ""
            due = self._rate(presentation["card_id"], rating, submitted, feedback)
            self.db.execute(
                "UPDATE presentations SET rating = ?, due = ? WHERE id = ?",
                (rating, due, presentation_id),
            )
            return {"rating": rating, "due": due}

    def due(
        self,
        *,
        mode: str,
        topic: str,
        projects: set[str],
        rng: random.Random,
        exclude: int | None = None,
    ) -> dict | None:
        rows = self.db.execute("SELECT * FROM cards WHERE due <= ? ORDER BY due", (time.time(),))
        eligible = []
        for row in rows:
            if row["id"] == exclude or (mode != "mixed" and row["kind"] != mode):
                continue
            if topic != "all" and row["topic"] != topic:
                continue
            if row["kind"] == "project" and row["project"] not in projects:
                continue
            eligible.append(row)
            if len(eligible) >= 30:
                break
        return self.decode(rng.choice(eligible)) if eligible else None

    def recent(
        self, *, kind: str | None = None, topic: str | None = None, project: str | None = None
    ) -> list[str]:
        filters = {
            key: value
            for key, value in {"kind": kind, "topic": topic, "project": project}.items()
            if value is not None
        }
        where = " WHERE " + " AND ".join(f"{key} = ?" for key in filters) if filters else ""
        return [
            json.loads(r[0])["question"][:1000]
            for r in self.db.execute(
                "SELECT payload FROM cards" + where + " ORDER BY created DESC LIMIT 12",
                tuple(filters.values()),
            )
        ]

    def rate(self, card_id: int, rating: str, answer: str, feedback: str) -> float:
        with self.db:
            return self._rate(card_id, rating, answer, feedback)

    def _rate(self, card_id: int, rating: str, answer: str, feedback: str) -> float:
        if rating not in RATINGS:
            raise ValueError(f"Unknown rating: {rating}")
        row = self.db.execute("SELECT interval FROM cards WHERE id = ?", (card_id,)).fetchone()
        if row is None:
            raise ValueError("Card no longer exists")
        old = row[0]
        # Intervals in days. A failed recall gets a short relearning step.
        interval = {
            "again": 10 / 1440,
            "hard": max(1, old * 1.2),
            "good": max(2, old * 2.3),
            "easy": max(4, old * 3.2),
        }[rating]
        interval = min(interval, 365)
        now = time.time()
        due = now + interval * 86400
        self.db.execute(
            "UPDATE cards SET due = ?, interval = ?, reviews = reviews + 1 WHERE id = ?",
            (due, interval, card_id),
        )
        self.db.execute(
            "INSERT INTO reviews(card_id, at, rating, answer, feedback) VALUES(?,?,?,?,?)",
            (card_id, now, rating, answer, feedback),
        )
        return due

    def stats(self) -> dict:
        total, due = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(due <= ?), 0) FROM cards", (time.time(),)
        ).fetchone()
        reviews = self.db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
        return {"cards": total, "due": due, "reviews": reviews, **self.learning_profile().report()}

    def learning_profile(self) -> LearningProfile:
        metadata = {}
        for row in self.db.execute("SELECT id,kind,topic,project,payload FROM cards"):
            payload = json.loads(row["payload"])
            context = payload.get("context") or {}
            metadata[row["id"]] = {
                "kind": row["kind"],
                "topic": row["topic"],
                "project": row["project"],
                "project_name": context.get("project", row["project"].partition(":")[0]),
                "feature": payload.get("feature", ""),
                "question": payload["question"][:500],
            }
        attempts = []
        for row in self.db.execute("SELECT * FROM assessments ORDER BY at,id"):
            payload = feedback_object(row["payload"])
            verdict = payload.get("verdict")
            if verdict not in VERDICTS or payload.get("graded") is False:
                verdict = None
            attempts.append(
                {
                    **metadata[row["card_id"]],
                    "id": row["id"],
                    "card_id": row["card_id"],
                    "presentation_id": row["presentation_id"],
                    "at": row["at"],
                    "verdict": verdict,
                    "feedback": str(payload.get("feedback", ""))[:2000],
                    "follow_up": str(payload.get("follow_up", ""))[:500],
                    "imported": bool(row["imported"]),
                }
            )
        reviews = [
            {**metadata[row["card_id"]], **dict(row)}
            for row in self.db.execute("SELECT card_id,at,rating FROM reviews ORDER BY at,id")
        ]
        return LearningProfile(attempts, reviews)
