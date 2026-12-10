from __future__ import annotations

import asyncio
import re
import secrets
from datetime import datetime

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Collapsible,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    LoadingIndicator,
    Markdown,
    Select,
    Static,
    TextArea,
)

from .client import APIClient
from .config import DrillError
from .http_api import RunningServer
from .service import StudyService
from .store import RATINGS
from .study import Study


class StatsScreen(ModalScreen):
    BINDINGS = [("escape", "dismiss", "Close")]

    def __init__(self, stats: dict):
        super().__init__()
        self.stats = stats

    @staticmethod
    def text(value: object) -> str:
        value = " ".join(str(value).split())
        for character in ("\\", "|", "`", "*", "_"):
            value = value.replace(character, "\\" + character)
        return value

    def table(self, title: str, rows: list[dict], label) -> str:
        if not rows:
            return ""
        result = f"\n\n## {title}\n\n"
        result += (
            "| Area | Graded | Correct | Partial | Incorrect | Trend | Self-rated good/easy |\n"
        )
        result += "|---|---:|---:|---:|---:|---|---:|\n"
        for row in rows:
            trend = row.get("trend", "insufficient_history")
            trend = "—" if trend == "insufficient_history" else trend
            result += (
                f"| {self.text(label(row))} | {row.get('graded', 0)} | {row.get('correct', 0)} | "
                f"{row.get('partial', 0)} | {row.get('incorrect', 0)} | {trend} | "
                f"{row['solid']}/{row['reviews']} |\n"
            )
        return result

    def report(self) -> str:
        stats = self.stats
        learning = stats.get("learning", {})
        result = (
            f"# Your progress\n\n{stats['cards']} cards · {stats['due']} due · "
            f"{stats['reviews']} completed reviews\n\n"
            f"{learning.get('answer_attempts', 0)} answer attempts · "
            f"{learning.get('graded', 0)} first graded answers\n\n"
            f"**Correct:** {learning.get('correct', 0)} · "
            f"**Partial:** {learning.get('partial', 0)} · "
            f"**Incorrect:** {learning.get('incorrect', 0)}\n\n"
            f"**Previously missed, now correct:** {learning.get('recovered', 0)} cards · "
            f"**Still needs work:** {learning.get('needs_work', 0)} cards"
        )
        result += self.table("Topics", stats["topics"], lambda r: r["topic"])
        result += self.table("Projects", stats.get("projects", []), lambda r: r["project"])
        result += self.table(
            "Project features",
            stats.get("features", []),
            lambda r: f"{r['project']} · {r['feature']}",
        )
        recommendations = stats.get("recommended_practice", [])
        if recommendations:
            result += "\n\n## Suggested practice\n\n"
            for row in recommendations:
                label = row.get("feature") or row.get("project") or row.get("topic")
                result += f"- {self.text(label)} · {row['practice_goal']} · {row['needs_work']} cards to revisit\n"
        results = stats.get("recent_results", [])
        if results:
            result += "\n\n## Recent first answers\n\n"
            for attempt in results:
                result += f"- **{attempt['verdict']}** · {self.text(attempt['topic'])}: {self.text(attempt['question'])}\n"
                if attempt["verdict"] != "correct" and attempt["feedback"]:
                    result += f"  {self.text(attempt['feedback'][:240])}\n"
        result += (
            "\n\nTrends need at least six first graded answers in an area. "
            "Agent grades are advisory; self-ratings describe your confidence. "
            "Progress reflects recorded practice, not a calibrated mastery score. "
            "Press Escape to return."
        )
        return result

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="stats-dialog"):
            yield Markdown(self.report(), id="progress-report")
            yield Button("Close", id="close-stats")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss()


class HistoryScreen(ModalScreen):
    BINDINGS = [("escape", "close", "Close")]

    def __init__(self, history: dict):
        super().__init__()
        self.history = history

    def compose(self) -> ComposeResult:
        with Vertical(id="history-dialog"):
            with Horizontal(id="history-tables"):
                for key, title in (("in_progress", "In progress"), ("finished", "Finished")):
                    with Vertical(classes="history-column"):
                        yield Label(f"{title} ({len(self.history[key])})")
                        yield DataTable(id=key, cursor_type="row", zebra_stripes=True)
            yield Label("Enter opens a question · Escape closes", id="history-hint")

    def on_mount(self) -> None:
        for key in ("in_progress", "finished"):
            table = self.query_one(f"#{key}", DataTable)
            table.add_columns(
                *(("Topic", "Question") if key == "in_progress" else ("Topic", "Rated", "Question"))
            )
            for item in self.history[key]:
                question = " ".join(item["question"].split())[:60]
                cells = (item["topic"], question)
                if key == "finished":
                    cells = (item["topic"], item["rating"], question)
                table.add_row(*cells, key=item["id"])
        self.query_one("#in_progress", DataTable).focus()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.dismiss(event.row_key.value)

    def action_close(self) -> None:
        self.dismiss(None)


class DrillApp(App):
    TITLE = "Engineer Drill"
    SUB_TITLE = "Understand the code. Explain the tradeoffs."
    CSS = """
    Screen { background: $surface; }
    #filters { height: auto; padding: 1 2 0 2; }
    #filters Select { width: 1fr; margin-right: 1; }
    #session { height: 1fr; padding: 0 3; }
    #statusbar { height: 1; padding: 0 3; }
    #working { width: 6; height: 1; min-height: 1; background: $surface; }
    #status { width: 1fr; height: 1; color: $accent; }
    #question { margin: 0 0 1 0; }
    #answer-label { margin-top: 1; color: $text-muted; }
    #answer { height: 9; margin: 1 0; border: round $primary; }
    #actions, #ratings { height: auto; }
    Button { margin: 0 1 1 0; min-width: 12; }
    #feedback { margin: 1 0; }
    #ratings { margin-top: 1; }
    #follow-up-row { height: auto; margin-top: 1; }
    #follow-up { width: 1fr; margin-right: 1; }
    #stats-dialog { width: 75%; height: 75%; border: round $accent; padding: 1 3; background: $surface; }
    StatsScreen, HistoryScreen { align: center middle; background: $background 70%; }
    #history-dialog { width: 90%; height: 80%; border: round $accent; padding: 1 2; background: $surface; }
    #history-tables { height: 1fr; }
    .history-column { width: 1fr; margin-right: 1; }
    .history-column DataTable { height: 1fr; }
    #sources { margin: 1 0; }
    """
    BINDINGS = [
        Binding("ctrl+n", "next_card", "Next", priority=True),
        Binding("ctrl+r", "reveal", "Reveal", priority=True),
        Binding("ctrl+enter", "assess", "Feedback", priority=True),
        Binding("f1", "hint", "Hint", priority=True),
        Binding("alt+1", "rate('again')", "Again", show=False, priority=True),
        Binding("alt+2", "rate('hard')", "Hard", show=False, priority=True),
        Binding("alt+3", "rate('good')", "Good", show=False, priority=True),
        Binding("alt+4", "rate('easy')", "Easy", show=False, priority=True),
        Binding("ctrl+s", "stats", "Progress", priority=True),
        Binding("ctrl+o", "history", "History", priority=True),
        Binding("ctrl+q", "quit", "Quit", priority=True),
    ]

    def __init__(
        self,
        client: APIClient | Study,
        mode: str = "mixed",
        topic: str = "all",
        project: str = "all",
    ):
        super().__init__()
        token = secrets.token_urlsafe(32)
        self._embedded = (
            RunningServer(StudyService(client), token=token) if isinstance(client, Study) else None
        )
        self.client = APIClient(self._embedded.url, token=token) if self._embedded else client
        try:
            self.settings = self.client.metadata()
        except BaseException:
            self.client.close()
            if self._embedded:
                self._embedded.close()
            raise
        self.initial_mode, self.initial_topic, self.initial_project = mode, topic, project
        self.card: dict | None = None
        self.busy = False
        self.revealed = False
        self.rated = False
        self.hints_shown = 0
        self.review_feedback = ""
        self.assessed_answer: str | None = None
        self.model_answer = ""
        self.follow_ups: list[dict] = []
        self.completed = 0
        self.finished_view = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="filters"):
            yield Select(
                [(m.title(), m) for m in ("mixed", "project", "knowledge")],
                value=self.initial_mode,
                allow_blank=False,
                id="mode",
                prompt="Mode",
            )
            topics = self.settings["topics"]
            yield Select(
                [("All topics", "all"), *((t, t) for t in topics)],
                value=self.initial_topic,
                allow_blank=False,
                id="topic",
                prompt="Topic",
            )
            yield Select(
                [("All projects", "all"), *((name, name) for name in self.settings["projects"])],
                value=self.initial_project,
                allow_blank=False,
                id="project",
                prompt="Project",
            )
            models = self.settings.get("models", [])
            if models:
                yield Select(
                    [(name, name) for name in models],
                    value=self.settings.get("default_model") or models[0],
                    allow_blank=False,
                    id="model",
                    prompt="Model",
                )
        with VerticalScroll(id="session"):
            yield Markdown("", id="question")
            with Collapsible(
                title="Source excerpts · snapshot used for this question", id="sources"
            ):
                yield Markdown("", id="source-text")
            yield Label(
                "Explain your reasoning. A partial answer is useful too.", id="answer-label"
            )
            yield TextArea("", id="answer", soft_wrap=True)
            with Horizontal(id="actions"):
                yield Button("Feedback", variant="primary", id="assess")
                yield Button("Reveal", id="reveal")
                yield Button("Hint", id="hint")
                yield Button("Next / skip", id="next")
                yield Button("History", id="history")
                yield Button("Practice again", id="practice")
            yield Markdown("", id="feedback")
            yield Label("How well could you explain it?  Alt+1–4", id="rating-label")
            with Horizontal(id="ratings"):
                for rating in RATINGS:
                    yield Button(
                        rating.title(),
                        id=f"rate-{rating}",
                        variant="success" if rating == "good" else "default",
                    )
            with Horizontal(id="follow-up-row"):
                yield Input(placeholder="Ask your own follow-up question…", id="follow-up")
                yield Button("Ask", id="ask")
        with Horizontal(id="statusbar"):
            yield LoadingIndicator(id="working")
            yield Static("Ready", id="status", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#sources").display = False
        self.query_one("#practice").display = False
        self._controls()
        self.action_next_card()

    def _controls(self) -> None:
        self.query_one("#working").display = self.busy
        for selector in ("mode", "topic", "project"):
            self.query_one(f"#{selector}", Select).disabled = self.busy
        for select in self.query("#model").results(Select):
            select.disabled = self.busy
        self.query_one("#answer", TextArea).disabled = self.busy or self.rated
        for button in ("assess", "reveal", "hint"):
            self.query_one(f"#{button}", Button).disabled = (
                self.busy or self.card is None or self.rated
            )
        self.query_one("#next", Button).disabled = self.busy
        self.query_one("#history", Button).disabled = self.busy
        self.query_one("#practice", Button).disabled = self.busy
        self.query_one("#practice").display = self.finished_view
        self.query_one("#ratings").display = self.revealed
        self.query_one("#rating-label").display = self.revealed
        for rating in RATINGS:
            self.query_one(f"#rate-{rating}", Button).disabled = self.busy or self.rated
        self.query_one("#follow-up-row").display = self.revealed
        self.query_one("#follow-up", Input).disabled = self.busy
        self.query_one("#ask", Button).disabled = self.busy

    def _model(self) -> str | None:
        selects = list(self.query("#model").results(Select))
        return str(selects[0].value) if selects else None

    def _status(self, message: str = "") -> None:
        prefix = "OFFLINE DEMO · " if self.settings["demo"] else ""
        self.query_one("#status", Static).update(
            f"{prefix}{self.completed} reviews this session" + (f" · {message}" if message else "")
        )

    def _model_answer(self) -> str:
        if not self.card:
            return ""
        return "## Model answer\n\n" + self.model_answer

    def _render_question(self) -> None:
        if not self.card:
            return
        card = self.card
        context = card.get("context")
        project = f" · {context['project']}" if context else ""
        refs = (
            "\n\n"
            + " · ".join(
                f"`{r['path']}:{r['start_line']}–{r['end_line']}`"
                for r in card.get("references", [])
            )
            if card.get("references")
            else ""
        )
        hints = card.get("hints", [])[: self.hints_shown]
        self.query_one("#question", Markdown).update(
            f"### {card['topic']}{project}\n\n{card['question']}"
            + refs
            + ("\n\n**Hints**\n\n" + "\n\n".join(hints) if hints else "")
        )

    def action_next_card(self) -> None:
        if self.busy:
            return
        self.busy = True
        self._controls()
        self._status(
            "Choosing a question…"
            if self.settings["demo"]
            else "Preparing a question · agent calls may take a moment…"
        )
        self.load_next(
            str(self.query_one("#mode", Select).value),
            str(self.query_one("#topic", Select).value),
            str(self.query_one("#project", Select).value),
            self.card["id"] if self.card else None,
        )

    @work(group="study")
    async def load_next(
        self, mode: str, topic: str, project: str, exclude: str | None, card_id: int | None = None
    ) -> None:
        try:
            card = await asyncio.to_thread(
                self.client.next_question, mode, topic, project, exclude, self._model(), card_id
            )
            self._show_question(card)
        except DrillError as exc:
            self._status(str(exc))
        finally:
            self.busy = False
            self._controls()
            self.query_one("#answer", TextArea).focus(scroll_visible=False)

    def _show_question(self, card: dict) -> None:
        self.card = card
        self.revealed = self.rated = self.finished_view = False
        self.hints_shown = 0
        self.review_feedback = ""
        self.assessed_answer = None
        self.model_answer = ""
        self.follow_ups = []
        self.query_one("#follow-up", Input).clear()
        self.query_one("#answer", TextArea).clear()
        self.query_one("#feedback", Markdown).update("")
        self._render_question()
        context = card.get("context")
        sources = self.query_one("#sources", Collapsible)
        sources.display = bool(context)
        sources.collapsed = True
        if context:
            self.query_one("#source-text", Markdown).update(
                f"Snapshot: `{context['revision']}`\n\n"
                + "\n\n".join(self._source_excerpt(e) for e in context["excerpts"])
            )
        self._status(
            "Read the source excerpts when answering a project question"
            if context
            else "Think it through, then explain why"
        )
        if "attempt" in card:
            self._restore_attempt(card["attempt"])
        self.query_one("#session", VerticalScroll).scroll_home(animate=False)

    def _restore_attempt(self, attempt: dict) -> None:
        self.query_one("#answer", TextArea).load_text(attempt["answer"])
        self.assessed_answer = attempt["answer"].strip()
        self.model_answer = attempt["model_answer"]
        self.follow_ups = attempt["follow_ups"]
        grade = attempt["grade"] or {}
        self.review_feedback = (
            self._format_review(grade)
            if "verdict" in grade
            else (f"## Feedback\n\n{grade['feedback']}" if grade.get("feedback") else "")
        )
        self.rated = self.finished_view = attempt["rating"] is not None
        self._show_feedback()
        self._status(
            f"Finished · rated {attempt['rating']} · Practice again to redo it"
            if self.rated
            else "Pick up where you left off, then rate"
        )

    def action_history(self) -> None:
        if not self.busy:
            self.busy = True
            self._controls()
            self.load_history()

    @work(group="study")
    async def load_history(self) -> None:
        try:
            history = await asyncio.to_thread(self.client.history)
            self.push_screen(HistoryScreen(history), self._open_history_item)
        except DrillError as exc:
            self._status(str(exc))
        finally:
            self.busy = False
            self._controls()

    def _open_history_item(self, presentation_id: str | None) -> None:
        if presentation_id is None or self.busy:
            return
        self.busy = True
        self._controls()
        self._status("Opening…")
        self.open_presentation(presentation_id)

    @work(group="study")
    async def open_presentation(self, presentation_id: str) -> None:
        try:
            self._show_question(await asyncio.to_thread(self.client.question, presentation_id))
        except DrillError as exc:
            self._status(str(exc))
        finally:
            self.busy = False
            self._controls()

    def action_practice(self) -> None:
        if self.busy or not self.card or not self.finished_view:
            return
        self.busy = True
        self._controls()
        self._status("Preparing the question again…")
        self.load_next("mixed", "all", "all", None, self.card["card_id"])

    def action_hint(self) -> None:
        if self.busy or not self.card or self.rated:
            return
        self.hints_shown += 1
        self._render_question()
        if self.hints_shown > len(self.card.get("hints", [])):
            self._status("No more hints; try explaining what you do know")

    def action_reveal(self) -> None:
        if self.busy or not self.card or self.rated:
            return
        self.busy = True
        self._controls()
        self.reveal_answer(self.query_one("#answer", TextArea).text)

    @work(group="study")
    async def reveal_answer(self, answer: str) -> None:
        try:
            result = await asyncio.to_thread(self.client.reveal, self.card["id"], answer)
            self.model_answer = result["model_answer"]
            self.follow_ups = result.get("follow_ups", [])
            if self.assessed_answer != answer.strip():
                self.review_feedback = ""
                self.assessed_answer = None
            self._show_feedback()
            self._status("Choose your own rating to schedule a review")
        except DrillError as exc:
            self._status(str(exc))
        finally:
            self.busy = False
            self._controls()

    def _follow_ups(self) -> str:
        if not self.follow_ups:
            return ""
        return "\n\n## Your follow-ups\n\n" + "\n\n".join(
            f"**Q:** {f['question']}\n\n{f['answer']}" for f in self.follow_ups
        )

    def action_follow_up(self) -> None:
        question = self.query_one("#follow-up", Input).value.strip()
        if self.busy or not self.card or not self.revealed or not question:
            return
        self.busy = True
        self._controls()
        self._status("Answering your follow-up…")
        self.ask_follow_up(question)

    @work(group="study")
    async def ask_follow_up(self, question: str) -> None:
        try:
            result = await asyncio.to_thread(
                self.client.ask_follow_up, self.card["id"], question, self._model()
            )
            self.follow_ups = result["follow_ups"]
            self.query_one("#follow-up", Input).clear()
            self._show_feedback()
            self._status("Ask another follow-up, rate, or Ctrl+N for the next question")
        except DrillError as exc:
            self._status(str(exc))
        finally:
            self.busy = False
            self._controls()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "follow-up":
            self.action_follow_up()

    def _show_feedback(self) -> None:
        self.revealed = True
        self.query_one("#feedback", Markdown).update(
            self._model_answer()
            + ("\n\n" + self.review_feedback if self.review_feedback else "")
            + self._follow_ups()
        )
        self.call_after_refresh(self.query_one("#feedback").scroll_visible, top=True)

    @staticmethod
    def _source_excerpt(excerpt: dict) -> str:
        fence = "`" * max(
            3, 1 + max((len(run) for run in re.findall(r"`+", excerpt["content"])), default=0)
        )
        return f"**{excerpt['path']}**\n\n{fence}\n{excerpt['content']}\n{fence}"

    def action_assess(self) -> None:
        if self.busy or not self.card or self.rated:
            return
        answer = self.query_one("#answer", TextArea).text
        if not answer.strip():
            self._status("Write an answer first, or use Reveal for self-assessment")
            return
        self.busy = True
        self._controls()
        self._status("Reviewing your reasoning…")
        self.assess_answer(answer)

    @staticmethod
    def _format_review(review: dict) -> str:
        return (
            f"## Feedback\n\n**Assessment:** {review['verdict']}\n\n{review['feedback']}"
            + (
                f"\n\n**Suggested rating:** {review['suggested_rating']}"
                if review.get("suggested_rating")
                else ""
            )
            + (
                f"\n\n**Think one step further:** {review['follow_up']}"
                if review.get("follow_up")
                else ""
            )
        )

    @work(group="study")
    async def assess_answer(self, answer: str) -> None:
        try:
            review = await asyncio.to_thread(
                self.client.assess, self.card["id"], answer, self._model()
            )
            self.model_answer = review["model_answer"]
            self.follow_ups = review.get("follow_ups", [])
            self.assessed_answer = answer.strip()
            self.review_feedback = self._format_review(review)
            self._show_feedback()
            self._status("Feedback is advisory; choose your own rating below")
        except DrillError as exc:
            self._status(str(exc))
        finally:
            self.busy = False
            self._controls()

    def action_rate(self, rating: str) -> None:
        if self.busy or not self.card or not self.revealed or self.rated:
            return
        self.busy = True
        self._controls()
        self.save_rating(rating, self.query_one("#answer", TextArea).text)

    @work(group="study")
    async def save_rating(self, rating: str, answer: str) -> None:
        try:
            result = await asyncio.to_thread(self.client.rate, self.card["id"], rating, answer)
            self.rated = True
            self.completed += 1
            self._status(
                f"Saved · next review {datetime.fromtimestamp(result['due']):%b %d, %H:%M} · Ctrl+N for another question"
            )
            self.query_one("#next", Button).focus()
        except DrillError as exc:
            self._status(str(exc))
        finally:
            self.busy = False
            self._controls()

    def action_stats(self) -> None:
        if not self.busy:
            self.busy = True
            self._controls()
            self.load_stats()

    @work(group="study")
    async def load_stats(self) -> None:
        try:
            stats = await asyncio.to_thread(self.client.stats)
            self.push_screen(StatsScreen(stats))
        except DrillError as exc:
            self._status(str(exc))
        finally:
            self.busy = False
            self._controls()

    async def action_quit(self) -> None:
        self.client.close()
        if self._embedded:
            self._embedded.service.study.runner.cancel()
        self.exit()

    async def on_unmount(self) -> None:
        self.client.close()
        if self._embedded:
            await asyncio.to_thread(self._embedded.close)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id.startswith("rate-"):
            self.action_rate(button_id.removeprefix("rate-"))
        elif button_id == "ask":
            self.action_follow_up()
        elif button_id in ("next", "assess", "reveal", "hint", "history", "practice"):
            getattr(self, f"action_{'next_card' if button_id == 'next' else button_id}")()
