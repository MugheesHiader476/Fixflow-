# Backend: workspace assistant, connector sync and evidence

The prompt, privacy, abuse and quota policy is implemented in `backend/security/`. It uses an original 350-token estimated static system prompt, local model/tool/disclosure checks and shared PostgreSQL quotas, with no extra classifier model call or new migration. Email tools default off unless the run explicitly enables them. Clerk account lockout requires verification in the deployed Clerk Dashboard. Security verification: full backend **422 passed, 2 OCR skips**; final focused security/workflow suite **74 passed**; frontend **150 passed**. Build, lint/types, Bandit, locked dependency audit, schema and browser checks passed. Live safety quality, latency, provider behavior and Clerk lockout remain unverified; signature checks are not a universal semantic misuse detector.

The workspace assistant lives in `backend/services/agent.py` and `backend/services/workspace_tools.py`. Its chat provider is set by `GROK__PROVIDER` (Groq by default, or xAI); the `GROK__*` names are historical. Migration `0010` adds durable assistant runs, an immutable email outbox and private file tickets. This extends the retained evidence/vector stage below. Decisions limiting synthesis to one call below apply only to the evidence endpoint; the workspace agent uses its own bounded tool loop.

Workflow verification (17 October 2026): full backend suite **391 passed, 2 OCR skips**; final focused workflow suite **27 passed**, including the subsequent purge-during-fetch guard; frontend coverage suite **149 passed**. Ruff, mypy (119 files), ESLint, TypeScript, production build, Bandit, locked dependency audit and disposable PostgreSQL schema checks passed. Workflow and retained evidence browser tests passed at 320/390/1280 px. Provider/model HTTP and Clerk were mocked; live Grok accuracy, latency, account model access, Gmail consent/delivery and production migration remain unverified. Set backend `GROK__API_KEY`/`GROK__MODEL`, review/apply migration `0010`, and restart. Sending additionally requires explicit server enablement, renewed Gmail send consent and exact per-run recipient authorization or review of a draft.

## Connector sync (live freshness)

`backend/services/connector_sync.py` runs one durable job per connection (`connector_sync_jobs`), one small step at a time, with restart-safe cursors. `CONNECTORS__SYNC_WORKERS` connections run side by side. Each step either reads one page of the provider's change feed or fetches one changed item and registers it (`connector_sources.register`). A registered change sets the source back to `uploaded`; the parsing worker re-parses it, `repositories/evidence.refresh_index` rebuilds the automatic `workspace` passage index, and `queue_embedding` re-embeds the changed passages when `EMBEDDINGS__AUTO_EMBED=true`. No manual "prepare" call is needed for connector content.

- **Access renewal is per item.** `finish()` renews every active source of the connection except items that failed in this run and their descendants, which keep their earlier expiry. Missing items found by a full listing are removed even when other items failed. `heartbeat()` renews during runs longer than a quarter of `CONNECTORS__ACL_TTL_SECONDS`, right after the selected roots are re-verified.
- **Removal purges content.** `connector_sources.remove` denies access, then `purge()` deletes the parsed artifact, documents/chunks, passage index (and with it passages, vectors and the embedding job) and, after commit, the stored file. The `knowledge_sources` row stays as a tombstone so access stays denied; a returning item is re-ingested.
- **Unchanged Slack messages are skipped.** `touch_unchanged` confirms a message whose version matches (and its replies and files) without refetching it, so the recent-window re-read costs one history call per page.
- **Push events.** `connectors/events.py` verifies Slack/GitHub signatures, Pub/Sub identity and Drive channel tokens, de-duplicates deliveries and enqueues an incremental run. An event that arrives while a run is in progress sets `wake_requested`, and the next incremental poll starts as soon as that run finishes.
- **Provider feeds.** Gmail history (label-filtered, expired-history fallback), Drive changes (per-feed tokens, subtree scans for folders that enter the selection), GitHub `since` plus the compare API for fast-forward pushes, Slack history with a bounded recent window. Rate limits use `Retry-After` / `X-RateLimit-Reset` and pause the job without counting as a failure; other transient errors back off exponentially up to `CONNECTORS__MAX_RETRIES`.

User-facing behaviour and push-event setup are in the root README under "How connected apps stay fresh".

# Project evidence and answer stage

The 17 October 2026 request authorizes a small, opt-in stage after FixFlow's parsing reset. The parser still produces **contract 3 / engine 3.0.0** canonical output. Existing parsing jobs, connectors, ownership, history and legacy vectors/chunks remain intact. The new stage uses separate passage/vector/job tables, migrations `0007`–`0009`, and `/api/evidence/*` routes. No legacy chunk/vector rows are searched or regenerated. The retired debugging/chat routes still return 410.

The implementation was traced through upload registration → durable worker → bounded parser → canonical validation/persistence; native connector envelopes and lifecycle; SQL authorization and canonical reads; PostgreSQL schema/migrations; native structured queries; the Clerk gateway and existing workspace. No separate current implementation-checklist file was found. The parsing/reset documentation is the baseline; the checklist below covers this increment.

## Decisions

| Candidate | Decision and project-specific trade-off |
| --- | --- |
| Structure-aware 450-token target | **Use now.** Pack canonical paragraphs within heading runs; preserve whole functions when they fit the 650-token ceiling. Metadata is included in the budget. Local CPU only. These are starting parameters, not an experimentally optimal size. |
| 650 soft maximum; large chunks | **Use 650 as a hard prompt bound; reject larger output.** Oversized sentences/code can be losslessly split at available boundaries, with a warning for split code. Oversized indivisible table rows fail indexing with review required. Raw/canonical evidence remains stored. |
| Default overlap 0; long prose 40 | **Use now.** Only long prose repeats up to 40 tokens of complete sentences within the same paragraph. Avoid blanket overlap, especially for code, email and tables. This reduces repeated input and indexing work. |
| Metadata prefixes | **Use now.** Project, source, section, date; sender/subject or file/function when available. Missing dates are `Unknown`. Owner-supplied dates are labelled in metadata. Prefix fields are bounded; full provenance stays canonical. Never invent Atlas or a document date for unrelated sources. |
| Emails | **Use now.** Short preferred bodies stay together; long bodies become passages. Store sender, subject, source date, message/thread IDs separately. Original ordered headers and MIME stay canonical/raw. Alternative MIME bodies are not silently added. |
| Slack root + replies, about 600 tokens | **Use query-time composition.** Existing messages have independent source identities and ACL leases. Preserve those rows and citations; fetch authorized root/reply neighbours with the same connection, channel, thread and project. Cap added thread context at 600 tokens. Do not pretend that missing/unselected replies were fetched. |
| Code and tables | **Use now.** Python symbol/AST statement evidence, conservative lexical evidence for other code, exact line spans, header-repeated row ranges, original row numbers/units/cell references where available. No execution or universal language-grammar claim. |
| Lexical versus hybrid retrieval | **Default to PostgreSQL full-text search; use hybrid only explicitly.** Local Ollama `nomic-embed-text` embeddings and filtered pgvector cosine search add semantic candidates, fused with lexical results using reciprocal ranks. This can address vocabulary mismatch, at the cost of one local embedding call per query and background source preparation. No extra vector service or framework. Real-world quality and the similarity cutoff require evaluation before changing the default. |
| Neighbour expansion | **Use selectively.** Only a hit near a boundary or explicitly split code triggers expansion; stay in its heading/function or authorized Slack thread. Neighbours count toward six passages and a 3,000-token evidence budget. |
| Deduplication | **Use now.** Suppress repeated IDs, substantially overlapping canonical spans and whitespace/case-equivalent text. Preserve dates, numeric differences, negations and changed statuses. Defer semantic near-duplicate removal: a high similarity score can conceal an important conflicting fact. |
| Caching / changed content | **Use unchanged derived indexes; defer answer-result caching.** Fingerprint source/canonical hashes, chunker revision, project metadata and relevant source metadata. Refresh only opted-in indexes on updates. Request-time SQL access checks remain authoritative. No cross-user or stale answer cache is introduced. |
| Multiple calls / query planning | **Reject for this increment.** No model query expansion, LLM reranking, repair call, automatic retry or agent loop. Synthesis is explicit and uses at most one Responses request, 800 output tokens by default, a 6,000-token local input guard and a 12-second deadline. |
| Exact/latest/current facts | **Use native tools where implemented; defer a general live-fact planner.** Existing connector queries return bounded selected-resource pages/counts with `exact` and `next_cursor`. They do not implement guaranteed latest-email discovery or arbitrary GitHub status tools. Exact/live question patterns abstain with `tool_required`, without search/model calls. Do not infer totals or current status from indexed snapshots. |

The lexical implementation follows [PostgreSQL full-text search controls](https://www.postgresql.org/docs/18/textsearch-controls.html). Token budgets use the fixed [tiktoken `cl100k_base` encoding](https://github.com/openai/tiktoken), not a claimed exact accounting of every possible generator model. The optional adapter follows [Responses structured outputs](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=responses); provider-reported usage is returned separately.

## Workflow and operation

1. Apply `myenev/bin/alembic upgrade head` to the intended deployment database after reviewing migrations `0007`–`0009`. No application database is automatically migrated by the evidence APIs.
2. In the existing home workspace, open “Add a parsed source to this project”, refresh the source list, and choose a source and explicit project. One source currently belongs to one search project; adding it again changes that assignment. Optional title/date are owner-supplied labels. Parsing remains the source of content/location evidence.
3. Search with a question and project. `/api/evidence/search` returns evidence only. Both search and answer accept `retrieval: "lexical" | "hybrid"` (default lexical), optional `source_ids`, `expand_context` and inclusive `after`/`before` source dates (`YYYY-MM-DD`; undated sources are excluded while either is set). `/api/evidence/answer` accepts `synthesize` (default false).
4. For synthesis, either configure backend-only `EVIDENCE__API_KEY` and `EVIDENCE__MODEL` with a model supporting strict Responses structured outputs, or leave them empty to use the chat provider (`GROK__PROVIDER`/`GROK__API_KEY`/`GROK__MODEL`) with one forced `grounded_answer` tool call. Both paths apply the same exact-quote checks. No model is selected or API key read from a browser. Native settings read `backend/.env`; Docker accepts the same variables from root `.env`. Leave both empty for local search only. No live call is needed to index content.
5. For semantic search, run Ollama with `nomic-embed-text` and set `EMBEDDINGS__URL` and `EMBEDDINGS__MODEL=nomic-embed-text` (`npm run dev:local` starts a project Ollama on 127.0.0.1:11435; Docker Compose runs an `ollama` service). Newly parsed and changed sources are queued automatically while `EMBEDDINGS__AUTO_EMBED=true`. “Prepare semantic search” (`POST /api/evidence/sources/{id}/embed`) re-queues one source by hand. A durable background job activates semantic search when the whole source is prepared. Details follow below.
6. `/api/evidence/sources/{id}/remove-index` removes only the derived index and its vectors. Source deletion/purge cascades the new rows. Downgrades refuse while the corresponding derived data exists. There is no bulk backfill or automatic migration of old chunk/vector artifacts.

An index request may set `force: true` to rebuild a damaged or obsolete derived index from the authorized canonical source. Ordinary identical requests reuse the existing fingerprint and passage rows.

SQL filters owner, parsed/active status, project, registered hash, connector state and wall-clock lease **before reading passage payloads**. Canonical reads independently authorize and verify identity/ownership/hash, then reconstruct passage spans. Expansion uses the same checks. Generation rechecks before the outbound call and before returning content. Reassignment, update, deletion or access loss makes prior passage IDs unavailable. No answer cache bypass exists. As with existing connectors, leases reflect last verified access, not instantaneous native ACL mirroring.

The model returns short claims with exact quotes referencing supplied passage IDs. Invented IDs/quotes, refusals, malformed/incomplete responses, timeouts and oversize responses fail safely with no retry. Exact quote validation proves the quotation exists; it does **not** prove semantic entailment, absence of prompt injection effects, or complete factual accuracy. Evaluate synthesis on representative owner-approved data before relying on it. `store=false` disables API response storage for this request; it is not a claim of zero provider retention.

## Local embeddings (Ollama)

Semantic search uses the free local model `nomic-embed-text` served by Ollama: set `EMBEDDINGS__URL` (an Ollama base URL) and `EMBEDDINGS__MODEL=nomic-embed-text`. No hosted embedding API is called. Vectors have **768** dimensions (`EMBEDDINGS__DIMENSIONS=768`). `EMBEDDINGS__REVISION` is a prefix of the Ollama weights digest (`ollama show` or `/api/tags`); the worker checks the served digest before each batch and refuses to mix vectors from different weights. Model, revision, dimensions and the `nomic-search-v1` input format form one retrieval profile. Documents are embedded as `search_document: <prefix>\n\n<text>` and queries as `search_query: <question>`.

`POST /api/evidence/sources/{id}/embed` returns **202** after durably queuing a source. The worker embeds at most **16 pending passages** per call (`truncate=false`, a 24,000-byte per-input guard, `EMBEDDINGS__TIMEOUT_SECONDS`, `EMBEDDINGS__REQUESTS_PER_MINUTE`), validates the whole batch before storing any vector, and publishes all passage memberships and the source activation pointer in one transaction once every passage is ready. A partial or failed source contributes lexical evidence only. Cached vectors are reused per source, profile and exact input hash, so an edit re-embeds only the passages whose text or prefix changed.

Lexical candidates are ranked by inverse document frequency: the question is stemmed with PostgreSQL's English configuration (stopwords dropped), each term is weighted by how rare it is among the passages the request may read, a term found only in the metadata prefix counts for half, quoted email history counts 0.6, and matches below 30% of the best score are dropped. Passages carry one normalized source date (`date`, `date_basis`: sent, posted, modified, created or owner_supplied), stored in the indexed `document_date` column. Questions with recency words ("latest", "current") rank newer sources higher, and relative windows ("last week", "past 10 days", "since 2026-11-01") rank in-window sources higher; month names and quarters stay keywords. Reply history quoted in an email is indexed in its own passages, marked `quoted`, with a warning. Selected evidence is ordered strongest source first, reading order inside each source or Slack thread. Retrieved text that addresses an AI assistant reaches the model with a warning.

Hybrid queries embed the question once, run exact filtered cosine search and fuse it with the PostgreSQL lexical candidates by Reciprocal Rank Fusion (`k=60`). `EMBEDDINGS__MIN_SIMILARITY=0.6` was tuned on the golden set (`scripts/rag_eval.py`). Owner, project, source, parsed/active state, source version, connector credentials and the access lease filter in SQL before any passage is read. If Ollama is missing or rate-limited, retrieval falls back to lexical search with a visible warning.

## Implementation checklist and evaluation scope

- Reconstructable character/row spans, Unicode safety, stable IDs and metadata-inclusive limits; long prose sentence overlap; email metadata; code functions/methods and table row groups.
- Owner/project isolation; authorization before decoding; update/hash mismatch exclusion; source deletion and explicit index removal; expired/revoked/disconnected/credential-loss exclusion; access changes during synthesis.
- Bounded candidates, six-passage/3,000-token selection, duplicate suppression, boundary expansion, exact/live-fact abstention and at-most-one mocked synthesis call.
- PostgreSQL migration upgrade/downgrade and schema comparison; retained parser/connector/security/history regressions; frontend receipt validation, gateway allowlisting and mobile rendering.
- Synthetic retrieval/latency fixture: 20 indexed sources, four questions repeated five times. Measures local ASGI request → real PostgreSQL → evidence response, **without** live Clerk/network/model latency. Recall here means the expected text occurred among the selected passages; it is not answer accuracy or production retrieval recall. The test prints `EVIDENCE_BENCHMARK` for reproducibility.

Run `TEST_DATABASE_URL=... myenev/bin/python -m pytest backend/tests/test_passages.py backend/tests/test_evidence.py -s` against a **disposable** database ending `_test`. Fixtures reset it. Full regression commands remain in the root README. For the isolated responsive UI test, start the existing Vite harness and run `FIXFLOW_BROWSER_TOOLS=/absolute/path/to/playwright node tests/browser/verify-evidence.mjs`; output goes to ignored `.local/browser-evidence`.

Live provider consent/events, guaranteed latest-email/current-GitHub tools, live model grounding/latency/pricing, non-English retrieval, production-scale ranking and cold-start performance remain unverified. The PDF parser does not provide reliable headings for every input; such passages explicitly warn that extracted paragraph order was used. Large indivisible table rows require review. Offline canonical CLI output intentionally remains unchanged.

## Earlier passage increment verification — 17 October 2026

| Check | Result |
| --- | --- |
| Full Python suite with coverage and disposable PostgreSQL | 323 passed; 2 native OCR tests skipped because Tesseract/Poppler prerequisites were unavailable |
| Focused passage/evidence tests | 49 passed, including bounded tokenization, negations, damaged-index repair and populated-index downgrade refusal |
| Frontend suite with coverage | 140 passed |
| Frontend lint, TypeScript and production build | Passed |
| Python Ruff, mypy, Bandit and locked dependency audit | Passed; no known dependency vulnerabilities reported |
| Alembic schema comparison on disposable PostgreSQL | No new upgrade operations detected |
| Existing workspace / connector browser workflows | 6 / 7 checks passed with mocked gateway/Clerk/provider boundaries |
| New evidence browser workflow | Passed at 320, 390 and 1280 px, including indexing, explicit synthesis selection, citation anchors, spans and no overflow |
| Local retrieval fixture: 20 sources, 20 requests, four questions repeated | Expected evidence found in all 20 requests; median **59.7 ms**, p95 **106.5 ms**; mean 47.8 evidence tokens; **0 external API calls, $0 external API cost** |
| Application database migration, Docker image/deployment, live external auth/providers/model | Not executed; application data and private environment values were not modified |

The connector browser harness initially caught the shell's existing breakpoint animation (506 px scroll width immediately after resizing to 390 px; settled to 390 px within 400 ms). It now waits up to two seconds for layout to settle and retains the same overflow assertion. No connector layout CSS was changed. Sanitized command logs and browser evidence are in ignored `.local/evidence-*.log` and `.local/browser-evidence/`.

The latency figure covers local ASGI and PostgreSQL only, using short synthetic passages. It excludes deployed network, Clerk and live model latency, and is not a production performance claim. Live synthesis cost depends on the explicitly configured model and provider-reported token usage; no live-cost estimate or answer-accuracy benchmark is asserted.

## Gemini increment verification — 17 October 2026

> Historical record. Gemini embeddings were later replaced by local Ollama `nomic-embed-text` (migration `0011` changed the stored defaults). The `GEMINI__*` settings named in the logs below no longer exist.

| Check | Executed result |
| --- | --- |
| Full Python suite, real disposable PostgreSQL, mocked external HTTP | **342 passed, 2 OCR prerequisite skips** in 111.06 seconds; overall coverage 81% |
| Final focused embedding suite (includes one subsequently added downgrade-preservation test) | **20 passed**; separate Content requests, malformed/aggregated/zero/dimension/boolean/oversize/redirect/timeout rejection, normalization, durable batches/rates, partial coverage, source-scoped reuse/pruning, authorization before decoding, cross-owner/project/expired exclusion, access loss/update/delete/reassignment during HTTP, no paid default, similarity cutoff and downgrade refusal |
| Full frontend coverage suite | **143 passed**; explicit preparation, lexical default, hybrid selection, malformed receipts and gateway authorization included |
| Final response-contract / evidence component checks | **6 / 6 passed** after the optional health-field validator update |
| Ruff, mypy, frontend lint/typecheck, production Next build | Passed; mypy checked 106 source files |
| Bandit / locked dependency audit | Passed; no known vulnerabilities reported; no new dependency added for Gemini |
| Alembic schema comparison on disposable PostgreSQL | No new upgrade operations detected; migrations were not applied to the application database |
| Actual React browser workflows, mocked gateway/Clerk/provider boundary | Workspace **6**, connectors **7**, evidence **3 viewport checks** passed; evidence includes explicit preparation/hybrid selection, citations/spans and no overflow at 320/390/1280 px |
| Repeated lexical fixture, 20 sources / 20 local ASGI + PostgreSQL requests | Expected evidence present in all 20; median **46.08 ms**, p95 **108.45 ms**, mean 47.8 evidence tokens, **0 external API calls / $0 external API cost** |
| Live Gemini/Responses quality, billing and latency; live Clerk/providers; Docker/deployment | Not executed. External calls are mocked; the semantic fixture is not a measured model-quality benchmark. Application data and private environment values were not changed. |

Current logs are in ignored `.local/gemini-*.log`; browser screenshots/reports are in `.local/browser-evidence/`. The lexical timing excludes external network/auth/model latency and uses short synthetic sources. Exact vector scans and the provisional similarity threshold still need production-scale and representative semantic evaluation.

## Vector storage and background jobs verification — 17 October 2026

This extends the existing passage/lexical/Gemini work with migration `0009`, explicit model selection, durable jobs, complete-source activation, versioned passage memberships, request budgets, retrieval ranks and lexical fallback on query rate limits. It adds no dependency. Earlier verification tables above describe the earlier increments.

| Executed check | Result |
| --- | --- |
| Full Python regression suite with coverage and disposable PostgreSQL | 364 passed, 2 native OCR prerequisite skips; 372.16 seconds |
| Final vector/job suite after cache/status fixes and environment-dimension validation | 44 passed in 32.05 seconds; mocked external HTTP, real PostgreSQL/pgvector |
| Frontend coverage suite / final evidence and gateway checks | 144 passed / 37 passed |
| Ruff, mypy, ESLint, TypeScript, production Next build | Passed; mypy checked 108 files |
| Bandit / locked Python dependency audit | Passed; no known dependency vulnerabilities reported |
| Migrations | Empty downgrade/upgrade, populated `0008` cache preservation, populated derived-data downgrade refusal and `alembic check` passed on disposable PostgreSQL; no schema drift detected |
| Browser evidence workflow | Passed at 320, 390 and 1280 px with actual React and mocked gateway/Clerk/provider responses |
| Deployment database migration / real embedding configuration / live provider calls | Not executed; no model/key is configured in the application environment; private settings and application data were not modified |

The final focused suite covers vector/dimension/batch validation, duplicates/concurrent workers, durable retries and restart recovery, source updates, deletion, revocation, disconnection, expired leases, owner/project isolation, configuration revisions, full-source activation, context budgets and retrieval metadata. A final environment-only regression also verified string-valued `GEMINI__DIMENSIONS=768` is accepted and unsupported dimensions are rejected.

Controlled comparison: six short engineering notes, six fixed questions repeated three times per mode, at most three selected passages. The expected relevant source is labelled in each case. HTTP embeddings are deterministic mocks; their usage values are mock reports. Timings include local ASGI and real PostgreSQL, excluding live authentication/model/network latency. These figures measure this fixture's ranking integration and **do not establish production model relevance or a latency improvement**.

| Mode | Requests | Recall@3 | MRR@3 | nDCG@3 | p50 ms | p95 ms | Query embedding calls | Mock input tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Lexical | 18 | 0.1667 | 0.1667 | 0.1667 | 10.75 | 23.90 | 0 | 0 |
| Hybrid | 18 | 1.0000 | 0.9167 | 0.9385 | 40.08 | 76.74 | 18 | 2,214 |

Preparation was measured separately: six document embedding calls and 738 mock input tokens. No live model billing occurred. Reproduce with `TEST_DATABASE_URL=... myenev/bin/python -m pytest backend/tests/test_embeddings.py backend/tests/test_vector_jobs.py --no-cov -s` against a disposable database ending `_test`; fixtures reset that database. Logs are in ignored `.local/vector-*.log`. Live relevance, production latency/scale, billing and provider revision changes still require an explicitly configured model and an owner-approved evaluation corpus. ANN indexing remains deferred until filtered recall and latency measurements justify it.
