# Engineer Drill

A terminal study partner and HTTP API for understanding your own projects and becoming a stronger
systems engineer. It mixes project implementation questions with concurrency, C++,
Rust, low-level programming, firmware, and architecture questions. You can add other
topics in the configuration.

Write an answer, ask for a hint or agent feedback, then rate your understanding.
Feedback explains gaps and suggests a follow-up question; your rating schedules the
next review. Project questions include file/line references and expandable source
excerpts, so you can reason from the code without guessing what the agent saw.

## Run

```sh
# Try 18 offline cards without an agent login, external network, or project configuration.
nix run github:Sammyalhashe/engineer-drill -- --demo

# Use your existing Claude Code login for generated questions and feedback.
nix run github:Sammyalhashe/engineer-drill
```

From a checkout, `nix run .` and `nix run .#server` work the same way. The Home Manager
module installs the `engineer-drill` and `engineer-drill-server` commands.

To configure projects declaratively, set this in a Home Manager configuration:

```nix
programs.engineer-drill = {
  enable = true;
  settings = {
    study = {
      topics = [ "concurrency" "c++" "rust" "low-level" "firmware" "architecture" ];
      project_probability = 0.5;
      adaptive = true;
    };
    projects = [
      {
        name = "my-project";
        path = "/home/me/src/my-project";
        features = [ "work queue and shutdown" "memory ownership" "error handling" ];
        exclude = [ "private/*" "fixtures/*" ];
      }
      {
        name = "work-project";
        repo = "git@github.example.com:team/project.git";
        features = [ "event dispatch" "retry behavior" ];
      }
      {
        name = "personal-project";
        repo = "https://github.com/your-user/your-project";
      }
    ];
  };
};
```

Each project must have a unique name and exactly one of `path` or `repo`.
`features` steers random project questions toward particular mechanisms when the
sampled source supports them. Without projects, Mixed mode generates knowledge
questions. Choose a mode, topic, and/or project using the selectors and press Next.

Alternatively, leave Home Manager `settings` empty and manage
`~/.config/engineer-drill/config.toml` yourself. Start from
[config.example.toml](config.example.toml), adjusting the sample project before use:

```sh
mkdir -p ~/.config/engineer-drill
cp config.example.toml ~/.config/engineer-drill/config.toml
$EDITOR ~/.config/engineer-drill/config.toml
```

Relative project paths resolve against the configuration file's directory; `~` works.
GitHub and GitHub Enterprise repository root URLs work over HTTPS or SSH, using your existing
Git credentials. Remote repositories are shallow-cloned to an application cache on
first use. Clone/fetch operations have a separate 900-second timeout, configurable
with `[git] timeout = 900` (1–7200 seconds). Refresh those caches explicitly with
`engineer-drill --sync`. Configure Git credentials and SSH host trust beforehand;
Git commands run without an interactive terminal. Local
checkouts are read in place and never pulled, reset, or written by the application.

## HTTP API and shared TUI backend

Start a headless server from the repository root:

```sh
nix run .#server
# Or, after installation:
engineer-drill serve
# Equivalent executable:
engineer-drill-server
```

The root flake also exposes `nix run .#engineer-drill-server`. The server listens on
`http://127.0.0.1:8765` by default and uses the same configuration and SQLite history
as the TUI. `--config /path/to/config.toml`, `--port 8766`, and `--demo` work with
the server command too. Home Manager installs the commands and can also run the
server as a systemd user service (see below).

The headless server logs to stderr at `INFO` by default. UTC timestamps, request IDs,
methods, route names, response statuses, and durations show when a request arrives
and when it finishes, including while an agent call is still running. Agent calls
log their start, completion, timeout, or exit-code failure; server startup/shutdown
is logged too. Headers, query strings, request/response bodies, prompts, source
excerpts, and raw adapter output are omitted. Question IDs are replaced with `{id}`
in logged routes. Unknown paths appear as `<unknown>`.

```sh
# Show only warnings and errors instead of every request.
nix run .#server -- --log-level warning

# Keep a log file while the initial listening URL stays on stdout.
nix run .#server 2>>engineer-drill.log
```

`--log-level` accepts `debug`, `info`, `warning`, or `error`. The default local TUI
does not enable console logging for its embedded server.

Connect a TUI to that server:

```sh
engineer-drill --server http://127.0.0.1:8765
```

The TUI uses HTTP for all study operations. Running it without `--server` starts
its own loopback server on an available port and stops that server on exit.
That embedded server uses a private random bearer token shared only with its TUI.
Quitting a connected TUI closes its requests; the shared server and any active
agent operation keep running. Server-side configuration, projects, source paths,
agent credentials, and history belong to the machine running the server.

### Shared server with Home Manager

Run one server for several machines, and point each machine's TUI at it. Binding
beyond loopback requires a bearer token, kept in a secret file (e.g. sops-nix) and
never in the Nix store. On a trusted network you can instead set
`allowUnauthenticated = true` (CLI: `--allow-unauthenticated`) and restrict access
with your firewall; browser-origin requests are still rejected.

```nix
# Server (Linux, systemd user service; enable lingering to run without a login).
services.engineer-drill-server = {
  enable = true;
  host = "0.0.0.0";
  tokenFile = "/run/secrets/engineer_drill_api_token";
};

# Clients: `engineer-drill` now always connects to the shared server.
programs.engineer-drill = {
  enable = true;
  server.url = "http://studybox:8765";
  server.tokenFile = "/run/secrets/engineer_drill_api_token";
};
```

The service resolves the agent command from the user's profile, so the agent uses
that user's own CLI configuration. Use `nix run github:Sammyalhashe/engineer-drill -- --demo`
for a local offline session on a client.

For example, using `curl` and `jq` in a second terminal:

```sh
base=http://127.0.0.1:8765
question=$(curl --fail-with-body -sS "$base/v1/questions" \
  -H 'Content-Type: application/json' \
  --data '{"mode":"knowledge","topic":"concurrency"}')
printf '%s\n' "$question" | jq .
id=$(printf '%s' "$question" | jq -r .id)

curl --fail-with-body -sS "$base/v1/questions/$id/answers" \
  -H 'Content-Type: application/json' \
  --data '{"answer":"My explanation of the synchronization and ordering involved."}'
```

`POST /v1/questions` returns an opaque presentation `id`, question text, topic,
hints, and any source references/snapshots. It withholds the model answer. An empty
JSON object uses Mixed mode with all topics/projects. Optional fields are `mode`
(`mixed`, `project`, `knowledge`), `topic`, `project` (configured name), and `exclude`
(a previous presentation ID to avoid immediately repeating that card). Due reviews
are selected before new questions. An unknown `exclude` ID is ignored, allowing a
connected client to continue after the server switches databases.

`POST /v1/questions/{id}/answers` grades the answer against the stored question,
model answer, and original source snapshot. A typical response is:

```json
{
  "id": "the-question-presentation-id",
  "verdict": "partial",
  "is_correct": false,
  "graded": true,
  "feedback": "You identified the lock, but omitted its role in publishing writes.",
  "suggested_rating": "hard",
  "follow_up": "Which operation establishes the happens-before relationship?",
  "model_answer": "The stored model answer and reasoning."
}
```

Verdicts are `correct`, `partial`, or `incorrect`; `is_correct` is true only for
`correct`. Feedback is an agent assessment and can be mistaken. With `--demo`,
answers are explicitly `ungraded`, with `graded: false` and `is_correct: null`;
the model answer is available for self-review.

| Endpoint | Purpose |
| --- | --- |
| `GET /health` | Liveness and API version |
| `GET /v1/settings` | Available topics/projects, adaptive/demo status, request timeout |
| `GET /v1/stats` | Answer counts, trends, gaps, recovered cards, and progress by topic/project/feature |
| `GET /v1/questions/{id}` | Retrieve a question without revealing the answer |
| `POST /v1/questions/{id}/reveal` | Reveal the model answer without an agent call; body `{}` or `{"answer":"draft"}` |
| `POST /v1/questions/{id}/reviews` | Save a manual spaced-repetition rating; body `{"rating":"good"}` with optional `answer` |
| `POST /v1/questions/{id}/follow-ups` | Ask your own follow-up question about a revealed card; body `{"question":"..."}`. The agent answers it, and the Q&A is saved with the card |

Follow-up questions are saved per card, not per presentation. `reveal` and `answers` responses include
the card's `follow_ups` (`question`, `answer`, `at`), so earlier Q&A comes back with the card;
`GET /v1/questions/{id}` never includes them. Asking needs a revealed presentation, works after
rating, and does not affect scheduling. Demo mode returns 409 `agent_required`.

Assessment and scheduling are separate: submit an answer or reveal it before
rating `again`, `hard`, `good`, or `easy`. IDs persist across server restarts.
Revealing with `{}` preserves any previously submitted answer and feedback; supplying
`answer` replaces the saved draft and clears feedback if the draft changes.
Repeating the same rating for a presentation returns the original schedule without
counting twice; changing an already saved rating returns HTTP 409. A presentation
also returns HTTP 409 (`stale_presentation`) if that card has since been reviewed
through another presentation; request another question to continue. Upgrading an
older history preserves completed reviews, but requires refreshing unrated legacy
presentations before rating them. Surrounding answer whitespace is ignored.
Generation and grading can take as long as the configured Git/agent timeouts. The server serializes
study operations and returns HTTP 503 with `Retry-After: 1` when busy. Health and
settings remain available. Errors use `{"error":{"code":"...","message":"..."}}`.
POST requests require JSON and are limited to 128 KiB; answers to 20,000 characters.

For authentication, set `ENGINEER_DRILL_API_TOKEN` in the server and TUI environments,
and send `Authorization: Bearer <token>` from other clients. `--token-env NAME`
selects another environment variable. Binding beyond loopback with `--host` requires
a token. The built-in server speaks HTTP; use an SSH tunnel or a TLS proxy for
remote transport. Browser origins are rejected and CORS is disabled. One server is
one learner's history; it does not provide accounts or per-user isolation.
An authenticated TLS proxy can preserve its public Host header. Without a token,
loopback requests must use a localhost/loopback Host header.

## Controls and review behavior

| Control | Action |
| --- | --- |
| Ctrl+N | Next question / skip |
| F1 | Reveal the next hint |
| Ctrl+Enter | Request feedback on your answer |
| Ctrl+R | Reveal the model answer without an agent call |
| Alt+1 / 2 / 3 / 4 | Rate Again / Hard / Good / Easy |
| Ctrl+S | Show progress, trends, recent results, and suggested practice |
| Ctrl+Q | Quit; cancel owned local agent/Git work |

All actions also have buttons. Some terminals do not distinguish Ctrl+Enter from
Enter; use the Feedback button there. Use the source disclosure to inspect the
snapshot for project questions. Changing filters takes effect on the next question.
Feedback sends your answer to the configured agent. Reveal and rating actions also
save the current draft to the study server.
After revealing, type your own follow-up question in the box below the ratings and
press Enter (or Ask). The agent answers it, and the Q&A is saved with the card, so it
reappears the next time that card is revealed. Asking still works after rating.

Due reviews matching the current filters come first; otherwise a new question is
generated. Mixed mode chooses project vs. knowledge according to
`study.project_probability` (default 0.5). The agent sees up to 12 recent questions
from the selected topic or project to reduce repetition. Reviews preserve their original source excerpts even after code
changes. The UI shows the snapshot revision; generate another question for current code.
Project questions with All topics use the `project` topic; selecting an explicit
topic asks about that topic in the sampled project code.

Ratings are manual and feedback is advisory. Again schedules a review in 10 minutes;
the first Hard/Good/Easy intervals are 1/2/4 days. Subsequent successful reviews
multiply the previous interval by 1.2/2.3/3.2, up to one year. This is a simple
interval scheduler, not an implementation of FSRS or a calibrated mastery score.
Skipping leaves a card due and does not record a review. A card can be rated once per
presentation. In offline demo mode, once all selected cards are scheduled in the
future, additional practice reuses the deck without creating duplicate cards.

History, answers, feedback, and question snapshots are stored locally in
`$XDG_DATA_HOME/engineer-drill/study.sqlite3` (default
`~/.local/share/engineer-drill/study.sqlite3`). The demo uses `demo.sqlite3` separately.
Remote clones live under `$XDG_CACHE_HOME/engineer-drill`. No history is committed to
this repository. Requesting feedback, revealing an answer, or saving a rating persists
the answer you send with that action. Quitting or skipping discards edits that have
not been sent. SQLite history is not encrypted.

## Learning with you

Every submitted answer and agent assessment is saved, including retries and answers
you never give a manual rating. Your progress uses the **first graded answer per
presentation** of a card, so correcting an answer after feedback does not inflate
your accuracy. A later presentation is a fresh opportunity to demonstrate improvement.
Draft edits and reveals do not erase earlier assessments. Self-ratings determine
review scheduling and are reported separately from agent-assessed correctness.

Press **Ctrl+S**, run `engineer-drill --stats`, or request `GET /v1/stats` to see:

- Correct, partial, and incorrect first answers by topic, project, and configured feature.
- Cards whose latest first answer needs work, and previously missed cards now answered correctly.
- Improving, steady, or declining correctness trends, recent results and feedback,
  and suggested areas to revisit.

Trends require at least six first graded answers in an area. They compare two
adjacent, equally sized windows of up to ten answers each; a change of at least
20 percentage points counts as improving or declining. Smaller samples explicitly
show insufficient history. Agent grades are advisory, and question difficulty varies;
these are practice indicators rather than calibrated measures of mastery.

Adaptive practice is enabled by default with `[study] adaptive = true`. After due
reviews, new questions favor topics, projects, and features where recent answers
show gaps. Strong and unseen areas remain eligible. The agent receives a bounded
summary and up to five relevant first-answer assessments from the selected topic
or project/feature. Repeated gaps prompt fresh examples of the mechanism; consistently
strong recent answers prompt deeper reasoning, edge cases, and tradeoffs. When no
agent grades exist in an area, self-ratings provide a clearly labeled fallback.
Your chosen filters and the project/knowledge probability still apply. This
personalizes new generation without changing the manual spaced-repetition schedule.

Set `adaptive = false` to use uniform selection and omit learning history from
generation prompts while keeping saved history, progress reports, and scheduled reviews.
Demo answers remain ungraded and use a separate database.

Progress persists across application and server restarts in the SQLite database
described above. For a backup, stop application/server processes and copy the
`engineer-drill` data directory, or use SQLite's backup command on a running database.
Existing stored assessments are imported automatically on upgrade, with imported
results identified in the API. Older versions retained only the latest answer per
presentation/review, so overwritten older attempts cannot be recovered. Project
history is tied to its configured name and path/repository identity; changing that
identity starts a separate project history while preserving the old records.

## Agent setup and portability

The default command is Claude Code in print mode, using your existing authentication.
It disables tools and MCP servers for these calls, runs from a fresh temporary
directory, and requests no CLI session persistence. The application itself reads the
project snippets. You do not need to grant an agent write access to your checkout.
The CLI's user-level configuration and hooks may still apply.

There is no hard-coded service, model name, or API key in the backend.

To let clients choose between models, name them under `[agent.models]`. Each request
may send `"model": "<name>"` (questions, answers and follow-ups); `GET /v1/settings` lists
`models` and `default_model` (`agent.default_model`, else the first). The chosen identifier
is appended to `agent.command` through `agent.model_args` (default `["--model", "{model}"]`).
An unknown name is rejected with 400 `invalid_model`. Without `[agent.models]` the command
is unchanged.
Install and authenticate Claude Code as usual, or substitute
an adapter:

```toml
[agent]
command = ["/absolute/path/to/my-study-adapter", "--model", "my-model"]
timeout = 180
```

`command` is an argv array, executed directly without a shell. Relative executables
and adapter file arguments must be on PATH or use absolute paths because the working
directory is temporary. The adapter reads the entire prompt from stdin and writes
exactly one JSON object to stdout. Log diagnostic output to stderr; exit nonzero on
failure. The prompt contains instructions, the expected schema, and JSON input data.
Generation input also includes `learning_history` (or `null` when adaptation is
disabled): a summary with `practice_goal` and a bounded `recent_attempts` list of
question, verdict, feedback, follow-up, and feature. It omits saved learner answers
and source snapshots from past attempts. Adapters can ignore this optional input.
An adapter may call Codex, a local model, or an OpenAI-compatible API using its own
credentials. An interactive-only command needs a noninteractive wrapper.

Question response:

```json
{
  "question": "What establishes happens-before in this queue?",
  "answer": "A model answer, including reasoning and tradeoffs.",
  "hints": ["Look at the producer's publication step."],
  "references": [{"path": "src/queue.rs", "start_line": 12, "end_line": 20}]
}
```

Knowledge questions require `references: []`. Project references must lie entirely
inside a supplied excerpt; the application rejects invented locations. This checks
locations, not the semantic correctness of the agent's answer.

Feedback response:

```json
{
  "verdict": "partial",
  "feedback": "What was right, what was missing, and a practical next step.",
  "suggested_rating": "hard",
  "follow_up": "What changes if the load is relaxed?"
}
```

`verdict` must be `correct`, `partial`, or `incorrect`. Older adapters that omit it
are supported by deriving it from `suggested_rating`: Again → incorrect, Hard →
partial, Good/Easy → correct.

The agent receives bounded excerpts (up to six files and about 28,000 source
characters by default), not a full repository index. File selection and excerpt
locations vary and configured feature terms influence selection. Large files,
binary data, ignored files in Git repositories, common generated directories,
symlinks outside the root, and common secret filenames/key patterns are skipped.
Use project `exclude` globs for additional files. This is a sampling and exclusion
heuristic, not a secret scanner. Supplied code, your submitted answers, and relevant
historical questions/feedback used for adaptive practice go to the
configured agent provider. Keep work projects on your approved work backend.

Useful commands:

```sh
engineer-drill --doctor                  # Config/executable/path checks; no agent call
engineer-drill --mode project --project my-project
engineer-drill --mode knowledge --topic rust
engineer-drill --stats                   # JSON progress report
engineer-drill --config /path/to/config.toml
engineer-drill --sync                    # Refresh remote caches; leaves local projects alone
```

## Use from another flake

```nix
inputs.engineer-drill = {
  url = "github:Sammyalhashe/engineer-drill";
  inputs.nixpkgs.follows = "nixpkgs";
};
```

Import `inputs.engineer-drill.homeManagerModules.default` into Home Manager and set
`programs.engineer-drill.enable = true`. You can also install
`inputs.engineer-drill.packages.${system}.default` or use the default overlay.
Linux and macOS on x86_64 and aarch64 are supported by the flake.

## Development and checks

```sh
# Builds the package and runs its tests.
nix flake check

# From this directory:
nix develop
python -m unittest discover -s tests -v
ruff check src tests
python -m engineer_drill --demo
```

For a Python-only environment: Python 3.11+ and `pip install -e .` are sufficient.
The tests exercise configuration, Git-ignore/source filtering, source citation
validation, command adapters, process cancellation/timeouts, review persistence and
scheduling, filters, and headless TUI interactions. They make no live AI or remote
repository calls. They also exercise real localhost HTTP requests, authentication,
grading adapters, retry-safe ratings across restarts, shared-server TUI sessions,
installed-style CLI workflows, and process cleanup on terminal hangup.
Learning regressions cover immutable retries, first-answer trends and recovery,
legacy imports, restart persistence, scoped history, adaptive selection, and the
progress screen in a small terminal.
