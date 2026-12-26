import type { WorkStatus } from "./work";

const STATUSES: WorkStatus[] = ["proposed", "ready", "in_progress", "in_review", "blocked", "done", "rejected"];
const KINDS = ["bug", "feature", "question", "followup"];
const RUN_STATUSES = ["queued", "running", "completed", "failed", "cancelled"];

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
function text(value: unknown): value is string { return typeof value === "string"; }
function optionalText(value: unknown): boolean { return value === null || text(value); }
function strings(value: unknown): boolean { return Array.isArray(value) && value.every(text); }

function sourceRef(value: unknown): boolean {
  return record(value) && text(value.evidence_id) && text(value.title)
    && optionalText(value.provider ?? null) && optionalText(value.account_id ?? null);
}
function item(value: unknown): value is Record<string, unknown> {
  return record(value) && text(value.id) && text(value.title) && text(value.summary)
    && STATUSES.includes(value.status as WorkStatus) && KINDS.includes(String(value.kind))
    && typeof value.priority === "number" && Number.isInteger(value.priority) && value.priority >= 1 && value.priority <= 4
    && strings(value.acceptance_criteria) && Array.isArray(value.source_refs) && value.source_refs.every(sourceRef)
    && ["user", "pm"].includes(String(value.created_by)) && text(value.created_at) && text(value.updated_at);
}
function event(value: unknown): boolean {
  return record(value) && text(value.id) && text(value.actor) && text(value.event)
    && optionalText(value.run_id) && record(value.details) && text(value.created_at);
}
function run(value: unknown): boolean {
  return record(value) && text(value.id) && text(value.role) && RUN_STATUSES.includes(String(value.status))
    && optionalText(value.error) && text(value.created_at);
}
const ACTION_KINDS = ["email", "slack_message", "github_comment", "github_pull_request", "github_release", "drive_document"];
const ACTION_STATUSES = ["draft", "dispatching", "sent", "blocked", "unknown"];
function action(value: unknown): boolean {
  return record(value) && text(value.id) && text(value.account_id) && ACTION_KINDS.includes(String(value.kind))
    && ACTION_STATUSES.includes(String(value.status)) && record(value.payload)
    && text(value.payload_hash) && /^[a-f0-9]{64}$/.test(value.payload_hash)
    && optionalText(value.provider_message_id) && optionalText(value.error);
}
function activity(value: unknown): boolean {
  return record(value) && text(value.id) && text(value.provider) && text(value.kind) && text(value.title)
    && text(value.occurred_at);
}
const CHANGE_STATUSES = ["draft", "testing", "passed", "failed", "opened"];
const SANDBOX_STATUSES = ["passed", "failed", "error", "timeout"];
function sandboxRun(value: unknown): boolean {
  return record(value) && SANDBOX_STATUSES.includes(String(value.status))
    && (value.exit_code === null || Number.isInteger(value.exit_code)) && text(value.output)
    && optionalText(value.finished_at);
}
const CHECK_KINDS = ["review", "qa"];
const VERDICTS = ["approve", "request_changes", "pass", "fail"];
function check(value: unknown): boolean {
  return record(value) && CHECK_KINDS.includes(String(value.kind)) && VERDICTS.includes(String(value.verdict))
    && text(value.summary) && Array.isArray(value.findings) && value.findings.every(record)
    && typeof value.stale === "boolean" && text(value.created_at);
}
function change(value: unknown): boolean {
  return record(value) && text(value.id) && text(value.repository) && text(value.base_branch) && text(value.base_sha)
    && text(value.summary) && strings(value.files) && CHANGE_STATUSES.includes(String(value.status))
    && (value.last_test === null || sandboxRun(value.last_test)) && text(value.updated_at)
    && (value.checks === undefined || (Array.isArray(value.checks) && value.checks.length <= 4 && value.checks.every(check)));
}
function repo(value: unknown): boolean {
  return record(value) && text(value.account_id) && text(value.resource_id) && text(value.name)
    && optionalText(value.setup_command) && optionalText(value.test_command)
    && (value.qa_command === undefined || optionalText(value.qa_command));
}
function detail(value: unknown): boolean {
  return item(value) && Array.isArray(value.events) && value.events.every(event)
    && Array.isArray(value.runs) && value.runs.every(run)
    && (value.actions === undefined || (Array.isArray(value.actions) && value.actions.every(action)))
    && (value.change === undefined || value.change === null || change(value.change));
}

function count(value: unknown): boolean { return typeof value === "number" && Number.isInteger(value) && value >= 0; }
function optionalCount(value: unknown): boolean { return value === null || count(value); }
function step(value: unknown): boolean {
  return record(value) && text(value.id) && text(value.run_id) && text(value.role)
    && ["model", "tool"].includes(String(value.kind)) && text(value.name) && text(value.outcome)
    && count(value.latency_ms) && optionalCount(value.input_tokens) && optionalCount(value.output_tokens)
    && text(value.created_at);
}
function trace(value: unknown): boolean {
  return record(value) && text(value.work_item_id) && Array.isArray(value.steps) && value.steps.length <= 500
    && value.steps.every(step) && count(value.total_tokens) && count(value.total_latency_ms)
    && optionalCount(value.token_budget) && typeof value.truncated === "boolean";
}

export function validWorkResponse(path: string, value: unknown): boolean {
  if (/^\/api\/work-items\/[^/]+\/trace$/.test(path)) return trace(value);
  if (path === "/api/work-items/events") return Array.isArray(value) && value.length <= 50 && value.every(activity);
  if (path === "/api/work-items/repos") return Array.isArray(value) && value.length <= 200 && value.every(repo);
  if (path.startsWith("/api/work-items/repos/")) return repo(value);
  if (path === "/api/work-items" || path === "/api/work-items/closed") {
    // GET lists items; POST creates one and returns its detail.
    return Array.isArray(value) ? value.length <= 200 && value.every(item) : detail(value);
  }
  return detail(value);
}
