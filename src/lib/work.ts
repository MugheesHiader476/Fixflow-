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
export interface WorkItemDetail extends WorkItem {
  events: WorkEvent[];
  runs: WorkRun[];
  actions: WorkflowAction[];
}
export interface WorkActivity {
  id: string;
  provider: string;
  kind: string;
  title: string;
  occurred_at: string;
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
