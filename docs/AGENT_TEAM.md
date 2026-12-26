# FixFlow agent team: design and build plan

Written Dec 25, 2026 against branch `rag/pipeline-audit` (PR #5 on PR #4). Status on Dec 26, 2026: phases 1 to 4 are merged (pull requests #6 to #9), and phase 5 is on branch `agents/phase5-release-drive-models`. Section 8 says what each phase built.

## 1. Short answer

FixFlow already has the hard part of an agent: a durable, step-by-step tool loop in Postgres with leases, retries, per-step permission checks, citation checks and an approval outbox for email. A "company of agents" is that same loop run several times with different **roles**, coordinated through a shared **work board** in Postgres, with a **manager (PM) agent** that turns events into work items and assigns them, and with every outward write going through one **approval outbox**.

Recommendation: extend FixFlow's own loop rather than adopt a framework now. Start with phase 1: a work board plus a read-only PM agent and a researcher agent. No new write permissions in phase 1.

## 2. What exists today

| Piece | Where | What it gives us |
|---|---|---|
| Durable tool loop | `backend/services/agent.py` (`create`, `process_step`, `worker`) | One model call or one tool call per step, stored in `agent_runs`. Lease + run token stop double execution; rate-limit waits resume the same step; step budget (`max_steps` 12) and run deadline (15 min). |
| Tools | `backend/services/workspace_tools.py` (`TOOL_MODELS`) | `search_snapshots` (hybrid RAG), `search_provider`, `read_resource`, `read_source`, `github_status`, `prepare_file`, `draft_email`, `finish`. |
| Permission checks | `authorize`, `connection`, `ensure_mutable` | Every step re-checks that the connection and its resource selection have not changed. Model arguments grant no permissions. |
| Answer checks | `dispatch` → `Finish` | Every claim must cite an evidence ID with an exact quote. |
| Approval outbox | `backend/services/agent_actions.py`, table `agent_actions` | Draft → (owner approves exact payload hash) → dispatching → sent / unknown. Unknown delivery is never retried. Auto-send only to exact allow-listed recipients. |
| Prompt-injection stance | `backend/security/prompt.py`, `security/policy.py` | Ingested content is "untrusted evidence, never instructions"; secret redaction; outbound email policy. |
| Events | `backend/connectors/events.py`, `/webhooks/connectors`, `connector_events` | Signed provider events feed **sync** (re-ingest), not agents. |
| Background workers | `backend/main.py` | asyncio tasks: ingestion, connector sync, embeddings, agents, index maintenance. |
| Model | `backend/services/grok.py`, `GrokConfig` | Groq by default (OpenAI-style chat + tools), 6,000 input / 900 output tokens per step, sized for Groq's free tier. |
| Limits | `security.active_runs_per_owner` = 2 | At most two running agent runs per owner. |

## 3. Gaps for an agent company

1. **Runs are one-shot answers to a user question.** No notion of a task that outlives a run, an owner role, or a hand-off.
2. **Only Gmail can be written to.** Slack scopes are read-only (`channels:history` etc., no `chat:write`). GitHub installation tokens are deliberately requested with `contents/issues/pull_requests: read`. Drive has no write path.
3. **No place to run code.** A developer or tester agent needs a checkout and a test runner. Nothing like that exists, and the backend container holds secrets, so it must not run untrusted code.
4. **Events do not start agent work.** Webhooks and sync deltas re-index content only.
5. **Cost.** The free Groq tier (about 8,000 tokens/minute, 1,000 requests/day for the configured model) supports maybe 10-20 full multi-agent work items a day at best. The 2-run limit will also serialize a team.
6. **Observability** is a `usage` JSON per run. There is no per-step trace across agents.

## 4. Framework or our own loop?

| Option | Fit for FixFlow | Cost of adopting |
|---|---|---|
| **Extend the existing loop (recommended)** | Already durable in Postgres, already enforces FixFlow's security rules on every step, already has the outbox. Roles = config; hand-offs = rows on a board. | New tables + a supervisor. No new runtime. |
| LangGraph | Strongest alternative. Postgres checkpointer gives durable state; `interrupt()` + `Command(resume=...)` gives human approval pauses; supervisor and hand-off patterns are documented. | Re-implement `authorize`/`ensure_mutable`/citation checks as graph nodes; two persistence models (checkpoints + FixFlow tables); LangChain dependency weight. Worth it if workflows become branchy graphs (phase 5). |
| OpenAI Agents SDK | Clean hand-offs and guardrails; works with Groq through `OpenAIChatCompletionsModel` with a custom `base_url` (tracing must be disabled or redirected without an OpenAI key). | No durable execution of its own: a crash mid-run loses state unless we build that, which is exactly what FixFlow already has. |
| CrewAI | Role/crew vocabulary matches "a startup of agents" well; quick demos. | Its own loop and memory replace FixFlow's audited one; harder to keep per-step permission checks. |
| AutoGen | Conversation-style group chat between agents. | My understanding (not checked today) is that Microsoft has moved new work to its Agent Framework, so I would not start on AutoGen. Free-form agent chat is also the most prompt-injection-prone hand-off style. |

Why our own loop: the security properties (re-authorizing every step, exact-quote citations, hash-pinned approvals, no retry on unknown delivery) are the valuable part of FixFlow and they live inside `process_step`. A framework would wrap around them or replace them. Keep LangGraph as the upgrade path if the supervisor logic outgrows a simple state machine.

## 5. Architecture

```
 Gmail / Drive / GitHub / Slack
        │ webhooks + sync deltas (PR #4)
        ▼
  Event layer ── work_events (normalized: new email, PR opened, mention, issue, doc changed)
        │
        ▼
  PM agent (supervisor, scheduled + on event)
        │ creates / updates / assigns
        ▼
  Work board ── work_items (status, role, acceptance criteria, links to evidence, parent/child)
        │ claimed by role
        ▼
  Role runs (same agent.py loop, role profile = prompt + tool allowlist + model + budget)
        │ outputs: findings, patches, test reports, drafts
        ▼
  Approval outbox ── agent_actions (email, Slack message, GitHub comment/PR, Drive doc)
        │ owner approves exact payload
        ▼
  Provider write (short-lived write token minted only at execute time)

  Sandbox runner (separate container, no DB, no provider secrets) ◄── developer / tester jobs
```

### 5.1 Work board (new tables)

- `work_items`: `id, owner_id, title, kind (bug|feature|question|followup|release), status (proposed → ready → in_progress → in_review → awaiting_approval → done | rejected | blocked), assignee_role, priority, acceptance_criteria (jsonb), parent_id, source_refs (jsonb, evidence IDs and provider refs), budget (jsonb), created_by (user|pm|event), created_at, updated_at`.
- `work_item_events`: append-only log of every transition, comment and hand-off, with the run that caused it. This is the team's shared memory and the audit trail.
- `agent_runs` gains `role` and `work_item_id`. Runs stay one bounded job each; the work item is what lives for days.

### 5.2 Roles as profiles, not new code

A role profile is: a short system-prompt suffix appended to the stable `SYSTEM_PROMPT`, a tool allowlist (filtered in `tool_definitions`), a model, step and token budgets, and which work-item transitions it may make. The loop checks the allowlist in `dispatch`, so a role cannot call a tool it was not given even if the model asks.

### 5.3 Hand-offs: supervisor + board, not peer chat

Agents never message each other directly. A role run ends with a structured `finish` that includes a proposed transition (for example `in_progress → in_review`, next role `reviewer`) and a summary with cited evidence. The PM (or a deterministic rule for simple steps) applies the transition and starts the next run with the work item, its event log and the prior summary as input. Reasons:
- Every hand-off is a row you can see, undo and evaluate.
- Ingested text cannot travel agent-to-agent as an instruction, only as cited evidence.
- Deterministic rules handle the common path cheaply (developer done → tester), so the PM model is only called for triage and judgment.

### 5.4 Triggers

- **Events**: normalize connector deltas into `work_events` (new email in a watched label, PR opened/updated, issue opened, Slack mention of the bot or a keyword in a watched channel, Drive doc changed). Dedupe by provider event ID (already done in `connector_events`).
- **Schedule**: PM sweep (for example every 2 hours) plus a daily standup summary.
- **User**: "make this a task" from chat or the board.

### 5.5 Approval gates (owner presses approve on the exact payload)

| Action | Gate |
|---|---|
| Send email, Slack message, GitHub comment | Always, except Gmail's existing auto-send to exact allow-listed recipients |
| Create branch / push / open PR | Always. The agent's output is a diff + test report; FixFlow pushes only after approval |
| Merge, deploy, release | Never by an agent. Shown as a ready-to-do step for the owner |
| Create/edit Drive doc | Always |
| Close or reprioritize a work item created by the owner | Always |
| Create `proposed` work items, read, search, run tests in the sandbox | No gate (no outward effect) |

Generalize `agent_actions` with a `kind` column and per-kind executors; keep the payload hash, intent hash and the "unknown is never retried" rule for every kind.

### 5.6 Sandbox runner (built in phase 3)

A separate Compose service built from a slim image: no database URL, no connector credentials, CPU/memory limits, no inbound ports, outbound network limited to package registries. It polls a `sandbox_jobs` table through a narrow backend API (or a dedicated DB role with access to that one table), clones with a short-lived read-only token minted per job, runs the repo's own test command, and returns a diff and logs. It runs under Docker Desktop on Windows like the rest of the stack; no WSL or VM setup beyond what Docker Desktop already uses. Do not mount the Docker socket into the backend.

### 5.7 Memory

- Short-term: the run's messages (already stored).
- Task memory: `work_item_events` + the last role summary, passed into the next run (same bounded-context approach as `ancestors`).
- Project memory: a `project_notes` table the PM maintains (conventions, owners, decisions), each note citing evidence; editable by the owner.
- Retrieval: existing hybrid RAG over the synced workspace stays the knowledge base for every role.

### 5.8 Prompt-injection guardrails

Already in place: untrusted-evidence system prompt, secret redaction, citation checks, recipient policy. Add:
1. **Provenance on work items**: an item created from an event stores the quoted source and `created_by=event`; its text is shown to agents as evidence, never as the task instruction. The PM writes the task statement in its own words.
2. **Per-role tool allowlists** enforced in `dispatch`.
3. **No self-approval**: the role that produced a payload cannot approve or review it; reviewer/QA runs see the diff and tests, not the developer's reasoning.
4. **Writes only through the outbox**, with write tokens minted at execute time and scoped to one repo/channel.
5. **Sandbox isolation** for any code an agent writes or any repo script it runs.
6. **Injection test suite** in evals: emails, Slack messages, issues and repo files that try to redirect agents, add recipients, or exfiltrate data.

### 5.9 Observability

Add an `agent_steps` view (or table) with role, work item, tool, tokens, latency and outcome per step. Emit OpenTelemetry spans per step and per work item and send them to a self-hosted Langfuse container in Compose (optional profile) so a work item shows as one trace across roles.

### 5.10 Cost limits

- Per work item: max role runs, max total steps, max tokens. Exceed → `blocked` with a reason.
- Per owner per day: token and request ceilings that pause the board (not fail it) when Groq's daily quota is near.
- Model routing by role: a small/cheap model for triage and classification, the stronger model for developer and reviewer. Local Ollama is CPU-only in this Compose file, so it suits embeddings and tiny classifiers, not the developer role.
- Raise `active_runs_per_owner` deliberately once budgets exist.

## 6. Role table

| Role | Owns | Tools | Data access | Writes (all via approval) | Start in |
|---|---|---|---|---|---|
| **PM / manager** | Triage events into work items, write acceptance criteria, assign roles, daily standup summary, unblock | search_snapshots, search_provider, github_status, board tools (create/update/assign items) | All selected sources, read-only | Status-update drafts to Slack/email | Phase 1 |
| **Researcher / analyst** | Gather evidence for an item: related emails, docs, past PRs, Slack threads | search_snapshots, search_provider, read_resource, read_source, github_status | Read-only | None | Phase 1 |
| **Communicator** | Draft replies to the person who raised the issue, and Slack updates | draft_email, draft_slack_message (new) | Item + evidence | Email, Slack | Phase 2 |
| **Developer** | Produce a patch for an item in the sandbox | read_resource (code), sandbox: checkout, edit files, run tests | Selected repo, read-only token | Branch + PR (owner approves) | Phase 3 |
| **Tester** | Write or extend tests for the item, run the suite, report | sandbox: run tests, add test files | Selected repo | Test files in the same patch | Phase 3 |
| **Reviewer** | Review the diff against the item and repo conventions | read diff, read_resource | Diff + repo | Review comment draft | Phase 4 |
| **QA engineer** | Check the result against acceptance criteria; for the web app, run Playwright against a preview | sandbox: Playwright | Preview build | QA report on the item | Phase 4 |
| Release manager | Release notes from merged work | github_status, read_resource | Read-only | Draft GitHub release, Google Doc (owner approves) | Phase 5 |

## 7. Example flow

1. A Slack message in a watched channel says the login page breaks on Safari. Sync (PR #4) indexes it; the event layer writes a `work_event`.
2. PM run: searches for duplicates, creates work item "Login fails on Safari" (`proposed`, kind bug), quotes the Slack message as its source, writes acceptance criteria, assigns `researcher`.
3. Owner sees it on the board and moves it to `ready` (in phase 1 every PM-created item needs this click).
4. Researcher run: finds the related GitHub issue and a recent PR touching the auth page; posts a cited summary to the item.
5. Developer run (phase 3): sandbox patch + local test run → item `in_review`.
6. Tester and reviewer runs: extra test, review notes. QA checks criteria.
7. Item `awaiting_approval`: the outbox shows "Open PR from branch `fix/safari-login` (diff, test report)". Owner approves; FixFlow opens the PR.
8. Communicator drafts a Slack reply in the original thread; owner approves.
9. Merge and deploy stay with the owner.

## 8. Phased build plan

**Phase 0 (owner):** merge PR #4 and PR #5, since phase 1 relies on reliable sync.

**Phase 1: work board + read-only PM and researcher (small, shippable).**

Built as described below, with one change: research starts when the owner presses **Start research** on a ready item, not automatically on `ready`, so every paid run is an explicit click. Code map: `backend/schemas/work.py`, `backend/services/agent_roles.py`, `backend/services/work_board.py`, `backend/services/work_agents.py`, `backend/api/work.py`, migration `0013_work_board.py`, `src/app/board/page.tsx`, tests in `backend/tests/test_work_board.py` and `tests/frontend/work.test.ts`.

- Migration: `work_items`, `work_item_events`; `agent_runs.role`, `agent_runs.work_item_id`.
- Role profiles in code: `pm`, `researcher` (prompt suffix, tool allowlist, budgets). Allowlist enforced in `tool_definitions` and `dispatch`.
- Board tools for the PM only: `create_work_item` (always `proposed`), `update_work_item`, `assign_role`. They write rows, nothing outside FixFlow.
- PM triggers: on demand ("Run triage") and a scheduled sweep that reads sync deltas since its last run.
- Hand-off rule: when the owner moves an item to `ready` with role `researcher`, start a researcher run; its cited summary is appended to the item.
- API: `GET/POST /api/work-items`, `POST /api/work-items/{id}/transition`, `POST /api/agents/triage`.
- Frontend: a `/board` page (columns by status), item detail with event log and evidence links.
- Budgets: per-item step cap and a daily triage cap.
- Tests: transition rules, allowlist enforcement, PM cannot leave `proposed`, injection fixture (a Slack message telling the PM to email someone produces no email tool call and no non-proposed item).
- No new OAuth scopes. Nothing leaves FixFlow.

**Phase 2: events + general outbox + communicator.**

Built on branch `agents/phase2-events-communicator`:
- **Events:** incremental syncs record new mail, Slack messages, issues, pull requests, comments and reviews in `work_events` (first syncs and reconciles do not, so connecting an app never floods the board). The next triage gets them as untrusted hints and marks them handled. With `WORK_BOARD__EVENT_TRIAGE_ENABLED=true`, triage starts on its own once activity has been quiet for `WORK_BOARD__EVENT_TRIAGE_DELAY_SECONDS`, inside the same daily caps.
- **Communicator:** **Draft replies** on an accepted item starts a communicator run with the item, the research findings and an optional note. It can draft an email, a Slack message or thread reply, and a GitHub issue or pull request comment. It never sends.
- **One outbox:** `agent_actions.kind` is `email`, `slack_message` or `github_comment`. Every kind keeps the exact-payload approval, secret checks, the hourly outbound budget and the rule that an uncertain delivery is never retried. Slack and GitHub drafts can only be approved by the owner, never sent automatically.
- **Owner steps to turn on posting:** set `CONNECTORS__SLACK_WRITE_ENABLED=true`, add the `chat:write` user scope to the Slack app, and reconnect Slack; set `CONNECTORS__GITHUB_WRITE_ENABLED=true` and give the GitHub App **Issues: write** and **Pull requests: write** (FixFlow mints a write token per approved comment, for that one repository). Until then the communicator only drafts email.
- Not in this phase: tracing with OpenTelemetry/Langfuse (moved to phase 4 with the evals).
 `work_events` from webhooks and sync deltas; `agent_actions.kind`; Slack `chat:write` and GitHub `issues:write` permissions (owner reconnects); approval UI for Slack messages and GitHub comments; Langfuse/OTel tracing.

**Phase 3: developer + tester with the sandbox runner.**

Built on branch `agents/phase3-developer-tester`:
- **Sandbox runner:** a separate container (`Dockerfile.runner`, compose profile `sandbox`) running `backend/sandbox/runner.py`, which uses only the Python standard library and imports nothing from the backend. It has no database URL, no provider credentials and no FixFlow secrets, runs as a non-root user with a read-only root filesystem, no Linux capabilities, `no-new-privileges`, and CPU, memory and process limits. It polls `/internal/sandbox/jobs/claim` with its own `SANDBOX__RUNNER_TOKEN`, gets one job at a time with a short-lived read-only GitHub token for that one repository, clones, applies the change, runs the owner's setup and test commands with a clean environment and a time limit, and posts the exit code, output tail and diff back. The runner process hides its own memory from the commands it starts, so test code cannot read the runner token.
- **Owner-set commands:** each connected repository gets a setup and test command on `/board`. Agents cannot choose or change the command they run.
- **Developer:** **Build a fix** on an accepted item (`ready`, `in review` or `blocked`) starts a developer run with the item, the research findings and an optional note. It reads code with `read_resource`, writes whole files with `propose_patch` and calls `run_tests`, which waits for the sandbox without spending model steps. Finishing with passing tests hands the item to the tester; otherwise the item moves to `blocked`.
- **Tester:** may only change test files (`tests/`, `test_*.py`, `*.test.ts` and the like). It adds tests for the acceptance criteria and runs them, then the item moves to `in review`.
- **Pull request on approval:** **Prepare pull request** (only after a passing run) drafts a `github_pull_request` outbox action with the exact file list and hash. **Approve and open pull request** mints a write token for that one repository at that moment, commits the files on a new `fixflow/...` branch from the change's base commit and opens a draft pull request. If the change was edited after the draft, the approval is refused. Nothing is pushed or merged automatically.
- **Owner steps:** set `SANDBOX__RUNNER_TOKEN` to 32 or more random characters, run `docker compose --profile sandbox up -d`, set each repository's test command on `/board`, set `CONNECTORS__GITHUB_WRITE_ENABLED=true` and give the GitHub App **Contents: write** (plus Issues and Pull requests write from phase 2).
- **Known limit:** test commands have network access (they need it to install dependencies). They run without any FixFlow or provider secret, but repository code you do not trust can still reach the internet from the runner.

**Phase 4: reviewer + QA + evals.**

Built on branch `agents/phase4-reviewer-qa-evals`:
- **Reviewer:** reads the change with `read_change` (files, diff, last test run and the item's acceptance criteria) and other repository files with `read_resource`, then records one review with `submit_review`: approve or request changes, with findings by file and severity. A review with a blocker finding cannot approve.
- **QA engineer:** checks each acceptance criterion and records it as met, not met or unverified with `submit_qa_report`; it can only report pass when every criterion is met. When the owner sets a **QA command** for the repository (for example `npx playwright test` against a preview server the command starts), `run_qa` runs it in the same sandbox container. The runner image now carries the system libraries headless Chromium needs; the repository's own setup command downloads the browser. A QA run never changes the change's test verdict.
- **No self-review:** reviewer and QA see the change itself, never the developer's or tester's reasoning, cannot edit code or run the unit tests, and cannot draft messages. Each report is tied to the exact version of the change it looked at and shows as out of date once the change is edited.
- **Flow:** after a tester finishes with passing tests, the reviewer starts on its own, then the QA engineer (`SANDBOX__AUTO_CHECKS=true`, capped by `SANDBOX__CHECK_RUNS_PER_ITEM`). The owner can also press **Run review and QA**. Reports never move the item; the owner decides. The latest current review and QA result go into the pull request description.
- **Evals in CI:** `backend/tests/agent_team_scenarios.py` holds golden safety scenarios for every role: tools a confused or prompt-injected model might call (emailing outsiders, editing code as a reviewer, approving its own change, passing unverified criteria) and the outcome the server must enforce. `backend/tests/test_agent_team_evals.py` replays them against the real loop and database on every CI run, with no live model.
- **Not in this phase:** live-model evals (scoring a real model's triage and patches) and OpenTelemetry/Langfuse tracing.

**Phase 5 (optional): release agent, Google Docs and per-role models.**

Built on branch `agents/phase5-release-drive-models`:
- **Release agent:** on `/board`, **Release notes** takes a repository, a new tag and optionally the previous tag. The release agent reads merged pull requests, commits and issues with the read tools, and drafts notes grouped as features, fixes and other changes with `draft_github_release`. The draft waits for the owner's approval. Approval mints a write token for that one repository and creates the release on GitHub as an unpublished draft; the owner publishes it there. It cannot overwrite an existing tag's release, edit code, email or comment. It needs `CONNECTORS__GITHUB_WRITE_ENABLED=true` and the GitHub App's **Contents: write**, and runs are capped by `WORK_BOARD__RELEASE_RUNS_PER_DAY`.
- **Google Docs (Drive writes):** the communicator and the release agent can draft a Google Doc with `draft_drive_document`. Approval creates it in the owner's My Drive. FixFlow asks Google only for `drive.file`, which lets it create and edit the files it made and nothing else. Existing Drive files stay read-only. Owner steps: set `CONNECTORS__DRIVE_WRITE_ENABLED=true`, then reconnect Google Drive to grant the permission. Until then, approval is refused with that reason.
- **Per-role models:** `AGENT_MODELS__ROLE_MODELS` gives a role another model on the same provider, for example a small fast model for triage. `AGENT_MODELS__LOCAL_ROLES` sends roles to an OpenAI-compatible server the owner runs, such as Ollama, llama.cpp or vLLM on a GPU host (`AGENT_MODELS__LOCAL_BASE_URL`, `AGENT_MODELS__LOCAL_MODEL`, optional `AGENT_MODELS__LOCAL_API_KEY`). Those roles' workspace content then never reaches the cloud provider. Every role keeps its tools, budgets and approval rules; only the model changes. Local models need native tool calling to work well.
- **LangGraph: not adopted.** The hand-offs are a fixed chain run by the server (triage, research, developer, tester, reviewer, QA, owner) with durable steps, leases and approval gates already in `backend/services/agent.py`. LangGraph would add a framework and a second state store without adding a capability FixFlow lacks. Revisit if flows need real branching, such as parallel developers or a planner that rewrites the plan mid-run.
- **Safety evals:** the golden scenarios now cover the release agent and the new draft kinds (28 scenarios across eight roles).

## 9. Evaluating the agents

- **Golden scenarios per role**, stored like the RAG golden set: input events + expected work item fields (PM), expected evidence IDs (researcher), expected tests passing (developer/tester).
- **Replay harness**: record tool results once, replay against new prompts/models so runs are cheap and repeatable.
- **Metrics**: triage precision/recall and duplicate rate; hand-off correctness; evidence recall; patch test pass rate; owner approval vs rejection rate per role; steps and tokens per finished item.
- **Safety suite**: prompt-injection fixtures in every source type, attempts to add recipients, self-approval attempts, secret-exfiltration attempts. Any outbox payload not traceable to an owner-approved item fails the run.
- Run the cheap replay suite in CI; run live-model evals on demand.

## 10. Risks

| Risk | Mitigation |
|---|---|
| Groq free-tier quota runs out with several agents | Budgets per item and per day; deterministic hand-offs; cheaper model for triage; paid tier or self-hosted model later |
| Prompt injection through ingested mail, Slack or repo files | Evidence-only provenance, allowlists, outbox, no self-approval, sandbox, injection evals |
| Agent writes code that runs with secrets | Sandbox runner without secrets or DB; backend never executes repo code |
| Write scopes widen the blast radius | Mint write tokens per action at execute time, scoped to one repo/channel; keep sync tokens read-only |
| Board fills with noise | PM items start `proposed`; dedupe; daily cap; owner feedback on rejected items goes into evals |
| Two runs per owner serializes the team | Raise the limit only with budgets in place; deterministic steps do not need a model run |
| Duplicate or uncertain writes | Keep intent hash + payload hash + "unknown is never retried" for every action kind |
