# FixFlow audit — 2026-12-11

Branch `complete/e2e-hardening`, base `main` @ `339acb3`. Machine: Ubuntu 26.04, Python 3.14.4 (system), Node 24.21,
Docker Engine 29.10 (snap) + Compose v5.5, PostgreSQL 18.7 runtime + pgvector 0.8.1, Ollama with `nomic-embed-text`
(digest `0a109f422b47…`), Tesseract + Poppler.

This file was written before any application code changed. Each item gives severity, location and the fix plan.
Fix status is tracked in `COMPLETION_REPORT.md`.

## Baseline (unchanged `main` code)

| Check | Result | Notes |
| --- | --- | --- |
| `npm ci` | pass | |
| `npm run lint` | pass | |
| `npm run typecheck` | pass | |
| `npm test -- --maxWorkers=1` | pass, 185 tests / 19 files | |
| `npm run build` | pass | |
| `ruff check backend scripts` | pass | |
| `mypy backend scripts` | pass, 141 files | |
| `pytest` without `TEST_DATABASE_URL` | 323 passed, 259 skipped | DB tests skip |
| `pytest` with `TEST_DATABASE_URL=…/fixflow_test` | **582 passed, 0 skipped** | OCR tests ran (Tesseract present) |
| `alembic upgrade head` + `alembic check` | pass, "No new upgrade operations detected" | local DB `fixflow` |
| `scripts.rag_eval retrieval` (`fixflow_eval_test`) | completed | see RAG baseline below |
| `scripts/evaluate.py` | see "Evaluator baseline" below | |

Logs: `.local/baseline/*.log` (gitignored).

### RAG retrieval baseline (golden set, held-out test split)

The shipped chat search path is 450/650/40 chunking, hybrid RRF, cutoff 0.6, 5 passages, 1,800 tokens
(`backend/services/workspace_tools.py:45-47`). The evaluator's held-out report scores the "baseline" (k5/c2200 @0.5) and
"chosen" (k3/c1500 @0.6) rows. The exact shipped row is re-scored in Phase 3.

| Row (test split) | keyword hit | keyword MRR | question hit | question MRR |
| --- | --- | --- | --- | --- |
| t450/s650/o40 k5/c2200 hybrid@0.5 | 1.00 | 0.588 | 0.90 | 0.526 |
| t450/s650/o40 k3/c1500 hybrid@0.6 | 0.95 | 0.700 | 0.90 | 0.658 |

On the dev split at 450/650/40, k5/c2200 @0.5, hybrid beats lexical by +5.6 points of keyword hit rate (0.944 vs
0.889). The README claims "+11–17 points". `temporal` scores **0.0** on the held-out split in every row (see R3).

## Environment findings (not code defects, but they block the README path)

| ID | Sev | Finding | Plan |
| --- | --- | --- | --- |
| E1 | high | The Docker CLI's current context is `desktop-linux` (Docker Desktop, not running). The snap Engine socket `/var/run/docker.sock` belongs to group `docker`, and the user is not a member, so every `docker` command fails. | Needs the user: `sudo usermod -aG docker $USER`. Use `DOCKER_CONTEXT=default` per command and never switch the user's global context. README documents both. |
| E2 | medium | The host `ollama.service` crash-loops (`OLLAMA_MODELS=/mnt/ollama-usb/models`, permission denied) on 11434. | Host issue, not changed. The project uses its own Ollama on 127.0.0.1:11435 (native) or a container (Docker). |
| E3 | medium | A system PostgreSQL 18 already listens on 127.0.0.1:5432, so `docker compose` would fail to publish `db` on the default `POSTGRES_PORT=5432`. | Document it. The local `.env` uses `POSTGRES_PORT=55433`. |
| E4 | medium | Ubuntu 26.04 ships only Python 3.14. The project pins 3.12 (Dockerfile, CI, lock file, mypy). | Verified: `pip install -r requirements-dev.txt` on 3.14 works and all checks pass. Document it. Keep the 3.12 lock for CI/Docker. |
| E5 | high | `scripts/local_postgres.sh:11` points to "README.md (PostgreSQL setup)", which does not exist. There is no documented way to create the socket-only cluster or get pgvector without sudo. | Add `local_postgres.sh init`, using an `apt-get download` + `dpkg -x` runtime when system pgvector is absent (this is how the baseline DB was built), and document it. |

## Known issues from the brief

| ID | Sev | Location | Finding | Fix plan |
| --- | --- | --- | --- | --- |
| K1 | high | `compose.yaml:41-47` | Passes stale `GEMINI__*` vars (silently ignored because `Settings.extra="ignore"`). Omits every `EMBEDDINGS__*` var and `GROK__PROVIDER`, so Docker chat uses the `xai` code default and Docker has no embeddings, hence no hybrid search. No Ollama service. | Remove `GEMINI__*`. Add `GROK__PROVIDER`, all `EMBEDDINGS__*` and an `ollama` service (CPU, volume, exec healthcheck) plus an `ollama-init` one-shot that pulls `nomic-embed-text` and verifies the digest. The backend depends on both. `EMBEDDINGS__URL` is hardcoded to `http://ollama:11434` in compose (the root `.env` value is the native loopback URL). |
| K2 | high | `compose.yaml:28-32`; `backend/schemas/agent.py:30-38` | Compose defaults `GROK__TIMEOUT_SECONDS=25`, `INPUT_TOKEN_LIMIT=16000`, `MAX_OUTPUT_TOKENS=1800`, `RPM=10`, `RUN_TIMEOUT=600`. The code defaults are the same xAI-era values with `provider="xai"`. Both conflict with the Groq free-tier values in the examples (60/6000/900/20/900). Measured live on this account: 8,000 TPM and 1,000 RPD for `qwen/qwen3.8-27b`, so 16,000 input tokens can never succeed. | Make the Groq free-tier values the single default in code, both examples and compose. A drift test enforces it (C1). |
| K3 | medium | `backend/db/models.py:147`; `0009_vector_jobs.py:21`; `backend/README.md:26,41,50-66,99-131` | The embedding cache `model` server default is still `gemini-embedding-2`. backend/README documents Gemini embeddings throughout. No runtime code calls Gemini: `services/local_embeddings.py` and `repositories/embeddings.py` filter `model == "nomic-embed-text"`. | New migration `0011`: change the server defaults only (`model` → `nomic-embed-text`; `revision`/`input_format_version` → current values). Never UPDATE existing rows; legacy vectors keep their labels and stay inactive. Update the model default. Update the hardcoded `"0010"` head assertions (`test_api.py:27`, `test_database.py:42`, `test_runtime_database.py:40`, `tests/browser/verify.mjs:20`). Rewrite backend/README. |
| K4 | medium | `README.md:44,54,56,188` | Says questions go to xAI and the diagram says "Grok". The default provider is Groq. "No model server" contradicts the launcher, which starts Ollama. `backend/README.md:3,5` link `docs/agent-security.md` and `docs/workspace-agents.md`, which do not exist (and `*.md` is gitignored, so they never could be committed). | Rewrite README/backend README to match the code. Remove the dead links. |
| K5 | high | README "Native setup"; `scripts/local_postgres.sh`; `scripts/start-local.mjs:172-182` | Clean-machine setup gaps: no cluster/pgvector instructions (E5); `nomic-embed-text` pull only warns; the pull command targets the wrong host port unless the project Ollama is already running; nothing documents Python 3.14 or port clashes. | `local_postgres.sh init`. The launcher pulls the model into its project Ollama when missing (bounded, non-fatal). A step-by-step Ubuntu section, verified from a fresh clone. |
| K6 | low | `file.txt`, `.codeviz/`, `artifacts/fiverr-gig-gallery/` | `file.txt` is a stale `ls` dump from another machine (it lists CLAUDE.md/docs/ that don't exist here). `.codeviz/` is an untitled diagram PNG. `artifacts/` holds marketing images. Nothing in the code or docs references them. | `git rm` `file.txt`. `git rm --cached` the image folders plus ignore rules, so local copies stay on disk. |
| K7 | medium | `backend/services/evidence.py:333` | `EVIDENCE__*` synthesis is hardcoded to `https://api.openai.com/v1/responses` with strict json_schema. It cannot use the Groq key/provider. The only UI that used it (`evidence-panel.tsx`) is not mounted. Chat never calls it. | Keep it as an optional, OpenAI-only API and document that clearly. No new adapter (out of scope; the chat path is the product). |

## Additional findings

### Configuration
| ID | Sev | Location | Finding | Fix plan |
| --- | --- | --- | --- | --- |
| C1 | high | `backend/config.py:20`; examples; compose | There is no single source of truth: `extra="ignore"` hides unknown/stale vars, and nothing checks that compose and the examples carry every setting. | Add `backend/tests/test_config_parity.py`. Every `Settings` env name (nested `__`) must be in both examples and in compose `x-backend-environment` (allowlisted exceptions documented in the test). Unknown backend-style names are rejected. Compose `${X:-default}` values must equal the example values and the code defaults. |
| C2 | low | `backend/config.py:37` | `INGESTION_BATCH_SIZE` is never read. | Remove the field and its example lines. |
| C3 | low | `.env.example`; `backend/.env.example` | `INGESTION_WORKERS`, `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `MAX_EXTRACTED_CHARS`, `FIXFLOW_DATA_DIR`, `PIPELINE__OCR_LANGUAGE` / `PROCESSING_TIMEOUT_SECONDS` / `PROCESS_MEMORY_MB` / `CACHE_ENABLED` are in one place but not the other. | Fixed by C1. |
| C4 | low | `.env.example:69` | The comment says Groq allows "~7K input and 1K output tokens/minute". Measured: 8,000 TPM combined, 1,000 RPD. Preview model. | Correct the comment with the date measured. |
| C5 | low | `scripts/check_launch.py:17-21` | The preflight ignores embeddings and OCR. A missing Ollama or model is invisible until chat silently falls back. | Report `local_embeddings` (reachable, model present, digest match) and `ocr` as informational checks. Not blocking, because lexical search still works. |

### Reliability
| ID | Sev | Location | Finding | Fix plan |
| --- | --- | --- | --- | --- |
| R1 | high | `scripts/start-local.mjs:65-73,172-176` | Every child's `error`/`exit` calls `stop(1)`. A missing `ollama` binary, a crash, or `waitFor` timing out after 30 s tears down the whole stack, contradicting "lexical search works meanwhile". | Make the embeddings child optional: warn and continue on spawn error, early exit or timeout. Never stop the backend/frontend because of it. |
| R2 | low | `backend/services/embeddings.py:174` | The job error says "Embedding model and API key are not configured", but there is no API key since the Gemini removal. | Reword it (Ollama URL/model). |
| R3 | medium | golden set, held-out split | The `temporal` category scores 0.0 in every retrieval row. | Investigate in Phase 3. Fix only if it is a retrieval defect. |

### Security
| ID | Sev | Location | Finding | Fix plan |
| --- | --- | --- | --- | --- |
| S1 | medium | `backend/security/policy.py:12-20` | The `SECRET` signatures miss Groq (`gsk_…`), Clerk/Stripe-style `sk_live_/sk_test_` (underscore) and Google OAuth client secrets (`GOCSPX-…`). Only the exact configured values are caught. Attack: a synced repo or Drive file containing someone else's Groq/Clerk key is retrieved and sent to the chat provider, which can then quote it back in an answer. | Add the three signatures with tests. Bump `POLICY_VERSION` (in-flight runs fail closed with "policy changed", the intended behaviour). |
| S2 | info | `backend/security/prompt.py`; `services/agent.py` | Prompt-injection defenses exist: source text is only ever tool output; there is one bounded call per step; tool names are allowlisted; tool arguments are pydantic-validated and grant no authority; finish quotes are verified verbatim; secrets are redacted before the model sees them; email is off by default. No unit test drives a *live* model with an injected source. | Phase 3 live proof: upload a document with embedded instructions and verify no extra tools, no secret leak and no policy change. Record the result. |
| S3 | info | `api/*`, `repositories/*` | Owner isolation is enforced in SQL (`owner_id(db)` on every query; ACL leases in `source_access`) and covered by existing DB tests. | Phase 3 live proof with two real Clerk users. |

### Dead code / unwired UI
| ID | Sev | Location | Finding | Fix plan |
| --- | --- | --- | --- | --- |
| D1 | low | `src/components/workspace/evidence-panel.tsx`, `source-composer.tsx`, `src/components/debug/workspace-readiness.tsx` | Not mounted on any page. The first two are imported only by tests; the third is imported by nothing. (`knowledge-scene.tsx` is lazy-loaded and **is** used.) The backend routes behind them (`/api/evidence/*`) remain valid API surface. | Remove the three components and their component tests. Keep the evidence API (it has its own backend tests). |
| D2 | info | `src/lib/server/backend-proxy.ts:9` | The proxy allowlist still admits retired `ask|debug|chat` POSTs. The backend returns 410 for them. | Keep (compat, harmless). |

### Repository hygiene
| ID | Sev | Location | Finding | Fix plan |
| --- | --- | --- | --- | --- |
| H1 | high | `.gitignore:62-64` | `*.[Mm][Dd]` ignores every Markdown file except README, so AUDIT.md, COMPLETION_REPORT.md and any docs/ could never be committed (the root cause of the dead docs links). | Add narrow negations `!/AUDIT.md`, `!/COMPLETION_REPORT.md`, `!/docs/**/*.md`. |
| H2 | medium | — | Browser automation writes `.playwright-mcp/` snapshots into the repo root. These can capture console pages. | Ignored (`/.playwright-mcp/`). |

## Fix order

H1/H2 → K6 → C1–C4 + K2 (config parity, test first) → K1 (compose + Ollama) → K3 (migration 0011) → R1/K5/E5
(native launcher and setup) → S1 → R2, C5, D1 → docs (K4, K7, E1–E4) → Phase 3 live proofs (R3, S2, S3) → Phase 4
connectors → Phase 5 gate.
