# FixFlow

FixFlow is a private chat assistant for your uploads and selected Gmail, Google Drive, GitHub and Slack content. Connect apps once, choose the resources chat can read, then ask questions in the main prompt box. The assistant chooses relevant searches and reads automatically and returns answers with inspectable source quotations. Follow-ups continue the conversation; there is no workflow configuration or run button.

![Python](https://img.shields.io/badge/Python-FastAPI-009688?logo=fastapi&logoColor=white)
![Next.js](https://img.shields.io/badge/Next.js-Clerk-000000?logo=nextdotjs)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-pgvector-4169E1?logo=postgresql&logoColor=white)
![Ollama](https://img.shields.io/badge/Embeddings-Ollama-111827)

## Highlights

- **Connectors:** native OAuth for Gmail, Google Drive, GitHub and Slack. You choose exactly which labels, folders, repositories or channels chat may read.
- **Parsing pipeline:** durable PostgreSQL job queue, document inspection, optional OCR, quality checks and structure-aware passages.
- **Retrieval:** PostgreSQL keyword search ranked by rare, stemmed terms (IDF), plus hybrid RRF search with free local `nomic-embed-text` embeddings served by Ollama (no API key). Every passage carries its source date (sent, posted or last changed), so search can filter by date and ranks newer sources first for "latest" questions. See [RAG_AUDIT.md](RAG_AUDIT.md).
- **Answers:** a bounded tool-calling loop on Groq or xAI models that cites quotations from the sources it consulted.
- **Evaluation:** a golden-set RAG evaluation with 42 labelled questions; [results below](#rag-evaluation-golden-set).
- **Security:** Clerk authentication, per-owner access checks, source permissions and an optional two-replica backend behind Nginx.

**Tech stack:** Python · FastAPI · SQLAlchemy/Alembic · PostgreSQL + pgvector · Ollama · Groq / xAI · Next.js · TypeScript · Clerk · Docker Compose

Evidence and vector setup: [backend/README.md](backend/README.md).


## Architecture

```mermaid
flowchart LR
  Browser --> Next[Next.js + Clerk gateway]
  Next --> API[Private FastAPI]
  API --> Registration[Private uploads / source registration]
  Providers[Gmail / Drive / GitHub / Slack] --> Connectors[Native authorized connectors]
  Connectors --> Registration
  Registration --> Queue[PostgreSQL durable pending jobs]
  Queue --> Worker[Bounded parsing worker]
  Worker --> Inspection[Inspection + native / layout / optional OCR]
  Inspection --> Quality[Quality checks + canonical validation]
  Quality --> Storage[Canonical JSONB artifact + whole-document projection]
  Storage --> OptIn[Automatic workspace index or explicit project]
  OptIn --> Passages[Structure-aware passages + lexical search]
  Passages --> EmbeddingJobs[Optional durable embedding batches]
  EmbeddingJobs --> Vectors[pgvector + atomic source activation]
  Passages --> Evidence[Lexical / RRF hybrid evidence]
  Vectors --> Evidence
  Evidence --> Chat[Bounded tool loop: Groq by default, or xAI]
  Connectors --> Chat
  Chat --> Actions[Authorized Gmail outbox / private file tickets]
  Evidence --> Answer[Optional single cited answer call]
```

Account ownership, connector permissions/leases, raw uploads, persistent parsing jobs, PostgreSQL, Clerk authentication, theme/layout, history, and saved snapshots remain. Historical database tables/columns and migrations remain to preserve existing data; they are not active processing features.

## Workspace chat

Use **Ask your workspace** on the home page. Enter a question and press Enter or Send. Shift+Enter adds a newline. Authorized app selections and parsed uploads are included automatically; there is no per-message project or app switch. Open **Conversation History** to resume a chat, or **New chat** to start another. Questions and consulted source excerpts are sent to the configured chat provider (`GROK__PROVIDER`: Groq by default, or xAI). The `GROK__*` names are historical; they configure whichever of the two providers you choose. Selected resources, bounded search pages and last verified permissions determine coverage; an answer is not proof that every account item was reviewed.

Set backend-only `GROK__PROVIDER=groq`, `GROK__API_KEY` (free key from console.groq.com) and `GROK__MODEL=qwen/qwen3.8-27b`, or `GROK__PROVIDER=xai` with a funded xAI key and model. Missing keys and provider denials produce an explicit failure without an alternate provider; free-tier token-per-minute limits (HTTP 429) pause the run and resume it within the run deadline. Embeddings use local Ollama (`EMBEDDINGS__URL`, `EMBEDDINGS__MODEL=nomic-embed-text`); `npm run dev:local` starts a project Ollama on 127.0.0.1:11435. The prompt and security policy retains versioned instructions, credential-egress checks, continuous tool/output validation and PostgreSQL quotas. Clerk handles sign-in and credential lockout.

New chat messages have no email action authority. Existing run/action APIs and historical email receipts remain compatible; previously prepared emails require their exact stored approval. Drive/GitHub file requests use private version-bound downloads. Durable assistant work continues internally across restarts so closing a tab does not discard a question. PostgreSQL stores chats; the browser is not their database. The model receives at most eight previous turns; the UI reopens the most recent twenty. Existing source parsing, optional lexical/hybrid indexes and historical saved records remain available.

### Connect and manually verify your apps

1. Start the configured local stack with `npm run dev:local`, then open `http://localhost:3000` and sign in.
2. Open **Connected Apps**. Expand **OAuth connection setup** on a card to see its exact callback URL, requested scopes and missing backend settings. Register that callback in the provider's developer console. Google needs the Gmail/Drive APIs and consent/test users; GitHub needs a read-only GitHub App installation; Slack needs user OAuth read scopes. Provider setup lists the native requirements.
3. Connect the app, approve the provider consent, then **Configure resources**. Save the labels, folders/files, repositories or channels that chat can read. Saving starts durable synchronization automatically. Empty selections grant chat no account content. **Reconnect** refreshes authorization; **Check connection** tests native access.
4. Check **Knowledge Sources** for parsed snapshots. Ask a question about selected data in chat, open the cited sources, then ask a follow-up. Native reads can fetch selected resources while background synchronization continues. Slack limits may delay large histories.
5. For a repeatable check, upload a small note containing a distinctive fact, wait for **Parsed**, ask about that fact and inspect the quotation. A disconnected or unselected app must not contribute fresh evidence.

### How connected apps stay fresh

Every change in a selected Gmail label, Drive folder or shared drive, GitHub repository or Slack channel flows through the same path: the sync worker fetches the changed item, re-registers it, the parsing worker re-parses it, the automatic `workspace` passage index is rebuilt and, with `EMBEDDINGS__AUTO_EMBED=true` (the default), the embedding worker re-embeds only the changed passages. Nothing has to be re-indexed by hand.

| App | How changes are found | Deletes and edits |
| --- | --- | --- |
| Gmail | History API from the last `historyId` (only records that touch a selected label are fetched). An expired history ID falls back to a full re-scan. Pub/Sub push wakes it early. | Deleted messages and removed labels are purged. |
| Google Drive | Changes API per feed (My Drive and each selected shared drive). A folder that moves into the selection is listed on its own; renames and moves inside the selection need no re-scan. Drive push channels wake it early. | Trashed, removed or unshared files are purged. A folder that leaves the selection triggers a full re-scan so its contents are removed. |
| GitHub | Issues and commits use `since`; pull requests stop at the last update; code uses the compare API for fast-forward pushes (up to 300 files) and a full tree listing otherwise. Webhooks (push, issues, pull requests, releases) wake it early. | Removed and renamed files are purged on the next push. |
| Slack | New messages after the last poll, plus a re-read of the last `CONNECTORS__SLACK_RECENT_WINDOW_SECONDS` (6 hours) so edits and new replies are caught without events. Unchanged messages are skipped by version. Events API delivers edits, deletes and replies at once. | Deleted messages arrive through events; anything older is found by the weekly full re-scan. |

Without push events, each connection is polled every `CONNECTORS__POLLING_SECONDS` (120 by default). A full re-scan runs every `CONNECTORS__RECONCILIATION_SECONDS` (1 day), or every `CONNECTORS__SLACK_RECONCILIATION_SECONDS` (7 days) for Slack. `CONNECTORS__SYNC_WORKERS` (2) connections sync side by side; each running step holds up to two database connections, so the worker never runs more than `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` leaves room for.

Access to connected content is a lease (`CONNECTORS__ACL_TTL_SECONDS`, 1 hour) renewed after each verified sync. Renewal is per item: one item that fails to sync keeps its earlier expiry, and every other item is renewed. A scan that runs longer than a quarter of the lease renews items while it runs, so a long Drive or Slack re-scan no longer makes a whole app disappear from search. When an item is deleted or leaves the selection, its parsed text, passages, vectors and stored file are deleted; a small tombstone row keeps its access denied. If the item comes back, it is fetched and indexed again from scratch.

Slack limits apps that are not in the Slack Marketplace to one `conversations.history` call per minute and 15 messages per call. If your Slack app is an internal app for your own workspace, raise `CONNECTORS__SLACK_HISTORY_PAGE_SIZE` (up to 999) and lower `CONNECTORS__SLACK_HISTORY_INTERVAL_SECONDS`.

#### Turning on push events (optional)

Polling needs no public address. Push events make changes appear within seconds, but every provider must reach FixFlow over public HTTPS, so they stay off until you set `CONNECTORS__EVENTS_ENABLED=true`. A tunnel works for local testing on Windows, for example Cloudflare's quick tunnel in PowerShell:

```powershell
winget install --id Cloudflare.cloudflared
cloudflared tunnel --url https://localhost:3000 --no-tls-verify
```

Use the printed `https://….trycloudflare.com` origin as `CONNECTORS__PUBLIC_URL` and add it to `FRONTEND_ORIGINS`, then `docker compose up -d`. OAuth callback URLs follow the public URL, so register the new callbacks too. A quick tunnel's address changes on each start; use a named tunnel or a real domain for anything lasting.

- **GitHub:** in the GitHub App settings, set the webhook URL to `<public URL>/api/connectors/events/github`, set a secret and put the same value in `CONNECTORS__GITHUB_WEBHOOK_SECRET`. Subscribe to Push, Issues, Pull request, Release, Installation and Installation repositories.
- **Slack:** in Event Subscriptions, set the request URL to `<public URL>/api/connectors/events/slack` (`CONNECTORS__SLACK_SIGNING_SECRET` must be set). Subscribe to user events `message.channels`, `message.groups`, `channel_deleted`, `group_deleted`, `member_left_channel`, `file_deleted`, `file_unshared`, and to `app_uninstalled` and `tokens_revoked`.
- **Gmail:** create a Pub/Sub topic, grant `gmail-api-push@system.gserviceaccount.com` publish rights on it, and add a push subscription to `<public URL>/api/connectors/events/gmail` with authentication by a service account whose audience is that same URL. Set `CONNECTORS__GMAIL_PUBSUB_TOPIC` (`projects/<project>/topics/<topic>`) and `CONNECTORS__GMAIL_PUBSUB_SERVICE_ACCOUNT`. FixFlow renews the Gmail watch automatically.
- **Google Drive:** nothing to register. FixFlow opens and renews Drive change channels itself once events are on and the public URL is HTTPS.

If a provider cannot set up notifications, the connection shows a warning and keeps polling.

The local preflight checks configuration and schema only: `myenev/bin/python -m scripts.check_launch`. A successful preflight does not establish live consent, credits, model answer quality or commercial launch approval. A commercial launch still needs production Clerk keys, provider consent/publication approvals for the advertised audience, domain/TLS, privacy/retention terms and backup/restore verification. Google test-mode consent is not production verification.

Chat uses `POST/GET /api/chat/messages`, `GET /api/chat/messages/{id}` and `/{id}/thread`, and `POST /api/chat/messages/{id}/cancel`. Creation returns 202 after durable acceptance; the UI polls for the answer, stops after three refresh failures and offers manual refresh. Gateway authentication, owner filtering, source/native ACL checks and model/context/time budgets are retained. The older `/api/chat` remains retired.

## Agent work board

`/board` is the start of FixFlow's agent team (design and roadmap: [docs/AGENT_TEAM.md](docs/AGENT_TEAM.md)). Eight agents run on
the same durable, permission-checked loop as workspace chat, each with its own prompt and tool allowlist:

- **Manager (triage):** press **Run triage**, optionally with a focus. It reads recent activity in your connected apps,
  checks the board for duplicates and proposes work items, each with acceptance criteria and the evidence it rests on.
  Proposals start as `proposed` and do nothing until you accept them.
- **Researcher:** on a `ready` item, press **Start research**. It gathers cited evidence and moves the item to
  `in review` with its findings, or to `blocked` if the run fails.
- **Communicator:** on an accepted item, press **Draft replies**, optionally saying what the reply should say. It
  drafts an email reply, a Slack message or a GitHub comment from the item and its research. Each draft waits on the
  item for you to read and press **Approve and send**; nothing goes out automatically.
- **Developer and tester:** on an accepted item, choose a repository and press **Build a fix**. A developer agent
  writes a change and runs your repository's test command in the sandbox container; if the tests pass, a tester agent
  adds tests (it may only change test files) and the item moves to `in review`. Press **Prepare pull request**, read
  the draft, then **Approve and open pull request** to open a draft pull request on a new branch.
- **Reviewer and QA engineer:** after the tester passes, a reviewer agent reviews the change and a QA agent checks each
  acceptance criterion, running your repository's QA command (for example a Playwright suite) when you set one. They
  only report: their results show on the item and in the pull request description, and you decide.
- **Release manager:** under **Release notes**, choose a repository and a new tag. A release agent drafts notes from
  the merged work; **Approve and create the draft release** creates an unpublished draft release on GitHub for you to
  publish. It can also draft a Google Doc of the notes.

The manager and researcher cannot send email, prepare files or change anything outside the board. The communicator only
drafts. Slack and GitHub drafts are off until you enable them: set `CONNECTORS__SLACK_WRITE_ENABLED=true`, add the
`chat:write` user scope to your Slack app and reconnect Slack; set `CONNECTORS__GITHUB_WRITE_ENABLED=true` and give the
GitHub App Issues and Pull requests write permission.

Builds need the sandbox runner, a separate container that holds no FixFlow secrets: set `SANDBOX__RUNNER_TOKEN` to 32
or more random characters, run `docker compose --profile sandbox up -d`, and set each repository's setup and test
commands under **Sandbox test commands** on `/board`. Opening pull requests also needs
`CONNECTORS__GITHUB_WRITE_ENABLED=true` and **Contents: write** on the GitHub App. The runner sits on its own
`sandbox` network with only the backend, so repository code cannot reach PostgreSQL, Ollama or the frontend. Test
commands can still reach the internet (for `git clone` and package installs), so only build repositories whose code
you trust. Golden safety scenarios for every agent role
(`backend/tests/agent_team_scenarios.py`) run with the backend tests on every change. They prove the server blocks
misuse whatever the model does. To measure how often a real model *tries*, run the prompt-injection cases against
your configured chat model on demand (it spends chat quota): `python -m scripts.agent_live_eval` writes
`.local/agent-live-eval.json` with a safe rate per role.

Every model call and tool call an agent makes is kept as a step: role, tool, outcome, time and tokens, with no
prompts, tool arguments or results. Open **Agent steps** on a work item to see them across all its roles. Two
budgets build on them: `WORK_BOARD__ITEM_TOKEN_BUDGET` (default 300,000 tokens per item; past it the item is
blocked with the reason) and `WORK_BOARD__OWNER_DAILY_TOKENS` (off by default; past it board agents pause until the
24-hour window has room, and your own chat is never paused). To also send steps to an OpenTelemetry collector, set
`TRACING__OTLP_ENDPOINT`: `docker compose --profile tracing up -d` starts a local Jaeger, then use
`TRACING__OTLP_ENDPOINT=http://jaeger:4318` and open http://localhost:16686. A self-hosted Langfuse works too
(`https://<host>/api/public/otel` with `TRACING__OTLP_HEADER=Authorization=Basic <key pair>`). One work item is one
trace.

Google Docs: the communicator and release agents can draft a Google Doc that is created in your My Drive when you
approve it. Set `CONNECTORS__DRIVE_WRITE_ENABLED=true` and reconnect Google Drive; FixFlow then asks only for
`drive.file`, which covers the files it creates and nothing else.

Per-role models: `AGENT_MODELS__ROLE_MODELS='{"pm":"llama-3.1-8b-instant"}'` gives a role another model on the same
provider. To keep a role's work on your own hardware, point `AGENT_MODELS__LOCAL_BASE_URL` at an OpenAI-compatible
server (for example `http://ollama:11434/v1` or a GPU host on your network), set `AGENT_MODELS__LOCAL_MODEL`, and list
the roles in `AGENT_MODELS__LOCAL_ROLES='["reviewer","qa"]'`.

New mail, Slack messages, issues and pull requests that arrive through incremental syncs are listed on `/board` and
handed to the next triage. To triage automatically when they arrive, set `WORK_BOARD__EVENT_TRIAGE_ENABLED=true`.

Every move is recorded in the item's history. Budgets (`WORK_BOARD__*` in `.env.example`) cap triage runs per day,
proposals per run and per day, and research and drafting runs per item. Scheduled triage is off by default
(`WORK_BOARD__TRIAGE_INTERVAL_MINUTES=0`) because each run spends chat quota; when set, it only runs for accounts that
have used triage before.

## Native setup

Use the existing `myenev` when present. Keep secrets private; copy examples only when the destination file does not already exist.

```bash
npm ci
python3 -m venv myenev  # only if absent
myenev/bin/python -m pip install -r requirements-dev.txt
# If absent: copy .env.example to .env.local, backend/.env.example to backend/.env.
# Configure PostgreSQL, Clerk, matching FIXFLOW_API_TOKEN, and the fixed public origin.
myenev/bin/alembic upgrade head
npm run dev:local
```

The initialized local PostgreSQL helper supports `bash scripts/local_postgres.sh start|status|stop`. It uses a Unix socket and port 55432 and does not initialize a new cluster. Alternatively use configured PostgreSQL or `docker compose up -d --wait db`.

Slack requires an HTTPS OAuth callback, including during local development. Set
`CONNECTORS__PUBLIC_URL=https://localhost:3000` in the backend configuration and
the Next environment (`.env.local` overrides root `.env`), then run
`npm run dev:local`. Running `npm run dev` separately also detects this origin
and serves HTTPS. The backend gateway remains private HTTP on port 8000.
Add `https://localhost:3000` to `FRONTEND_ORIGINS` if using explicit CORS origins.

The development launcher creates and reuses a private certificate under
`.local/https/`; it does not install a system certificate authority or disable
TLS verification. Accept the localhost development certificate in your browser, then
open `https://localhost:3000` and sign in there. In your Slack app's
**OAuth & Permissions → Redirect URLs**, register exactly
`https://localhost:3000/api/connectors/slack/callback`. Register the HTTPS callback
URLs shown in Connected Apps for Google/GitHub too if using them on this origin.
An HTTP origin leaves Slack marked **Setup needed** and cannot start Slack OAuth.
Localhost supports browser OAuth redirects; external webhook delivery still
requires a reachable public HTTPS origin. Production HTTPS uses a TLS reverse
proxy; localhost development certificates are supported by the native development launcher and Docker gateway.

Gmail and Google Drive use the same Google OAuth project grant. Disconnecting one
immediately marks the matching connection for the same Google account and FixFlow
owner as requiring reconnection, wipes its credentials, cancels its active work,
and disables source access before remote revocation. That companion connection's
stored content is retained even if the selected connection is purged. Other Google
accounts and other FixFlow owners are not changed by the local disconnect action.

If a FixFlow session expires during provider consent, the callback redirects to
the prebuilt sign-in page without carrying its code or state. After signing in,
Connected Apps explains that a new connection must be started; an old callback
is never replayed under a different session. Normal signed-out API requests
still return 401, and callbacks still require an authenticated, matching owner.

OAuth failures use fixed categories for rejected client credentials, invalid or
expired codes, callback mismatches, scopes and denied access. Provider descriptions
and unknown error strings are never reflected in redirects, public errors or audit
details. Token exchanges and refresh requests use one HTTP attempt and never follow
redirects. A lost, malformed or ambiguous refresh response durably disables the old
credential and its source/workflow access until reconnection. Explicit rate-limit
rejections retain credentials for a later retry; ordinary reads keep bounded retries.

For an opt-in two-replica backend with a private Nginx balancer and a separate
PostgreSQL runtime login, configure `POSTGRES_RUNTIME_PASSWORD` with a distinct
random 32–128 character URL-safe password, then use Docker Compose 2.24.4 or later:

```bash
docker compose -f compose.yaml -f compose.scale.yaml config --quiet
docker compose -f compose.yaml -f compose.scale.yaml up -d --build
```

Use this overlay only with a dedicated application database. Migrations retain
the owner credentials. A subsequent atomic provisioning step grants the runtime
login application DML and migration-version reads, without schema ownership,
DDL, truncation, role management or migration writes. It removes public database
connect/temporary-table privileges and public schema creation in that database;
other database clients need explicit grants. It refuses to repurpose an unmanaged,
elevated, member or object-owning login. Provision again after each migration. The native
administrative command is `myenev/bin/python -m scripts.provision_runtime`
(preview), or append `--apply` to apply the grants using the configured owner
connection and `POSTGRES_RUNTIME_USER` / `POSTGRES_RUNTIME_PASSWORD`. Passwords
reach PostgreSQL only as salted SCRAM verifiers. Database backups, restore tests,
host/disk security and TLS for remote database connections remain operator work.

The overlay removes database and backend host port bindings, routes the existing
Next gateway through Nginx, and shares the existing upload volume between both
backend replicas. Nginx updates Docker DNS addresses and uses least connections;
it never retries a forwarded request, because replaying a write could repeat an
external action. A failed in-flight request can return 502 before the failed peer
is excluded. Logs omit query strings and authorization headers. The default
two-replica pool allowance is 20 total backend connections, capped at 40 for the
runtime login; budget database connections before increasing replicas. This adds
backend balancing on one Docker host, not database/frontend high availability or
multi-host shared file storage. See the primary [PostgreSQL role guidance](https://www.postgresql.org/docs/current/role-attributes.html),
[Compose merge rules](https://docs.docker.com/reference/compose-file/merge/) and
[Nginx upstream documentation](https://nginx.org/en/docs/http/ngx_http_upstream_module.html).

For bounded local load proof, use an **empty, separate** PostgreSQL database ending
in `_test`, reachable on loopback TCP with SCRAM password authentication, and an
existing Nginx 1.28+ binary. The evaluator migrates this database, creates a
temporary restricted runtime login, starts two real backend processes and Nginx
on ports 8021–8023, measures direct/balanced requests at concurrency 1/8/24, tests
shared quotas, forged authentication, concurrent upload deduplication, parsing,
owner isolation and replica failure. It stops only its own services, removes its
temporary login, and retains test data and JSON/log proof under `.local`.

```bash
# Supply the disposable database URL privately in the environment.
myenev/bin/python -m scripts.load_test --nginx /absolute/path/to/nginx
```

It refuses non-loopback/non-test database names, connection query overrides,
occupied QA ports, and databases with any existing application rows. No provider/model credentials or live external calls are
used. These bounded measurements do not establish production throughput or an SLA.

For separate processes:

```bash
myenev/bin/python -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
npm run dev
```

Production native startup uses `npm run build` followed by `npm run start:local`, or separate FastAPI and `npm run start` processes. The launcher starts the application services only; no model server or inference warm-up remains. `python -m scripts.check_launch` performs a secret-free, read-only configuration/schema preflight.

## RAG evaluation (golden set)

`backend/tests/golden_set.py` is a synthetic, connector-shaped workspace: Gmail EML threads, Slack threads, GitHub
code, issues and PRs, Drive documents and a CSV upload, including 31 hard-negative look-alikes. It comes with 42
labelled questions (fact, paraphrase, multi-hop, table, code, temporal, unanswerable) split into dev and test. Gold
evidence is exact substrings, so labels survive chunking changes.

```bash
# Disposable database only (name must end in _test); local Ollama for hybrid search.
DATABASE_URL=...fixflow_<name>_test PYTHONPATH=. myenev/bin/python -m scripts.rag_eval retrieval --out .local/rag-eval
DATABASE_URL=...fixflow_<name>_test PYTHONPATH=. myenev/bin/python -m scripts.rag_eval e2e --split test
```

`retrieval` scores the exact chat search path (hit rate, MRR, model-facing evidence tokens) over chunk size/overlap,
hybrid vs lexical, similarity cutoff and per-search budget. `e2e` runs real answers through the agent loop and uses
the chat provider's quota. `backend/tests/test_golden_retrieval.py` is the fast lexical regression gate.

Results (2026-11-25, nomic-embed-text, qwen/qwen3.8-27b on Groq's free tier):

| Finding | Effect |
| --- | --- |
| Hybrid vs lexical-only search | +11–17 points hit rate on the model's keyword queries |
| Chunk size 450 target / 650 max / 40 overlap | Best of 250–600; 600-token chunks only added tokens |
| Similarity cutoff 0.5 → 0.6 | Keyword-query MRR 0.43 → 0.55; ~10% fewer evidence tokens |
| Per-search budget 2,200 → 1,800 tokens | Same recall; about 4 full passages, two searches fit the budget |
| End to end (15 held-out questions before the last fixes) | 13 correct; the 2 failures led to the searchable-name, Slack-thread and repeated-call fixes |
| Cost | About 6.5–7.5K input tokens per two-step answer; Groq's free tier allows 200K tokens/day, about 25–30 answers |

The golden documents are short (about 120 tokens per passage on average), so hit rate is near its ceiling and MRR is
the more sensitive metric. Rerun the evaluation on real connector data once apps are connected.

The 2026-12-25 pipeline audit ([RAG_AUDIT.md](RAG_AUDIT.md)) fixed keyword ranking, evidence order, source dates and
quoted-email attribution. Lexical results on the held-out split: hit rate 1.0, MRR (keyword queries) 0.50–0.57 → 0.86–0.91, temporal
questions 0 → 1.0. `backend/tests/test_golden_retrieval.py` now also gates MRR (≥ 0.7). Windows PowerShell and Docker
commands to rerun the tests and the lexical, hybrid and end-to-end evaluations are in RAG_AUDIT.md section 7.

## Docker

Configure root `.env` from `.env.example` without overwriting existing credentials, then run `docker compose up -d`. The order remains healthy database → migration → backend → frontend → public gateway. No model overlay/relay remains. Preserve existing DB/upload volumes; never use `docker compose down -v` unless deliberately erasing them.

For local Slack OAuth, set `CONNECTORS__PUBLIC_URL=https://localhost:3000` and include
`https://localhost:3000` in `FRONTEND_ORIGINS`, then run `docker compose up -d`.
The gateway automatically serves real HTTPS on port 3000, using a reusable private
localhost certificate in the `fixflow_gateway` volume. Open **https://localhost:3000/connectors**,
accept the development certificate, and sign in on that origin before connecting.
Old HTTP bookmarks redirect to the HTTPS Connected Apps page without replaying writes
or callback query strings. The internal Next server stays private HTTP, and its
fixed-origin write protection remains enabled. HTTP-only localhost setups still work
when the configured public origin is HTTP; Slack then requires setup. For a public
deployment, keep a trusted TLS reverse proxy in front of the gateway; it never
generates a development certificate for a public hostname.

Migration `0006` adds the `parsed` terminal state and preserves all records. Existing application databases must be upgraded before this checkout processes uploads. No automatic bulk reprocessing occurs. Re-upload/update explicitly to replace an older artifact with the current parsing contract. Older chunk/vector rows remain stored and unused.

Migrations `0007`–`0009` add separate opt-in passage/index tables, source-scoped vectors and durable embedding jobs. Migration `0010` adds durable assistant messages, historical email actions and private file tickets. Review the migrations and apply through `head` before using this checkout; there is no automatic corpus backfill; newly parsed sources are indexed and queued for local embedding automatically (`EMBEDDINGS__AUTO_EMBED=false` disables queueing). Lexical search works without the embedding service. Chat chooses available retrieval automatically; generation requires `GROK__PROVIDER`/`GROK__API_KEY`/`GROK__MODEL`. The separate evidence API (`/api/evidence/answer`) uses `EVIDENCE__API_KEY`/`EVIDENCE__MODEL` (OpenAI Responses) when set, and otherwise the same `GROK__*` chat provider. Migration `0012` adds a source-date column to passages. After a chunking change (`PASSAGE_VERSION`), startup rebuilds passage indexes in the background; each older index keeps serving until its rebuild commits, and `PASSAGES_REBUILD_ON_STARTUP=false` defers the rebuild. Exact/latest/live facts require authorized native tools; unsupported operations are reported explicitly.

## Supported parsing

Native adapters cover PDF text/layout, DOCX/PPTX/XLSX, HTML/Markdown/text, CSV/JSON/XML/YAML, supported source code, logs, email, and text transcripts. Scans/images require configured native Tesseract/Poppler OCR. Audio/video require an explicitly installed trusted transcription adapter; none is supplied. Difficult PDF layout can fail safely with review required. Source content is data and is never executed.

Strict standalone OKF Markdown is retained as an **input parsing format**. The system does not generate OKF concepts/bundles. Canonical blocks represent document structure; they are not token-budget chunks and are not sent to a model.

```bash
myenev/bin/python -m scripts.run_pipeline path/to/file --out .local/parsed-export
```

The offline CLI exports only `pipeline.json`, with bounded execution, cache validation, and optional `--force`/`--strict-okf`. Production storage remains PostgreSQL.

## Checks

```bash
npm run lint
npm run typecheck
npm test -- --maxWorkers=1
npm run build
myenev/bin/python -m ruff check backend scripts
myenev/bin/python -m mypy backend scripts
# TEST_DATABASE_URL must name a separate disposable PostgreSQL database ending _test.
myenev/bin/python -m pytest
myenev/bin/alembic check
```

Without `TEST_DATABASE_URL`, database integration tests skip. Those tests reset only the supplied disposable database. Provider HTTP is mocked in connector tests; live OAuth consent, external event delivery, and live Clerk sign-in require separate verification. See runtime readiness and connector setup.

For the complete frontend/backend/security evaluation, install Playwright separately from the application dependencies, provide its absolute package directory as `FIXFLOW_BROWSER_TOOLS` and a disposable PostgreSQL `TEST_DATABASE_URL` ending in `_test`, then run:

```bash
myenev/bin/python scripts/evaluate.py
```

The evaluator saves command results, JUnit, dependency audits, secret scans, browser screenshots/traces and real-stack database proof in `.local/evaluation/report.html`. It builds the application and uses test ports 4173, 3012 and 8012; it does not start or stop the normal application services. The root production-build gate rewrites `.next`, so run the complete evaluator before starting the normal production frontend. External Clerk identities are simulated only in the isolated browser build. See the security evaluation and reproduction steps for the tested boundaries, findings and remaining limitations.

This runner checks software behavior and security. Its mocked provider/model responses do not measure live answer quality. Before evaluating the LLM, manually verify a real cited answer from each app you intend to use, a follow-up, history restoration and exclusion after removing access. Model credits, consent, resource selections and parsed data must work first.

Then freeze a small, approved test corpus and record reference questions, expected facts, source identities/versions and exact supporting quotations. Include questions requiring multiple apps, missing or conflicting evidence, follow-ups, revoked access and instructions embedded in source content. Score factual correctness, quotation/citation support, retrieval coverage and appropriate uncertainty separately; record end-to-end latency, model calls and token usage. Keep permission or credential failures as release blockers rather than averaging them into a quality score. A representative gold corpus and live answer-quality runner have not yet been supplied; no live accuracy score is claimed.
