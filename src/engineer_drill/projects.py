from __future__ import annotations

import fnmatch
import hashlib
import os
import random
import re
import stat
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from .command import CommandRunner
from .config import DrillError, Project

GIT_LOCAL_TIMEOUT = 90

SKIP_DIRS = {
    ".git",
    ".hg",
    ".jj",
    ".svn",
    ".direnv",
    ".venv",
    "venv",
    "node_modules",
    "target",
    "build",
    "dist",
    "vendor",
    "__pycache__",
    ".cache",
    ".idea",
    ".vscode",
}
SUFFIXES = {
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".hpp",
    ".cxx",
    ".hxx",
    ".rs",
    ".s",
    ".asm",
    ".ld",
    ".py",
    ".go",
    ".zig",
    ".nix",
    ".sh",
    ".bash",
    ".fish",
    ".nu",
    ".lua",
    ".vim",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".java",
    ".kt",
    ".swift",
    ".m",
    ".mm",
    ".md",
    ".rst",
    ".toml",
    ".yaml",
    ".yml",
    ".json",
    ".cmake",
    ".proto",
    ".v",
    ".sv",
}
SECRET_PARTS = {"secrets", "credentials", ".ssh", ".aws", ".gnupg"}


@dataclass(frozen=True)
class Excerpt:
    path: str
    start_line: int
    end_line: int
    content: str


@dataclass(frozen=True)
class Context:
    project: str
    revision: str
    excerpts: list[Excerpt]

    def as_dict(self) -> dict:
        return asdict(self)


def git(
    args: list[str],
    *,
    cwd: Path | None = None,
    runner: CommandRunner | None = None,
    timeout: int = GIT_LOCAL_TIMEOUT,
) -> str:
    try:
        result = (runner or CommandRunner()).run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=cwd,
            timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DrillError(f"Git failed: {exc}") from exc
    if result.returncode:
        raise DrillError(f"Git failed: {result.stderr.strip()[-1500:]}")
    return result.stdout


def project_root(
    project: Project, cache_dir: Path, runner: CommandRunner | None = None, timeout: int = 900
) -> Path:
    if project.path:
        root = Path(project.path)
        if not root.is_dir():
            raise DrillError(f"Project directory does not exist: {root}")
        return root.resolve()
    # No fetch on every card: updates are an explicit CLI action.
    digest = hashlib.sha256(project.repo.encode()).hexdigest()[:20]
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = cache_dir / digest
    if not root.exists():
        # Clone to a temporary directory so interrupted authentication never leaves a
        # partial clone that future sessions mistake for a ready repository.
        with tempfile.TemporaryDirectory(prefix=f".{digest}-", dir=cache_dir) as temp:
            clone = Path(temp) / "repo"
            git(
                [
                    "clone",
                    "--depth",
                    "1",
                    "--no-recurse-submodules",
                    "--",
                    project.repo,
                    str(clone),
                ],
                runner=runner,
                timeout=timeout,
            )
            clone.rename(root)
    return root


def sync_project(project: Project, cache_dir: Path, timeout: int = 900) -> None:
    if project.path:
        return
    root = project_root(project, cache_dir, timeout=timeout)
    git(["fetch", "--depth", "1", "origin"], cwd=root, timeout=timeout)
    # The cache is application-owned. Local project checkouts are never reset.
    git(["reset", "--hard", "FETCH_HEAD"], cwd=root)


def allowed(path: Path, excludes: tuple[str, ...]) -> bool:
    try:
        path.as_posix().encode("utf-8")
    except UnicodeError:
        return False
    parts = {p.lower() for p in path.parts}
    name = path.name.lower()
    if (
        parts & (SKIP_DIRS | SECRET_PARTS)
        or name.startswith(".env")
        or any(s in name for s in ("secret", "credential", "password"))
        or (
            path.suffix.lower() in {".json", ".toml", ".yaml", ".yml", ".txt"}
            and re.search(r"(^|[._-])tokens?([._-]|$)", name)
        )
        or name.endswith((".pem", ".key", ".p12", ".pfx", ".lock"))
        or name.startswith(("id_rsa", "id_ed25519"))
    ):
        return False
    text = path.as_posix()
    if any(fnmatch.fnmatch(text, p) or path.match(p) for p in excludes):
        return False
    return path.suffix.lower() in SUFFIXES or name in {"makefile", "cmakelists.txt", "dockerfile"}


def candidate_files(
    root: Path, excludes: tuple[str, ...], runner: CommandRunner | None = None
) -> list[Path]:
    try:
        paths = git(
            ["ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "."],
            cwd=root,
            runner=runner,
        )
        candidates = [Path(p) for p in paths.split("\0") if p]
    except DrillError:
        if runner:
            runner.check_active()
        if any((parent / ".git").exists() for parent in (root, *root.parents)):
            # A failing Git command must not silently bypass ignore rules.
            raise
        # Also supports an ordinary source directory without a .git directory.
        candidates = []
        for parent, dirs, files in os.walk(root, followlinks=False):
            if runner:
                runner.check_active()
            dirs[:] = [
                d for d in dirs if d not in SKIP_DIRS and not (Path(parent) / d).is_symlink()
            ]
            for file in files:
                candidates.append((Path(parent) / file).relative_to(root))
            if len(candidates) >= 20000:
                break
    return [p for p in dict.fromkeys(candidates) if allowed(p, excludes)]


def collect_context(
    root: Path,
    project: Project,
    rng: random.Random,
    budget: int,
    focus: str = "",
    runner: CommandRunner | None = None,
) -> Context:
    candidates = candidate_files(root, project.exclude, runner)
    rng.shuffle(candidates)
    terms = re.findall(r"[a-zA-Z][a-zA-Z0-9_]{2,}", focus.lower())
    candidates.sort(key=lambda p: -sum(t in p.as_posix().lower() for t in terms))
    excerpts: list[Excerpt] = []
    remaining = budget
    for relative in candidates:
        if runner:
            runner.check_active()
        full = root / relative
        # Resolve parent symlinks as well as the final component, and never escape
        # the project. A tracked symlink is not source context.
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or full.is_symlink()
            or not full.resolve().is_relative_to(root.resolve())
        ):
            continue
        try:
            info = full.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > 200000:
                continue
            raw = full.read_bytes()
            if b"\0" in raw:
                continue
            content = raw.decode("utf-8")
        except (OSError, UnicodeError):
            continue
        # Skip entire files containing obvious inline credentials.
        if re.search(
            r"-----BEGIN .*PRIVATE KEY-----|\b(?:ghp_|github_pat_|sk-|AKIA)[A-Za-z0-9_-]{16,}",
            content,
        ):
            continue
        lines = content.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        lines = [line.removesuffix("\r") for line in lines]
        if not lines:
            continue
        matches = [i for i, line in enumerate(lines) if any(t in line.lower() for t in terms)]
        anchor = rng.choice(matches) if matches else rng.randrange(len(lines))
        start = max(0, anchor - 25)
        chosen: list[str] = []
        limit = min(6500, remaining - len(str(relative)) - 100)
        used = 0
        for i in range(start, min(len(lines), start + 100)):
            line = f"{i + 1}: {lines[i]}"
            if used + len(line) + 1 > limit:
                break
            chosen.append(line)
            used += len(line) + 1
        if not chosen:
            continue
        excerpts.append(
            Excerpt(relative.as_posix(), start + 1, start + len(chosen), "\n".join(chosen))
        )
        remaining -= used + len(str(relative)) + 100
        if remaining < 500 or len(excerpts) == 6:
            break
    if not excerpts:
        raise DrillError(
            f"No readable source files found for {project.name}; check path and exclude patterns"
        )
    try:
        revision = (
            git(["rev-parse", "--short", "HEAD"], cwd=root, runner=runner).strip()
            + " (working-tree excerpts)"
        )
    except DrillError:
        revision = "local directory snapshot"
    return Context(project.name, revision, excerpts)
