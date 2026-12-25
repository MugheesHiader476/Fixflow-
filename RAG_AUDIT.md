# RAG pipeline audit

Date: 2026-12-25. Base: `5736d93` (pull request #4, `sync/live-rag-freshness`). Branch: `rag/pipeline-audit`, one commit
per fix. Every number below comes from a command that was run; anything not run is marked **not measured**.

## 1. Verdict

**Ready with risks.** Keyword retrieval, evidence ordering, source dates and quoted-email attribution were wrong and
are now fixed with tests. On the held-out split, keyword MRR went from 0.50–0.57 to 0.86–0.91, and temporal questions
went from 0.0 to 1.0 (ranges over repeated runs in section 4). Hybrid (Ollama) retrieval and answer quality (Groq) could not run in the audit sandbox, so they
are unverified; the commands to measure them are in section 7.

## 2. Pipeline map

Traced live on the golden corpus: one email (`Re-Acme-Cloud-contract-renewal.eml`) through ingestion, and one question
("Is the Acme Cloud proposal within the amount finance approved?") through to the model's tool result. The full trace
output is in section 7, under "Trace".

| # | Stage | File : function | Live setting |
| --- | --- | --- | --- |
| 1 | Sync | `services/connector_sync.py`, `connectors/{gmail,drive,github,slack}.py` | One durable job per connection; 120 s polling (PR #4) |
| 2 | Register | `services/connector_sources.py:register` | Version/ACL lease per item; tombstones on removal |
| 3 | Parse | `services/ingestion.py:ingest_source` → `processing/pipeline/runner.py:run_pipeline` → `parsers.py` | Parser priority native → layout → OCR; email = subject heading + body paragraph |
| 4 | Chunk | `processing/passages.py:build_passages` | Structure-aware: heading runs, code by symbol, tables by row with headers; target 450 / soft max 650 tokens (cl100k_base, prefix included); 40-token overlap for long prose only; Slack 600 |
| 5 | Index | `repositories/evidence.py:write_index`, `refresh_index` | `evidence_passages` + generated `tsvector` (English and simple on content at weight A, English on prefix at weight B) + GIN; new `document_date` column (0012) |
| 6 | Embed | `services/embeddings.py:process_batch` → `services/local_embeddings.py:embed` | Ollama `nomic-embed-text`, 768 dimensions, weights digest `0a109f422b47`, `search_document:`/`search_query:` prefixes, L2-normalised, batch 16, `truncate=false`, 24 KB per-input guard |
| 7 | Vector search | `repositories/embeddings.py:candidates` | Exact cosine distance (no ANN index), similarity ≥ 0.6, 24 candidates |
| 8 | Keyword search | `repositories/evidence.py:candidates` | IDF-weighted stemmed terms (after D1), 24 candidates, relative floor 0.3 |
| 9 | Fuse and select | `services/embeddings.py:fuse`, `services/evidence.py:search` | RRF k=60; time-intent re-weighting (D5); chat budget 5 passages / 1,800 tokens; neighbour expansion; duplicate suppression |
| 10 | Access | `repositories/evidence.py:authorized`, `reauthorize` | Owner, parsed status, ACL lease, hash match and project filters in SQL before any payload is read; rechecked after the model call |
| 11 | Tool result | `services/workspace_tools.py:snapshots` → `services/agent.py:model_output` | Materials: id, title, text, warning |
| 12 | Generate | `services/agent.py` → `services/grok.py:respond` | Groq Chat Completions by default (xAI optional); model from `GROK__MODEL`; temperature 0.2; 6,000 input / 900 output tokens; 12 steps; finish validates exact quotes |
| 13 | Evidence API | `api/evidence.py`, `services/evidence.py:answer` | Separate endpoint; OpenAI Responses or, after D11, the chat provider |

**Reranker:** none (not applicable). **Query rewriting:** none server-side; the chat model writes its own
`search_snapshots` queries, so follow-up questions depend on the model (see R4).

**Configured but unused, or used but undocumented:**
- `/api/evidence/answer` needed `EVIDENCE__API_KEY` for OpenAI even when Groq was configured, so it returned
  `generation_unavailable` with the documented setup. Fixed in D11.
- `services/readiness.py:76` still counts the legacy `document_chunks` table, which nothing writes (S3).
- The `EXACT` regex (`services/evidence.py:29`) blocks "latest/current/how many" questions on the evidence API. Chat
  bypasses it with a warning. This is documented as intended.

## 3. Defects

Evidence lines refer to the base commit `5736d93`. "Test" names are in `backend/tests/test_rag_audit.py` unless noted;
each failed before its fix and passes after it.

| ID | Sev | Stage | Evidence (file:line) | Root cause | Fix | Status |
| --- | --- | --- | --- | --- | --- | --- |
| D1 | P1 | Retrieval | `repositories/evidence.py:267`, `:250`; golden MRR 0.41–0.57; `test_distinctive_terms_outrank_stopwords_and_common_words` | Coverage counted every question word, stopwords included, without stemming; `ts_rank_cd` has no IDF, so filler pages beat answers | Per-term IDF over the passages the request may read, from PostgreSQL's own English stems; prefix-only matches count half; relative floor 0.3 | Fixed `8f73e03` |
| D2 | P1 | Context assembly | `services/evidence.py:187`; golden MRR gate (`test_golden_retrieval.py`) 0.46 before | Selected passages were re-sorted by source UUID after ranking | Order sources/threads by best score, reading order inside | Fixed `d6c5789` |
| D3 | P1 | Chunking metadata | `processing/passages.py:69`; `test_source_dates_are_normalized_from_provider_metadata` | Date read only from top-level `date`/`created_at`: Slack (only `message_ts`) and GitHub (nested `object.updated_at`) became "Unknown"; email kept RFC 2822 text; Drive used creation | One ISO-8601 UTC date per source with its basis (sent/posted/modified) | Fixed `b061040` |
| D4 | P1 | Retrieval filters | `schemas/evidence.py:98` (no date field); `test_date_bounds_filter_sources_by_their_date` | No date dimension in the index or the request | `document_date` column + index (migration 0012); `after`/`before` on requests and the chat search tool | Fixed `05b596f` |
| D5 | P1 | Retrieval | `test_latest_questions_prefer_the_newest_matching_source` | Ranking ignored time | Query time intent (recency words, relative windows); multiplicative re-weighting by source date | Fixed `629e82d` |
| D6 | P1 | Parsing/chunking | `processing/pipeline/parsers.py:803`; `test_quoted_reply_history_is_kept_apart_from_the_new_message` | A reply's whole body, quoted history included, became one passage under the reply's sender and date | Quoted history in separate passages marked `quoted`, with a warning, ranked × 0.6 | Fixed `485cfb2` |
| D7 | P2 | Chunking | `processing/passages.py:107`; `test_deep_section_paths_keep_their_most_specific_heading` | 24-token prefix cap cut the end of the section path | Section paths keep their tail | Fixed `926d5df` |
| D8 | P2 | Context assembly | `services/evidence.py:157`; `test_neighbours_sharing_only_stopwords_are_not_added` | Neighbours qualified by sharing any word, "the" included | Compare without stopwords | Fixed `e39807a` |
| D9 | P2 | Security | `services/workspace_tools.py:404`; `test_instruction_like_passages_carry_a_warning_for_the_model` | Injection-style text reached the model unmarked (the system prompt already says documents are untrusted) | Per-material warning for text addressed to an assistant | Fixed `f8291cb` |
| D10 | P3 | Chunking metadata | `processing/passages.py:58-86`; `test_author_and_link_are_carried_from_provider_metadata` | Drive owners and GitHub `html_url` never reached passages | `author` (in prefix) and `url` (kept out of prefix and embeddings, passed to the material reference) | Fixed `5227665` |
| D11 | P2 | Generation | `services/evidence.py:250`, `:333`; `test_answer_endpoint_uses_the_configured_chat_provider` | Evidence answers hard-wired to the OpenAI Responses API | Chat-provider path with one forced `grounded_answer` call; same exact-quote validation | Fixed `b9ff55a` |
| D12 | P2 | Reliability | `repositories/evidence.py:222`; `test_stale_index_keeps_serving_until_its_rebuild_commits` | After a passage-version change every index failed its fingerprint check and was skipped, so a source vanished from search until startup maintenance rebuilt it | An older index keeps serving while its spans still reconstruct exactly from today's canonical text; each source swaps in one transaction; `PASSAGES_REBUILD_ON_STARTUP=false` defers the rebuild | Fixed `50b028f` |
| S1 | P2 | Reliability | `services/embeddings.py:269` | An embedding job that fails 3 times stays failed until its content changes; the source is lexical-only meanwhile | Not changed: tests pin this design (`test_vector_jobs.py:198`). Suggest a periodic retry | Suspected |
| S2 | P2 | Index | `repositories/embeddings.py:71` | Exact cosine scan with no HNSW index; cost grows with the owner's passage count | Not changed: correct at current scale, and HNSW with owner filters needs pgvector ≥ 0.8 iterative scans to keep recall | Suspected |
| S3 | P3 | Observability | `services/readiness.py:76` | Readiness reports the legacy chunk table (always 0) | Not changed | Open |

**Stage checklist**

| # | Stage | Result |
| --- | --- | --- |
| 1 | Ingestion | Pass for golden corpus (0 parse failures, 0 unindexable sources); defect D6 (quoted email). Deleted items purge (PR #4). OCR not exercised |
| 2 | Chunking | Defects D3, D7, D10; sizes pass (mean 121, max 324 tokens on the golden set; hard cap 650) |
| 3 | Embeddings | Pass by code review: same model/digest for both sides, nomic prefixes, normalisation, `truncate=false`, dimension checks, batch validation. **Not measured live** |
| 4 | Index | Pass: cosine matches normalised nomic vectors; memberships activate only when every passage is ready; upserts are idempotent (`on_conflict_do_nothing`). S2 suspected |
| 5 | Query handling | Not applicable server-side; follow-up rewriting is the chat model's job (R4) |
| 6 | Retrieval | Defects D1, D4, D5 |
| 7 | Reranking | Not applicable (none) |
| 8 | Context assembly | Defects D2, D8; source labels kept in each prefix |
| 9 | Generation | Defect D11; grounding instructions and exact-quote checks pass by tests. **Answer quality not measured** |
| 10 | Security | Pass: owner/ACL/hash filters in SQL before payload decode, re-authorised after model calls; secrets blocked by `validate_disclosure`. D9 hardening. No secrets found exposed |
| 11 | Reliability | Pass by tests (timeouts, bounded retries, rate limits, lexical fallback); S1 suspected |
| 12 | Observability and tests | Materials keep source id, passage id, spans and lexical/vector rank, so one answer can be traced. New: `test_rag_audit.py` covers each defect; golden gate now checks MRR |

**First stage where evidence was lost, per failed baseline question** (lexical, before):

| Question | Split | Query style | First lost at | Now |
| --- | --- | --- | --- | --- |
| q18 new computers → laptop refresh | dev | both | Retrieval: vocabulary gap that only semantic search can bridge | Missed in 4 of 5 runs (a tie-break hit once) |
| q20 hosted vector service → in-region | dev | keywords | Retrieval: paraphrase ("hosted" vs "managed") | Still missed lexically (now also with full question) |
| q22 new data engineering hire | test | question | Retrieval ranking (D1) | Hit |
| q26 certificate outage follow-ups | dev | question | Retrieval ranking (D1) | Hit |
| q35 local setup requirements | dev | keywords | Retrieval ranking (D1) | Hit |
| q38 latest decision on vector storage | test | question | Retrieval ranking (D1); the ADR's Decision section lost to filler | Hit |

## 4. Before/after metrics

Golden set: `backend/tests/golden_set.py`, 42 questions (38 answerable). The existing held-out `test` split (22
questions, 52 %) was not used for any choice; weights (0.5 prefix-only, 0.6 quoted, 0.3 floor, 0.25 recency, 0.3
window) were set before measuring and not tuned. Retrieval mode: **lexical** (shipped chat settings, Ollama absent),
`python -m scripts.rag_eval score --config '{"hybrid": false}'`. "Hit" means every gold substring reached the model's
tool result (the final prompt). Recall@k here is that hit rate at k = 5 passages / 1,800 tokens.

Each side was run several times (before: 3 runs on `5736d93`; after: 5 runs on the final code). The golden corpus
gets new random source ids on every load, and ids break score ties, so MRR moves a few points between runs; ranges
are shown. Hit rates were identical across runs except q18 (hit in 1 of 5 runs after).

**Held-out (test split, 20 answerable)**

| Query style | Hit rate before → after | MRR before → after | Temporal hit | Mean / p95 evidence tokens (one run each) |
| --- | --- | --- | --- | --- |
| Keywords (what the model sends) | 1.00 → 1.00 | 0.50–0.57 → **0.86–0.91** | 1.0 → 1.0 | 828 / 1,479 → 802 / 1,481 |
| Full question | 0.90 → **1.00** | 0.38–0.44 → **0.83–0.85** | 0.0 → **1.0** | 1,117 / 1,679 → 833 / 1,505 |

**Dev split (18 answerable)**

| Query style | Hit rate before → after | MRR before → after | Mean / p95 evidence tokens (one run each) |
| --- | --- | --- | --- |
| Keywords | 0.833 → **0.889–0.944** | 0.45–0.51 → **0.69–0.75** | 986 / 1,594 → 979 / 1,574 |
| Full question | 0.889 → 0.889–0.944 | 0.41–0.54 → **0.71–0.74** | 1,085 / 1,691 → 913 / 1,413 |

**Operations (lexical, local PostgreSQL 16, sandbox):** search p50 61–88 ms before and 80–88 ms after (the IDF statistics
add one indexed count query per search term). Unanswerable questions still return 3.5–4.5 passages; the model must
abstain. Embedding calls per query: 0 (lexical). Cost per query: $0 for retrieval.

**Not measured:** hybrid retrieval (Ollama), generation correctness, faithfulness, citation accuracy and refusals
(Groq), per-stage latency in production. Commands for these are in section 7.

## 5. Files changed and rollback

| Commit | Files |
| --- | --- |
| `8f73e03` D1 | `backend/repositories/evidence.py`, `backend/tests/test_rag_audit.py` |
| `d6c5789` D2 | `backend/services/evidence.py`, `backend/tests/test_golden_retrieval.py` |
| `b061040` D3 | `backend/processing/passages.py`, `backend/processing/temporal.py` (new) |
| `05b596f` D4 | `backend/db/migrations/versions/0012_passage_dates.py` (new), `backend/db/models.py`, `backend/schemas/{agent,evidence}.py`, `backend/repositories/evidence.py`, `backend/services/{evidence,workspace_tools}.py`, head assertions in `backend/tests/test_{api,database,runtime_database}.py`, `tests/browser/verify.mjs` |
| `629e82d` D5 | `backend/processing/temporal.py`, `backend/services/evidence.py` |
| `485cfb2` D6 | `backend/processing/passages.py`, `backend/repositories/evidence.py` |
| `926d5df` D7 | `backend/processing/passages.py` |
| `e39807a` D8 | `backend/services/evidence.py` |
| `f8291cb` D9 | `backend/services/workspace_tools.py` |
| `5227665` D10 | `backend/processing/passages.py`, `backend/services/workspace_tools.py` |
| `b9ff55a` D11 | `backend/services/evidence.py`, `backend/api/evidence.py` |
| `50b028f` D12 | `backend/repositories/evidence.py`, `backend/processing/passages.py`, `backend/config.py`, `backend/main.py`, `.env.example`, `backend/.env.example`, `compose.yaml`, `backend/tests/test_evidence.py` |
| docs | `RAG_AUDIT.md`, `README.md`, `backend/README.md`, `.gitignore` (tracks this report) |

Every commit also adds its test to `backend/tests/test_rag_audit.py`.

**Re-indexing and rollback.** Passage indexes are derived data, rebuilt from the stored canonical documents; nothing
user-authored is touched. `PASSAGE_VERSION` changed (2 → 6), so after deploying, startup maintenance
(`refresh_stale_indexes`) rebuilds each index in the background. Until a source's new index commits, its old index keeps
answering searches (D12), and its old vectors keep serving hybrid search; the embedding worker then re-embeds the
passages whose prefix changed, locally and for free, and lexical search covers them meanwhile. Set
`PASSAGES_REBUILD_ON_STARTUP=false` to deploy first and rebuild later; the old indexes keep serving. To roll back,
`git revert <sha>` (or the whole branch) and restart. The old code then treats the new indexes as stale: it skips them
and rebuilds them, so search for a source is empty until its rebuild (seconds per source on the golden corpus). Migration
0012 only adds a nullable column and an index; `alembic downgrade 0011` removes them.

The coordinator suggested building the new index next to the old one and switching when complete. I chose
serve-old-until-swapped instead: the passage tables key one index per source (`passage_indexes.source_id` is the
primary key), so a true side-by-side index needs a schema change to both tables and their vectors. Per-source atomic
swaps already give zero search downtime, and the old index is derived data that can be rebuilt from canonical text.

## 6. Remaining risks, unverified items and decisions

- **R1, not measured:** hybrid retrieval. D1/D3/D6/D7/D10 change prefixes and ranking inputs, so the 0.6 similarity
  cutoff and RRF balance should be re-checked with Ollama.
- **R2, not measured:** answer correctness, faithfulness, citation accuracy and refusal rate (needs `GROK__API_KEY`).
- **R3:** the golden documents are short and synthetic; rerun on real connected data.
- **R7:** the two dev paraphrase misses (q18 "new computers" → laptop refresh, q20 "hosted" → managed vector
  database) are vocabulary gaps that semantic search exists for. I did not add synonyms for them: that would tune on the
  eval set and not generalise.
- **R4:** follow-up questions. Query rewriting for follow-ups is left to the chat model. Two **draft** follow-ups are
  now in `backend/tests/golden_set.py` (`FOLLOW_UPS`, held out, not in the gate or the objective): f01 "And who owns
  it?" after q24, and f02 "When does she start?" after q22. `score` reports them separately: lexical retrieval finds the
  evidence for the raw follow-up in 1 of 2 cases and for the resolved query in 2 of 2, so follow-ups depend on the model
  rewriting the question. `e2e --follow-ups` runs each as a real second turn (`parent_run_id`); **not measured**
  (needs Groq). Please review or edit both questions.
- **R5:** quoted history is still indexed (the original may not be synced), so a reply and its original can both be
  returned; they are labelled, not merged.
- **R6:** the injection warning is pattern-based defence in depth, not a guarantee.
- S1, S2, S3 from section 3.

**Decisions**
- Settled: the rebuild runs automatically at startup, with the old index serving until each swap (D12), and it can be
  deferred with `PASSAGES_REBUILD_ON_STARTUP=false`.
- Settled: the commands for the hybrid and end-to-end evals are in section 7 (Groq free tier, expected cost about $0).
- Needed: review or edit the two draft follow-up questions in R4.
- Needed: run the hybrid evaluation once. If hybrid recall drops with the new prefixes, re-check
  `EMBEDDINGS__MIN_SIMILARITY` on the dev split only.

## 7. Commands (Windows PowerShell + Docker Desktop)

Run from the repository root. The evaluation needs a disposable database whose name ends in `_test`.

```powershell
# Start PostgreSQL (pgvector) and Ollama from compose; ollama-init pulls nomic-embed-text and checks its digest.
docker compose up -d --wait db ollama
docker compose run --rm ollama-init

# One-time: disposable databases for the eval and the tests.
docker compose exec db psql -U fixflow -d postgres -c "CREATE DATABASE fixflow_eval_test"
docker compose exec db psql -U fixflow -d postgres -c "CREATE DATABASE fixflow_test"
docker compose exec db psql -U fixflow -d fixflow_eval_test -c "CREATE EXTENSION IF NOT EXISTS vector"
docker compose exec db psql -U fixflow -d fixflow_test -c "CREATE EXTENSION IF NOT EXISTS vector"

# Read the database password from .env without printing it.
$pw = ((Get-Content .env | Select-String '^POSTGRES_PASSWORD=') -replace '^POSTGRES_PASSWORD=', '').Trim()
$eval = "postgresql+asyncpg://fixflow:$pw@db:5432/fixflow_eval_test"

# Retrieval eval inside the backend image (same network as db and ollama).
docker compose build backend
docker compose run --rm --no-deps -e DATABASE_URL=$eval backend alembic upgrade head
# Lexical (what this audit measured). PowerShell 7.3+ passes the JSON as written; in Windows PowerShell 5.1 write
# '{\"hybrid\": false}' instead.
docker compose run --rm --no-deps -e DATABASE_URL=$eval backend `
  python -m scripts.rag_eval score --out /tmp/rag-eval --config '{"hybrid": false}'
# Hybrid (not measured in the audit):
docker compose run --rm --no-deps -e DATABASE_URL=$eval -e EVAL_EMBEDDINGS_URL=http://ollama:11434 backend `
  python -m scripts.rag_eval score --out /tmp/rag-eval
# End to end on the held-out split (uses your Groq free-tier quota; GROK__* come from .env):
docker compose run --rm --no-deps -e DATABASE_URL=$eval -e EVAL_EMBEDDINGS_URL=http://ollama:11434 backend `
  python -m scripts.rag_eval e2e --split test --follow-ups --out /tmp/rag-eval
```

Tests run natively against the published database port (`POSTGRES_PORT`, default 5432):

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
$env:TEST_DATABASE_URL = "postgresql+asyncpg://fixflow:$pw@127.0.0.1:5432/fixflow_test"
.\.venv\Scripts\python -m pytest backend/tests/test_rag_audit.py backend/tests/test_golden_retrieval.py -q
.\.venv\Scripts\python -m pytest -q
```

**Test suite results (Linux sandbox, PostgreSQL 16 + pgvector 0.6, real cl100k tokenizer):** see section 8.

**Trace** (after the fixes; lexical): the email became two passages: the reply's own text, and its quoted history
under "Re: Acme Cloud contract renewal / Quoted earlier messages", both dated 2026-09-03. The question became stems
`acm, cloud, propos, within, amount, financ, approv`. The top two lexical candidates were the proposal (18,400 USD)
and the approval (17,000 USD), and both were first and second in the model's tool result. Lexical candidate query:
217 ms on a cold run; the whole search took 128 ms warm.

## 8. Test suite

| Run | Result |
| --- | --- |
| Before (base `5736d93`) | 928 passed, 3 failed, 2 skipped |
| After D11 (`b9ff55a`) | 951 passed, 3 failed, 2 skipped |
| After D12 (`50b028f`) | 957 passed, 3 failed, 2 skipped |

`ruff check backend scripts` passes. `mypy` on the changed modules passes except `backend/services/agent.py:595`, which
fails the same way on the base commit. Frontend (Vitest) and browser checks were not run: only
`tests/browser/verify.mjs` changed (expected migration head `0012`).

The same 3 tests fail before and after, and none is in the RAG path: `test_database.py::test_connection_pgvector_and_migrations`
(another test's partial downgrade leaves the schema below head), `test_runtime_database.py::test_runtime_grants_preserve_data_and_deny_ddl`
and `test_runtime_pipeline.py::test_users_cannot_read_or_deduplicate_each_others_sources` (sandbox role setup).
