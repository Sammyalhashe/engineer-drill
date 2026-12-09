from __future__ import annotations

import random

from .agent import PROMPT_VERSION, Agent
from .command import CommandRunner
from .config import Config, DrillError
from .deck import seed_cards
from .projects import collect_context, project_root
from .store import Store


class Study:
    def __init__(self, config: Config, *, demo: bool = False, rng: random.Random | None = None):
        self.config = config
        self.demo = demo
        self.rng = rng or random.Random()
        self.runner = CommandRunner()
        self.agent = Agent(config, self.runner)
        # Keep demo answers and scheduling out of the real study history.
        self.store = Store(config.data_dir / ("demo.sqlite3" if demo else "study.sqlite3"))
        if demo and self.store.stats()["cards"] == 0:
            for card in seed_cards():
                self.store.add(card)

    def next_card(
        self,
        mode: str = "mixed",
        topic: str = "all",
        project_name: str = "all",
        exclude: int | None = None,
    ) -> dict:
        projects = [p for p in self.config.projects if project_name in ("all", p.name)]
        if self.demo:
            if mode == "project":
                raise DrillError(
                    "Demo mode has offline knowledge cards. Choose Mixed or Knowledge."
                )
            if topic != "all" and not any(c["topic"] == topic for c in seed_cards()):
                raise DrillError(
                    f"The offline deck has no cards for {topic}. Try a built-in topic."
                )
        due = self.store.due(
            mode=mode,
            topic=topic,
            projects={p.identity for p in projects},
            rng=self.rng,
            exclude=exclude,
        )
        if due:
            return due
        if self.demo:
            # Reuse existing cards so scheduling history is retained after the deck
            # is exhausted; an optional extra review doesn't create duplicates.
            choices = [
                row
                for row in self.store.db.execute("SELECT * FROM cards")
                if topic in ("all", row["topic"]) and row["id"] != exclude
            ]
            if not choices:
                raise DrillError("No other offline cards match these filters")
            return self.store.decode(self.rng.choice(choices))
        is_project = (
            mode == "project"
            or topic == "project"
            or (
                mode == "mixed" and projects and self.rng.random() < self.config.project_probability
            )
        )
        history = self.store.learning_profile()
        selected_topic = (
            (
                "project"
                if is_project
                else self.rng.choices(
                    self.config.topics,
                    weights=[
                        history.priority(kind="knowledge", topic=t) for t in self.config.topics
                    ]
                    if self.config.adaptive
                    else None,
                )[0]
            )
            if topic == "all"
            else topic
        )
        context, project_id, focus = None, "", ""
        if is_project:
            if not projects:
                raise DrillError(
                    "No projects configured. Add [[projects]] entries to config.toml first."
                )
            project = self.rng.choices(
                projects,
                weights=[
                    history.priority(
                        kind="project", project=p.identity, topic=None if topic == "all" else topic
                    )
                    for p in projects
                ]
                if self.config.adaptive
                else None,
            )[0]
            focus = (
                self.rng.choices(
                    project.features,
                    weights=[
                        history.priority(
                            kind="project",
                            project=project.identity,
                            feature=f,
                            topic=None if topic == "all" else topic,
                        )
                        for f in project.features
                    ]
                    if self.config.adaptive
                    else None,
                )[0]
                if project.features
                else ""
            )
            root = project_root(
                project, self.config.cache_dir, self.runner, self.config.git_timeout
            )
            context = collect_context(
                root, project, self.rng, self.config.max_context_chars, focus, self.runner
            )
            project_id = project.identity
        scope = {
            "kind": "project" if is_project else "knowledge",
            "topic": None if is_project and topic == "all" else selected_topic,
            "project": project_id if is_project else None,
        }
        learning = history.context(**scope, feature=focus or None) if self.config.adaptive else None
        card = self.agent.generate(
            selected_topic, self.store.recent(**scope), context, focus, learning_history=learning
        )
        card.update(
            kind="project" if is_project else "knowledge",
            topic=selected_topic,
            project=project_id,
            context=context.as_dict() if context else None,
            origin="agent",
            feature=focus,
            prompt_version=PROMPT_VERSION,
        )
        self.runner.check_active()
        return self.store.add(card)
