from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

TOPICS = ("concurrency", "c++", "rust", "low-level", "firmware", "architecture")
DEFAULT_COMMAND = [
    "claude",
    "-p",
    "--output-format",
    "text",
    "--tools",
    "",
    "--strict-mcp-config",
    "--mcp-config",
    '{"mcpServers":{}}',
    "--no-session-persistence",
]


class DrillError(Exception):
    """An error that can be shown without a traceback."""


def xdg_path(kind: str) -> Path:
    fallback = {"config": ".config", "data": ".local/share", "cache": ".cache"}[kind]
    return (
        Path(os.environ.get(f"XDG_{kind.upper()}_HOME") or Path.home() / fallback)
        / "engineer-drill"
    )


@dataclass(frozen=True)
class Project:
    name: str
    path: str | None = None
    repo: str | None = None
    features: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @property
    def identity(self) -> str:
        # A reused display name must not resurrect cards from a different repository.
        return f"{self.name}:{self.path or self.repo}"


@dataclass
class Config:
    command: list[str] = field(default_factory=lambda: DEFAULT_COMMAND.copy())
    # Named models (e.g. local, venice) a client may pick; model_args carries the choice.
    models: dict[str, str] = field(default_factory=dict)
    default_model: str | None = None
    model_args: list[str] = field(default_factory=lambda: ["--model", "{model}"])
    timeout: int = 180
    git_timeout: int = 900
    topics: tuple[str, ...] = TOPICS
    project_probability: float = 0.5
    adaptive: bool = True
    max_context_chars: int = 28000
    transcribe_url: str | None = None
    transcribe_model: str = ""
    transcribe_api_key: str = "sk-no-key-required"
    transcribe_timeout: int = 60
    projects: list[Project] = field(default_factory=list)
    data_dir: Path = field(default_factory=lambda: xdg_path("data"))
    cache_dir: Path = field(default_factory=lambda: xdg_path("cache"))


def _strings(value: object, label: str, *, nonempty: bool = False) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise DrillError(f"{label} must be an array of nonempty strings")
    if nonempty and not value:
        raise DrillError(f"{label} must not be empty")
    return value


def load_config(path: Path | None = None) -> Config:
    path = path or xdg_path("config") / "config.toml"
    cfg = Config()
    if not path.exists():
        return cfg
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
        agent = raw.get("agent", {})
        study = raw.get("study", {})
        cfg.git_timeout = raw.get("git", {}).get("timeout", cfg.git_timeout)
        if type(cfg.git_timeout) is not int or not 1 <= cfg.git_timeout <= 7200:
            raise DrillError("git.timeout must be an integer from 1 to 7200 seconds")
        command = agent.get("command", cfg.command)
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) for arg in command)
            or not command[0].strip()
        ):
            raise DrillError("agent.command must be an argv array with a nonempty executable")
        # Empty arguments are meaningful, e.g. Claude's --tools "" disables tools.
        cfg.command = command
        models = agent.get("models", {})
        if not isinstance(models, dict) or not all(
            isinstance(name, str)
            and re.fullmatch(r"[a-z0-9-]{1,32}", name)
            and isinstance(model, str)
            and model.strip()
            for name, model in models.items()
        ):
            raise DrillError(
                "agent.models must map short lowercase names to nonempty model identifiers"
            )
        cfg.models = models
        cfg.model_args = _strings(agent.get("model_args", cfg.model_args), "agent.model_args")
        cfg.default_model = agent.get("default_model", next(iter(models), None))
        if cfg.default_model is not None and cfg.default_model not in models:
            raise DrillError("agent.default_model must be one of agent.models")
        cfg.timeout = agent.get("timeout", cfg.timeout)
        if type(cfg.timeout) is not int or not 1 <= cfg.timeout <= 1800:
            raise DrillError("agent.timeout must be an integer from 1 to 1800 seconds")
        transcribe = raw.get("transcribe", {})
        cfg.transcribe_url = transcribe.get("url")
        if cfg.transcribe_url is not None and not (
            isinstance(cfg.transcribe_url, str)
            and urlsplit(cfg.transcribe_url).scheme in ("http", "https")
        ):
            raise DrillError("transcribe.url must be an http(s) URL")
        cfg.transcribe_model = transcribe.get("model", cfg.transcribe_model)
        if cfg.transcribe_url and not (
            isinstance(cfg.transcribe_model, str) and cfg.transcribe_model.strip()
        ):
            raise DrillError("transcribe.model is required with transcribe.url")
        cfg.transcribe_api_key = transcribe.get("api_key", cfg.transcribe_api_key)
        if not isinstance(cfg.transcribe_api_key, str):
            raise DrillError("transcribe.api_key must be a string")
        cfg.transcribe_timeout = transcribe.get("timeout", cfg.transcribe_timeout)
        if type(cfg.transcribe_timeout) is not int or not 1 <= cfg.transcribe_timeout <= 600:
            raise DrillError("transcribe.timeout must be an integer from 1 to 600 seconds")
        cfg.topics = tuple(
            _strings(study.get("topics", list(TOPICS)), "study.topics", nonempty=True)
        )
        cfg.project_probability = study.get("project_probability", cfg.project_probability)
        cfg.adaptive = study.get("adaptive", cfg.adaptive)
        if type(cfg.adaptive) is not bool:
            raise DrillError("study.adaptive must be true or false")
        if (
            type(cfg.project_probability) not in (int, float)
            or not 0 <= cfg.project_probability <= 1
        ):
            raise DrillError("study.project_probability must be between 0 and 1")
        cfg.max_context_chars = study.get("max_context_chars", cfg.max_context_chars)
        if type(cfg.max_context_chars) is not int or not 2000 <= cfg.max_context_chars <= 100000:
            raise DrillError("study.max_context_chars must be an integer from 2000 to 100000")
        entries = raw.get("projects", [])
        if not isinstance(entries, list):
            raise DrillError("projects must be an array of tables ([[projects]])")
        names: set[str] = set()
        for entry in entries:
            name = entry.get("name")
            local, repo = entry.get("path"), entry.get("repo")
            if not isinstance(name, str) or not name.strip() or name in names:
                raise DrillError("Every project needs a unique, nonempty name")
            if bool(local) == bool(repo):
                raise DrillError(f"Project {name}: set exactly one of path or repo")
            if local:
                if not isinstance(local, str):
                    raise DrillError(f"Project {name}: path must be a string")
                local_path = Path(local).expanduser()
                if not local_path.is_absolute():
                    local_path = path.parent / local_path
                local = str(local_path.resolve())
            if repo:
                if not isinstance(repo, str):
                    raise DrillError(f"Project {name}: repo must be a URL")
                repo = normalize_repo(repo)
            cfg.projects.append(
                Project(
                    name,
                    local,
                    repo,
                    tuple(_strings(entry.get("features", []), f"Project {name}: features")),
                    tuple(_strings(entry.get("exclude", []), f"Project {name}: exclude")),
                )
            )
            names.add(name)
        return cfg
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise DrillError(f"Cannot load {path}: {exc}") from exc


def normalize_repo(repo: str) -> str:
    """Accept web/SSH clone links, including GitHub Enterprise."""
    import re

    if re.fullmatch(r"git@[A-Za-z0-9.-]+:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return repo
    parsed = urlsplit(repo)
    parts = parsed.path.strip("/").split("/")
    if (
        parsed.scheme not in ("https", "ssh")
        or not parsed.hostname
        or len(parts) != 2
        or any(p in ("", ".", "..") for p in parts)
        or parsed.query
        or parsed.fragment
        or parsed.password
        or (parsed.scheme == "https" and parsed.username)
        or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", p) for p in parts)
    ):
        raise DrillError(
            "Use a repository root URL: https://host/owner/repo or git@host:owner/repo.git"
        )
    return repo.rstrip("/")
