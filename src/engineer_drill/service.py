from __future__ import annotations

import json
import threading

from .config import TOPICS, DrillError
from .projects import GIT_LOCAL_TIMEOUT
from .store import RATINGS, StalePresentation
from .study import Study
from .transcribe import decode_png, transcribe


class ServiceError(DrillError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


def fields(data: dict, allowed: set[str]) -> None:
    if data.keys() - allowed:
        raise ServiceError(
            400, "invalid_request", "Unknown fields: " + ", ".join(sorted(data.keys() - allowed))
        )


def answer_text(value: object, *, required: bool = True) -> str:
    if not isinstance(value, str) or len(value) > 20000 or (required and not value.strip()):
        raise ServiceError(
            400,
            "invalid_answer",
            "answer must be a nonempty string of at most 20000 characters"
            if required
            else "answer must be a string of at most 20000 characters",
        )
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise ServiceError(400, "invalid_answer", "answer must contain valid Unicode text") from exc
    return value.strip()


def feedback_text(stored: str) -> str:
    # Presentations keep either the assessment JSON payload or plain feedback text.
    try:
        payload = json.loads(stored)
    except ValueError:
        return stored
    return payload.get("feedback", "") if isinstance(payload, dict) else stored


class StudyService:
    """The sole owner of study operations for HTTP clients, including the TUI."""

    def __init__(self, study: Study):
        self.study = study
        # A SQLite connection and the backend runner belong to one serialized
        # operation. Other clients get a retryable response instead of queuing
        # additional expensive model calls or sharing a transaction.
        self.lock = threading.Lock()

    def metadata(self) -> dict:
        cfg = self.study.config
        topics = list(dict.fromkeys([*cfg.topics, *(TOPICS if self.study.demo else ())]))
        if cfg.projects and not self.study.demo and "project" not in topics:
            topics.append("project")
        return {
            "api_version": 1,
            "demo": self.study.demo,
            "adaptive": cfg.adaptive,
            "topics": topics,
            "projects": [p.name for p in cfg.projects],
            "models": list(cfg.models),
            "default_model": cfg.default_model,
            "request_timeout": cfg.timeout + cfg.git_timeout + 2 * GIT_LOCAL_TIMEOUT + 30,
        }

    def dispatch(self, method: str, path: str, data: dict) -> dict:
        if method == "GET" and path == "/health":
            return {"status": "ok", "api_version": 1}
        if method == "GET" and path == "/v1/settings":
            return self.metadata()
        if not self.lock.acquire(blocking=False):
            raise ServiceError(503, "busy", "Another study operation is running; retry shortly")
        try:
            data = dict(data)
            self.study.agent.model = self._model(data.pop("model", None))
            if method == "GET" and path == "/v1/stats":
                return self.study.store.stats()
            if method == "GET" and path == "/v1/history":
                return self.study.store.history()
            if method == "POST" and path == "/v1/questions":
                return self.next_question(data)
            parts = path.strip("/").split("/")
            if len(parts) not in (3, 4) or parts[:2] != ["v1", "questions"]:
                raise ServiceError(404, "not_found", "Unknown endpoint")
            presentation = self._presentation(parts[2])
            card = self.study.store.get(presentation["card_id"])
            if method == "GET" and len(parts) == 3:
                return {
                    **self.public_question(card, presentation["id"]),
                    **self.attempt(presentation, card),
                }
            if method == "POST" and len(parts) == 4:
                if parts[3] == "answers":
                    return self.submit_answer(presentation, card, data)
                if parts[3] == "reveal":
                    fields(data, {"answer"})
                    answer = answer_text(data.get("answer", presentation["answer"]), required=False)
                    # Re-revealing should preserve feedback for the same answer.
                    feedback = (
                        presentation["feedback"] if answer == presentation["answer"].strip() else ""
                    )
                    if presentation["rating"] is None:
                        self.study.store.save_submission(presentation["id"], answer, feedback)
                    return {
                        "id": presentation["id"],
                        "model_answer": card["answer"],
                        "follow_ups": self.study.store.follow_ups(card["id"]),
                    }
                if parts[3] == "follow-ups":
                    return self.ask_follow_up(presentation, card, data)
                if parts[3] == "transcribe":
                    return self.transcribe(presentation, card, data)
                if parts[3] == "reviews":
                    fields(data, {"rating", "answer"})
                    if data.get("rating") not in RATINGS:
                        raise ServiceError(
                            400, "invalid_rating", "rating must be again, hard, good, or easy"
                        )
                    answer = (
                        answer_text(data["answer"], required=False) if "answer" in data else None
                    )
                    try:
                        return {
                            "id": presentation["id"],
                            **self.study.store.review(presentation["id"], data["rating"], answer),
                        }
                    except StalePresentation as exc:
                        raise ServiceError(409, "stale_presentation", str(exc)) from exc
                    except ValueError as exc:
                        raise ServiceError(409, "review_conflict", str(exc)) from exc
            raise ServiceError(404, "not_found", "Unknown endpoint")
        finally:
            self.study.agent.model = None
            self.lock.release()

    def _model(self, name: object) -> str | None:
        models = self.study.config.models
        name = self.study.config.default_model if name is None else name
        if name is None:
            return None
        if not isinstance(name, str) or name not in models:
            raise ServiceError(400, "invalid_model", "model must be one of: " + ", ".join(models))
        return models[name]

    def _presentation(self, presentation_id: str) -> dict:
        try:
            return self.study.store.presentation(presentation_id)
        except KeyError as exc:
            raise ServiceError(404, "question_not_found", "Unknown question ID") from exc

    @staticmethod
    def _unrated(presentation: dict) -> None:
        if presentation["rating"] is not None:
            raise ServiceError(
                409, "review_conflict", "This question presentation has already been rated"
            )

    @staticmethod
    def public_question(card: dict, presentation_id: str) -> dict:
        # Explicit allowlist: never expose the stored answer or a previous
        # learner's answer/feedback while asking a question.
        return {
            "id": presentation_id,
            "card_id": card["id"],
            **{
                key: card.get(key)
                for key in (
                    "kind",
                    "topic",
                    "question",
                    "hints",
                    "references",
                    "context",
                    "feature",
                    "origin",
                )
            },
            "project": card["context"]["project"] if card.get("context") else "",
        }

    def attempt(self, presentation: dict, card: dict) -> dict:
        # The stored answer is only revealed once the learner has revealed it.
        if not presentation["revealed"]:
            return {}
        try:
            grade = json.loads(presentation["feedback"])
        except ValueError:
            grade = None
        if not isinstance(grade, dict):
            text = presentation["feedback"]
            grade = {"feedback": text} if text else None
        return {
            "attempt": {
                "answer": presentation["answer"],
                "rating": presentation["rating"],
                "grade": grade,
                "model_answer": card["answer"],
                "follow_ups": self.study.store.follow_ups(card["id"]),
            }
        }

    def next_question(self, data: dict) -> dict:
        fields(data, {"mode", "topic", "project", "exclude", "card_id"})
        if data.get("card_id") is not None:
            # Practise a specific card again; it is a fresh presentation.
            try:
                card = self.study.store.get(data["card_id"])
            except (KeyError, TypeError):
                raise ServiceError(404, "not_found", "Unknown card") from None
            return self.public_question(card, self.study.store.present(card["id"]))
        mode, topic, project = (
            data.get("mode", "mixed"),
            data.get("topic", "all"),
            data.get("project", "all"),
        )
        if mode not in ("mixed", "knowledge", "project"):
            raise ServiceError(400, "invalid_filter", "mode must be mixed, knowledge, or project")
        if topic not in ["all", *self.metadata()["topics"]]:
            raise ServiceError(400, "invalid_filter", "Unknown topic")
        if project not in ["all", *self.metadata()["projects"]]:
            raise ServiceError(400, "invalid_filter", "Unknown project")
        if mode == "knowledge" and topic == "project":
            raise ServiceError(
                400, "invalid_filter", "The project topic requires Mixed or Project mode"
            )
        if (mode == "project" or topic == "project") and not self.study.config.projects:
            raise ServiceError(400, "invalid_filter", "No projects configured")
        exclude = None
        if data.get("exclude") is not None:
            if not isinstance(data["exclude"], str):
                raise ServiceError(400, "invalid_filter", "exclude must be a previous question ID")
            try:
                exclude = self.study.store.presentation(data["exclude"])["card_id"]
            except KeyError:
                # Exclusion is a hint; a client can outlive a replaced database.
                pass
        card = self.study.next_card(mode, topic, project, exclude)
        return self.public_question(card, self.study.store.present(card["id"]))

    def submit_answer(self, presentation: dict, card: dict, data: dict) -> dict:
        fields(data, {"answer"})
        answer = answer_text(data.get("answer"))
        self._unrated(presentation)
        if self.study.demo:
            review = {
                "verdict": "ungraded",
                "feedback": "Offline mode: compare your reasoning with the model answer and choose your own rating.",
                "suggested_rating": None,
                "follow_up": None,
            }
        else:
            review = self.study.agent.assess(card, answer)
            # Retain compatibility with command adapters that predate verdicts.
            review.setdefault(
                "verdict",
                {"again": "incorrect", "hard": "partial", "good": "correct", "easy": "correct"}[
                    review["suggested_rating"]
                ],
            )
        result = {
            "id": presentation["id"],
            **review,
            "model_answer": card["answer"],
            "graded": not self.study.demo,
            "is_correct": review["verdict"] == "correct" if not self.study.demo else None,
        }
        try:
            self.study.store.record_assessment(presentation["id"], answer, result)
        except ValueError as exc:
            raise ServiceError(409, "review_conflict", str(exc)) from exc
        return {**result, "follow_ups": self.study.store.follow_ups(card["id"])}

    def transcribe(self, presentation: dict, card: dict, data: dict) -> dict:
        fields(data, {"image"})
        if not self.study.config.transcribe_url:
            raise ServiceError(
                409, "transcribe_unconfigured", "No handwriting reader is configured"
            )
        try:
            png = decode_png(data.get("image"))
        except ValueError as exc:
            raise ServiceError(400, "invalid_image", str(exc)) from exc
        text = transcribe(self.study.config, png, card["question"])
        return {"id": presentation["id"], "text": text}

    def ask_follow_up(self, presentation: dict, card: dict, data: dict) -> dict:
        fields(data, {"question"})
        question = answer_text(data.get("question"))
        if not presentation["revealed"]:
            raise ServiceError(
                409, "not_revealed", "Reveal or submit an answer before asking a follow-up"
            )
        if self.study.demo:
            raise ServiceError(409, "agent_required", "Follow-up questions need an agent")
        previous = self.study.store.follow_ups(card["id"])
        answer = self.study.agent.answer_follow_up(
            card,
            presentation["answer"],
            feedback_text(presentation["feedback"]),
            previous,
            question,
        )
        self.study.store.add_follow_up(presentation["id"], card["id"], question, answer)
        return {
            "id": presentation["id"],
            "question": question,
            "answer": answer,
            "follow_ups": self.study.store.follow_ups(card["id"]),
        }
