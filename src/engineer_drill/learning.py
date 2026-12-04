from __future__ import annotations

from collections import Counter, defaultdict

VERDICTS = ("correct", "partial", "incorrect")


def feedback_object(text: str) -> dict:
    import json

    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def summarize(attempts: list[dict], reviews: list[dict]) -> dict:
    counts = Counter(a["verdict"] for a in attempts)
    ratings = Counter(r["rating"] for r in reviews)
    recent = attempts[-10:]
    window = min(10, len(attempts) // 2)
    previous_rate = recent_rate = None
    trend = "insufficient_history"
    if window >= 3:
        earlier, later = attempts[-2 * window : -window], attempts[-window:]
        previous_correct = sum(a["verdict"] == "correct" for a in earlier)
        recent_correct = sum(a["verdict"] == "correct" for a in later)
        previous_rate = previous_correct / window
        recent_rate = recent_correct / window
        # Compare counts to avoid rounding away an exact 20-point change.
        difference = (recent_correct - previous_correct) * 5
        trend = (
            "improving"
            if difference >= window
            else "declining"
            if difference <= -window
            else "steady"
        )
    per_card = defaultdict(list)
    for attempt in attempts:
        per_card[attempt["card_id"]].append(attempt["verdict"])
    needs_work = sum(v[-1] != "correct" for v in per_card.values())
    recovered = sum(
        v[-1] == "correct" and any(x != "correct" for x in v[:-1]) for v in per_card.values()
    )
    # Self-ratings are useful when no agent grades exist, but never masquerade
    # as measured answer correctness.
    evidence = (
        [{"correct": 1, "partial": 0.5, "incorrect": 0}[a["verdict"]] for a in recent]
        if recent
        else [{"again": 0, "hard": 0.5, "good": 1, "easy": 1}[r["rating"]] for r in reviews[-10:]]
    )
    strength = sum(evidence) / len(evidence) if evidence else None
    if len(evidence) < 3:
        goal = "explore" if not evidence else "practice"
    elif strength >= 0.85:
        goal = "stretch"
    elif strength <= 0.5:
        goal = "reinforce"
    else:
        goal = "practice"
    return {
        "graded": len(attempts),
        **{verdict: counts[verdict] for verdict in VERDICTS},
        "correct_rate": counts["correct"] / len(attempts) if attempts else None,
        "trend": trend,
        "trend_window": window if window >= 3 else 0,
        "previous_correct_rate": previous_rate,
        "recent_correct_rate": recent_rate,
        "needs_work": needs_work,
        "recovered": recovered,
        "reviews": len(reviews),
        "solid": ratings["good"] + ratings["easy"],
        "ratings": {rating: ratings[rating] for rating in ("again", "hard", "good", "easy")},
        "practice_goal": goal,
        "evidence": "agent_assessments" if recent else "self_ratings" if evidence else "none",
        # A bounded weight preserves exploration and variety even in strong areas.
        "priority": 1 + 3 * (1 - strength) if strength is not None else 2,
    }


class LearningProfile:
    def __init__(self, attempts: list[dict], reviews: list[dict]):
        self.all_attempts = attempts
        self.reviews = reviews
        self.first_attempts = []
        seen = set()
        for attempt in attempts:
            if attempt["verdict"] not in VERDICTS:
                continue
            key = attempt["presentation_id"] or ("legacy", attempt["id"])
            if key not in seen:
                self.first_attempts.append(attempt)
                seen.add(key)

    @staticmethod
    def matches(event: dict, scope: dict) -> bool:
        return all(value is None or event.get(key) == value for key, value in scope.items())

    def scope(self, **scope) -> tuple[list[dict], list[dict]]:
        return (
            [a for a in self.first_attempts if self.matches(a, scope)],
            [r for r in self.reviews if self.matches(r, scope)],
        )

    def priority(self, **scope) -> float:
        return summarize(*self.scope(**scope))["priority"]

    def context(self, **scope) -> dict:
        attempts, reviews = self.scope(**scope)
        summary = summarize(attempts, reviews)
        # History sent to the agent stays within the selected topic/project.
        # Include both successes and gaps so practice can become more demanding.
        return {
            "summary": {k: v for k, v in summary.items() if k != "priority"},
            "recent_attempts": [
                {
                    "question": a["question"][:500],
                    "verdict": a["verdict"],
                    "feedback": a["feedback"][:1200],
                    "follow_up": a["follow_up"][:400],
                    "feature": a["feature"],
                }
                for a in attempts[-5:]
            ],
        }

    def report(self) -> dict:
        topics, projects, features = {}, {}, {}
        for event in [*self.first_attempts, *self.reviews]:
            topics[event["topic"]] = {"topic": event["topic"]}
            if event["kind"] == "project":
                projects[event["project"]] = {"kind": "project", "project": event["project"]}
                if event["feature"]:
                    features[event["project"], event["feature"]] = {
                        "kind": "project",
                        "project": event["project"],
                        "feature": event["feature"],
                    }

        names = {
            event["project"]: event["project_name"]
            for event in [*self.first_attempts, *self.reviews]
        }

        def area(scope: dict) -> dict:
            result = {**scope, **summarize(*self.scope(**scope))}
            result.pop("priority")
            result.pop("kind", None)
            if "project" in scope:
                result["project"] = names[scope["project"]]
            return result

        topic_rows = [area(scope) for _, scope in sorted(topics.items())]
        project_rows = [area(scope) for _, scope in sorted(projects.items())]
        feature_rows = [area(scope) for _, scope in sorted(features.items())]
        recent = [
            {
                key: a[key]
                for key in ("at", "topic", "feature", "question", "verdict", "feedback", "imported")
            }
            | {"project": a["project_name"]}
            for a in reversed(self.first_attempts[-10:])
        ]
        recommendations = []
        for label, rows in (
            ("topic", topic_rows),
            ("project", project_rows),
            ("feature", feature_rows),
        ):
            for row in rows:
                if row["practice_goal"] == "reinforce" or row["needs_work"]:
                    recommendations.append({"area": label, **row})
        recommendations.sort(
            key=lambda r: (r["practice_goal"] == "reinforce", r["needs_work"]), reverse=True
        )
        overall = summarize(self.first_attempts, self.reviews)
        overall.pop("priority")
        return {
            "learning": {**overall, "answer_attempts": len(self.all_attempts)},
            "topics": topic_rows,
            "projects": project_rows,
            "features": feature_rows,
            "recent_results": recent,
            "recommended_practice": recommendations[:5],
        }
