import { apiFetch } from "./api";
import type { WorkflowAction, WorkflowRun } from "./agent";

export type WorkStatus = "proposed" | "ready" | "in_progress" | "in_review" | "blocked" | "done" | "rejected";
export type WorkKind = "bug" | "feature" | "question" | "followup";

export interface WorkSourceRef {
  evidence_id: string;
  title: string;
  provider: string | null;
  account_id: string | null;
}
export interface WorkItem {
  id: string;
  title: string;
  kind: WorkKind;
  status: WorkStatus;
  priority: number;
  summary: string;
  acceptance_criteria: string[];
  source_refs: WorkSourceRef[];
  created_by: "user" | "pm";
  created_at: string;
  updated_at: string;
}
export interface WorkEvent {
  id: string;
  actor: string;
  event: string;
  run_id: string | null;
  details: Record<string, unknown>;
  created_at: string;
}
export interface WorkRun {
  id: string;
  role: string;
  status: WorkflowRun["status"];
  error: string | null;
  created_at: string;
}
export interface SandboxRun {
  status: "passed" | "failed" | "error" | "timeout";
  exit_code: number | null;
  output: string;
  finished_at: string | null;
}
export interface ChangeCheck {
  kind: "review" | "qa";
  verdict: "approve" | "request_changes" | "pass" | "fail";
  summary: string;
  findings: Record<string, unknown>[];
  stale: boolean;
  created_at: string;
}
export interface CodeChange {
  id: string;
  repository: string;
  base_branch: string;
  base_sha: string;
  summary: string;
  files: string[];
  status: "draft" | "testing" | "passed" | "failed" | "opened";
  last_test: SandboxRun | null;
  updated_at: string;
  checks?: ChangeCheck[];
}
export interface SandboxRepo {
  account_id: string;
  resource_id: string;
  name: string;
  setup_command: string | null;
  test_command: string | null;
  qa_command?: string | null;
}
export interface WorkItemDetail extends WorkItem {
  events: WorkEvent[];
  runs: WorkRun[];
  actions: WorkflowAction[];
  change?: CodeChange | null;
}
export interface WorkActivity {
  id: string;
  provider: string;
  kind: string;
  title: string;
  occurred_at: string;
}

export interface AgentStep {
  id: string;
  run_id: string;
  role: string;
  kind: "model" | "tool";
  name: string;
  outcome: string;
  latency_ms: number;
  input_tokens: number | null;
  output_tokens: number | null;
  created_at: string;
}

export interface WorkTrace {
  work_item_id: string;
  steps: AgentStep[];
  total_tokens: number;
  total_latency_ms: number;
  token_budget: number | null;
  truncated: boolean;
}

export const WORK_COLUMNS: { status: WorkStatus; label: string }[] = [
  { status: "proposed", label: "Proposed" },
  { status: "ready", label: "Ready" },
  { status: "in_progress", label: "In progress" },
  { status: "in_review", label: "In review" },
  { status: "blocked", label: "Blocked" },
];

export function workItems(signal?: AbortSignal): Promise<WorkItem[]> {
  return apiFetch("/api/work-items", { signal });
}
export function closedWorkItems(signal?: AbortSignal): Promise<WorkItem[]> {
  return apiFetch("/api/work-items/closed", { signal });
}
export function workItem(id: string, signal?: AbortSignal): Promise<WorkItemDetail> {
  return apiFetch(`/api/work-items/${encodeURIComponent(id)}`, { signal });
}
export function createWorkItem(input: { title: string; kind: WorkKind; summary: string }): Promise<WorkItemDetail> {
  return apiFetch("/api/work-items", { method: "POST", body: JSON.stringify(input) });
}
export function moveWorkItem(id: string, to: WorkStatus, note?: string): Promise<WorkItemDetail> {
  return apiFetch(`/api/work-items/${encodeURIComponent(id)}/transition`, {
    method: "POST", body: JSON.stringify({ to, note: note || null }),
  });
}
export function researchWorkItem(id: string): Promise<WorkItemDetail> {
  return apiFetch(`/api/work-items/${encodeURIComponent(id)}/research`, { method: "POST" });
}
export function runTriage(focus: string | null): Promise<WorkflowRun> {
  return apiFetch("/api/work-items/triage", { method: "POST", body: JSON.stringify({ focus }) });
}
export function workActivity(signal?: AbortSignal): Promise<WorkActivity[]> {
  return apiFetch("/api/work-items/events", { signal });
}
export function draftReplies(id: string, note: string | null): Promise<WorkItemDetail> {
  return apiFetch(`/api/work-items/${encodeURIComponent(id)}/draft`, { method: "POST", body: JSON.stringify({ note }) });
}
export function sandboxRepos(signal?: AbortSignal): Promise<SandboxRepo[]> {
  return apiFetch("/api/work-items/repos", { signal });
}
export function saveSandboxRepo(
  repo: Pick<SandboxRepo, "account_id" | "resource_id">,
  commands: { setup_command: string; test_command: string; qa_command: string },
): Promise<SandboxRepo> {
  const path = `/api/work-items/repos/${encodeURIComponent(repo.account_id)}/${encodeURIComponent(repo.resource_id)}`;
  return apiFetch(path, { method: "POST", body: JSON.stringify(commands) });
}
export function buildWorkItem(
  id: string, repo: Pick<SandboxRepo, "account_id" | "resource_id">, note: string | null,
): Promise<WorkItemDetail> {
  return apiFetch(`/api/work-items/${encodeURIComponent(id)}/build`, {
    method: "POST", body: JSON.stringify({ account_id: repo.account_id, resource_id: repo.resource_id, note }),
  });
}
export function preparePullRequest(id: string): Promise<WorkItemDetail> {
  return apiFetch(`/api/work-items/${encodeURIComponent(id)}/pull-request`, { method: "POST" });
}
export function checkWorkItem(id: string): Promise<WorkItemDetail> {
  return apiFetch(`/api/work-items/${encodeURIComponent(id)}/checks`, { method: "POST" });
}
export function workTrace(id: string, signal?: AbortSignal): Promise<WorkTrace> {
  return apiFetch(`/api/work-items/${encodeURIComponent(id)}/trace`, { signal });
}
export interface ReleaseInput {
  account_id: string;
  resource_id: string;
  tag_name: string;
  previous_tag: string | null;
  note: string | null;
  google_doc: boolean;
}
export function releaseRuns(signal?: AbortSignal): Promise<WorkflowRun[]> {
  return apiFetch("/api/work-items/releases", { signal });
}
export function draftRelease(input: ReleaseInput): Promise<WorkflowRun> {
  return apiFetch("/api/work-items/releases", { method: "POST", body: JSON.stringify(input) });
}
