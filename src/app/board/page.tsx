"use client";

import { useCallback, useState } from "react";
import { ListChecks } from "lucide-react";
import { AppShell } from "@/components/layout/app-shell";
import { PageHeading } from "@/components/layout/page-heading";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useResource } from "@/lib/use-resource";
import { timeAgo } from "@/lib/utils";
import { executeWorkflowAction, type WorkflowAction } from "@/lib/agent";
import { AgentTracePanel } from "@/components/workspace/agent-trace-panel";
import { CodeChangePanel, SandboxSettings } from "@/components/workspace/code-change-panel";
import { ReleasePanel, releaseTarget } from "@/components/workspace/release-panel";
import {
  WORK_COLUMNS, closedWorkItems, createWorkItem, draftReplies, moveWorkItem, releaseRuns, researchWorkItem, runTriage,
  sandboxRepos,
  workActivity,
  workItem, workItems, type WorkItem, type WorkItemDetail, type WorkKind, type WorkStatus,
} from "@/lib/work";

const PRIORITY = ["", "Urgent", "High", "Normal", "Low"];
const ACTIONS: Record<WorkStatus, { label: string; to?: WorkStatus; research?: boolean }[]> = {
  proposed: [{ label: "Accept", to: "ready" }, { label: "Reject", to: "rejected" }],
  ready: [{ label: "Start research", research: true }, { label: "Mark done", to: "done" }, { label: "Reject", to: "rejected" }],
  in_progress: [{ label: "Stop", to: "rejected" }],
  in_review: [{ label: "Mark done", to: "done" }, { label: "Back to ready", to: "ready" }, { label: "Reject", to: "rejected" }],
  blocked: [{ label: "Back to ready", to: "ready" }, { label: "Reject", to: "rejected" }],
  done: [{ label: "Reopen", to: "ready" }],
  rejected: [],
};

const APPROVE_LABEL: Record<string, string> = {
  github_pull_request: "Approve and open pull request", drive_document: "Approve and create the doc",
};
const DRAFTABLE: WorkStatus[] = ["ready", "in_review", "done", "blocked"];
const ACTIVITY: Record<string, string> = {
  new_email: "New email", new_message: "New Slack message", issue_opened: "Issue opened", issue_updated: "Issue updated",
  pr_opened: "Pull request opened", pr_updated: "Pull request updated", comment: "New comment", review: "New review",
};

function draftTarget(action: WorkflowAction): string {
  const payload = action.payload;
  if (action.kind === "slack_message") {
    const thread = payload.thread_ts ? " (thread reply)" : "";
    return "Slack #" + (payload.channel ?? "channel") + thread;
  }
  if (action.kind === "drive_document" || action.kind === "github_release") return releaseTarget(action);
  if (action.kind === "github_pull_request") {
    const files = payload.files?.length ? ` (${payload.files.length} files)` : "";
    return "Pull request to " + (payload.repository ?? "") + " " + (payload.base_branch ?? "") + " from " + (payload.branch ?? "") + files;
  }
  if (action.kind === "github_comment") {
    const title = payload.issue_title ? ": " + payload.issue_title : "";
    return "GitHub " + (payload.repository ?? "") + " #" + String(payload.issue_number ?? "") + title;
  }
  const subject = payload.subject ? ": " + payload.subject : "";
  return "Email to " + (payload.recipient ?? "recipient") + subject;
}

function draftTone(status: WorkflowAction["status"]): "success" | "muted" | "warning" {
  if (status === "sent") return "success";
  return status === "draft" ? "muted" : "warning";
}

function researchSummary(item: WorkItemDetail): string | null {
  const latest = [...item.events].reverse().find((entry) => entry.event === "research");
  return latest && typeof latest.details.answer === "string" ? latest.details.answer : null;
}

export default function BoardPage() {
  const open = useResource(workItems);
  const closed = useResource(closedWorkItems);
  const activity = useResource(workActivity);
  const repos = useResource(sandboxRepos);
  const releases = useResource(releaseRuns);
  const [note, setNote] = useState("");
  const [selected, setSelected] = useState<WorkItemDetail | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [focus, setFocus] = useState("");
  const [title, setTitle] = useState("");
  const [kind, setKind] = useState<WorkKind>("followup");

  const refresh = useCallback(() => { open.reload(); closed.reload(); activity.reload(); }, [open, closed, activity]);
  const reloadRepos = repos.reload;
  const act = useCallback(async (key: string, task: () => Promise<WorkItemDetail | null>, done?: string) => {
    setBusy(key); setError(null); setNotice(null);
    try {
      const result = await task();
      if (result) setSelected(result);
      if (done) setNotice(done);
      refresh();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "The board could not be updated.");
    } finally {
      setBusy(null);
    }
  }, [refresh]);

  const items = open.data ?? [];
  const column = (status: WorkStatus) => items.filter((entry) => entry.status === status);
  const card = (entry: WorkItem) => (
    <li key={entry.id}>
      <button type="button" onClick={() => void act("open:" + entry.id, () => workItem(entry.id))}
        className="w-full rounded-lg border border-border bg-panel p-3 text-left hover:border-accent/50" aria-label={`Open ${entry.title}`}>
        <span className="block text-sm font-medium">{entry.title}</span>
        <span className="mt-2 flex flex-wrap items-center gap-2 text-xs text-muted">
          <Badge tone={entry.priority <= 2 ? "warning" : "muted"}>{PRIORITY[entry.priority]}</Badge>
          <span>{entry.kind}</span>
          <span>{entry.created_by === "pm" ? "Proposed by manager agent" : "Added by you"}</span>
          <span>{timeAgo(entry.updated_at)}</span>
        </span>
      </button>
    </li>
  );

  return (
    <AppShell sessionTitle="Work board">
      <div className="ff-page">
        <PageHeading eyebrow="AGENT WORK BOARD" title="Your team's work, waiting on your call."
          action={<Button size="sm" onClick={refresh} loading={open.loading}>Refresh</Button>}>
          A manager agent turns recent activity in your connected apps into proposed items. Accept the ones that matter,
          let a researcher agent gather the evidence, a developer and a tester agent write and test a fix in a sandbox,
          a reviewer and a QA agent check it, and a communicator agent draft the replies. Nothing is sent or opened
          until you approve the exact draft.
        </PageHeading>

        <section aria-label="Board controls" className="flex flex-wrap items-end gap-3">
          <label className="flex min-w-56 flex-1 flex-col gap-1 text-xs text-muted">Triage focus (optional)
            <input value={focus} onChange={(event) => setFocus(event.target.value)} maxLength={300}
              className="rounded-md border border-border bg-panel px-3 py-2 text-sm text-foreground" placeholder="For example: payments release" />
          </label>
          <Button size="sm" loading={busy === "triage"} onClick={() => void act("triage", async () => {
            await runTriage(focus.trim() || null);
            return null;
          }, "The manager agent is triaging. New proposals appear here when it finishes.")}>
            <ListChecks size={14} /> Run triage
          </Button>
          <form className="flex flex-1 flex-wrap items-end gap-2" onSubmit={(event) => {
            event.preventDefault();
            const value = title.trim();
            if (value.length < 3) return;
            void act("create", async () => {
              const created = await createWorkItem({ title: value, kind, summary: "" });
              setTitle("");
              return created;
            });
          }}>
            <label className="flex min-w-56 flex-1 flex-col gap-1 text-xs text-muted">New item
              <input value={title} onChange={(event) => setTitle(event.target.value)} maxLength={160}
                className="rounded-md border border-border bg-panel px-3 py-2 text-sm text-foreground" placeholder="What needs doing?" />
            </label>
            <label className="flex flex-col gap-1 text-xs text-muted">Kind
              <select value={kind} onChange={(event) => setKind(event.target.value as WorkKind)}
                className="rounded-md border border-border bg-panel px-3 py-2 text-sm text-foreground">
                <option value="followup">Follow-up</option><option value="bug">Bug</option>
                <option value="feature">Feature</option><option value="question">Question</option>
              </select>
            </label>
            <Button size="sm" type="submit" loading={busy === "create"}>Add</Button>
          </form>
        </section>

        <SandboxSettings repos={repos.data ?? []} onSaved={reloadRepos} />
        <ReleasePanel repos={repos.data ?? []} runs={releases.data ?? []} onChange={releases.reload} />

        {(activity.data?.length ?? 0) > 0 && (
          <details className="text-sm"><summary className="text-muted">New activity for the next triage ({activity.data?.length})</summary>
            <ul className="mt-2 space-y-1 text-xs text-muted">{activity.data?.map((entry) => (
              <li key={entry.id}>{ACTIVITY[entry.kind] ?? entry.kind} · {entry.title} · {timeAgo(entry.occurred_at)}</li>
            ))}</ul>
          </details>
        )}

        {error && <p role="alert" className="rounded-md border border-danger/40 bg-danger/10 p-3 text-sm text-danger">{error}</p>}
        {notice && <p role="status" className="text-sm text-muted">{notice}</p>}
        {open.error && <p role="alert" className="text-sm text-danger">{open.error}</p>}
        {open.loading && <p role="status" className="text-sm text-muted">Loading the board…</p>}

        <div className="grid gap-4 lg:grid-cols-5">
          {WORK_COLUMNS.map(({ status, label }) => (
            <section key={status} aria-label={label} className="min-w-0">
              <h2 className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted">{label} ({column(status).length})</h2>
              <ul className="space-y-2">{column(status).map(card)}</ul>
            </section>
          ))}
        </div>
        {!open.loading && !open.error && !items.length && (
          <p className="rounded-lg border border-dashed border-border p-8 text-center text-sm text-muted">
            The board is empty. Run triage, or add an item yourself.
          </p>
        )}

        {selected && (
          <section aria-label="Work item details" className="space-y-3 rounded-lg border border-border bg-panel p-4">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="flex-1 text-base font-semibold">{selected.title}</h2>
              <Badge tone="accent">{selected.status.replace("_", " ")}</Badge>
              <Button size="sm" variant="ghost" onClick={() => setSelected(null)}>Close</Button>
            </div>
            {selected.summary && <p className="whitespace-pre-wrap text-sm">{selected.summary}</p>}
            {selected.acceptance_criteria.length > 0 && (
              <div><h3 className="text-xs font-semibold uppercase text-muted">Done when</h3>
                <ul className="list-disc pl-5 text-sm">{selected.acceptance_criteria.map((entry) => <li key={entry}>{entry}</li>)}</ul></div>
            )}
            {selected.source_refs.length > 0 && (
              <div><h3 className="text-xs font-semibold uppercase text-muted">Based on</h3>
                <ul className="text-sm">{selected.source_refs.map((ref) => <li key={ref.evidence_id}>{ref.provider ? `${ref.provider}: ` : ""}{ref.title}</li>)}</ul></div>
            )}
            {researchSummary(selected) && (
              <div><h3 className="text-xs font-semibold uppercase text-muted">Research findings</h3>
                <p className="whitespace-pre-wrap text-sm">{researchSummary(selected)}</p></div>
            )}
            {selected.runs[0]?.error && <p className="text-sm text-danger">Last agent run: {selected.runs[0].error}</p>}
            <CodeChangePanel item={selected} repos={repos.data ?? []} busy={busy} act={act} />
            {selected.actions.length > 0 && (
              <div><h3 className="text-xs font-semibold uppercase text-muted">Drafts waiting for you</h3>
                <ul className="mt-1 space-y-2">{selected.actions.map((action) => (
                  <li key={action.id} className="rounded-md border border-border p-3 text-sm">
                    <span className="flex flex-wrap items-center gap-2">
                      <span className="flex-1 font-medium">{draftTarget(action)}</span>
                      <Badge tone={draftTone(action.status)}>{action.status}</Badge>
                    </span>
                    <p className="mt-2 whitespace-pre-wrap">{action.payload.body ?? action.payload.text}</p>
                    {action.error && <p className="mt-1 text-xs text-danger">{action.error}</p>}
                    {action.status === "draft" && (
                      <Button size="sm" className="mt-2" loading={busy === "send:" + action.id}
                        onClick={() => void act("send:" + action.id, async () => {
                          await executeWorkflowAction(action);
                          return workItem(selected.id);
                        }, "Done. Check the result on the draft.")}>
                        {APPROVE_LABEL[action.kind ?? ""] ?? "Approve and send"}
                      </Button>
                    )}
                  </li>
                ))}</ul>
              </div>
            )}
            {DRAFTABLE.includes(selected.status) && (
              <div className="flex flex-wrap items-end gap-2">
                <label className="flex min-w-56 flex-1 flex-col gap-1 text-xs text-muted">What should the reply say? (optional)
                  <input value={note} onChange={(event) => setNote(event.target.value)} maxLength={500}
                    className="rounded-md border border-border bg-panel px-3 py-2 text-sm text-foreground" placeholder="For example: tell Sara the fix ships Friday" />
                </label>
                <Button size="sm" loading={busy === "draft"} onClick={() => void act("draft", async () => {
                  const result = await draftReplies(selected.id, note.trim() || null);
                  setNote("");
                  return result;
                }, "The communicator agent is drafting. Drafts appear here for you to review and send.")}>Draft replies</Button>
              </div>
            )}
            <div className="flex flex-wrap gap-2">
              {ACTIONS[selected.status].map((action) => (
                <Button key={action.label} size="sm" variant={action.to === "rejected" ? "ghost" : undefined}
                  loading={busy === action.label}
                  onClick={() => void act(action.label, () => action.research
                    ? researchWorkItem(selected.id)
                    : moveWorkItem(selected.id, action.to as WorkStatus),
                  action.research ? "The researcher agent is gathering evidence." : undefined)}>
                  {action.label}
                </Button>
              ))}
            </div>
            <AgentTracePanel key={selected.id} itemId={selected.id} />
            <details className="text-xs text-muted"><summary>History</summary>
              <ul className="mt-2 space-y-1">{selected.events.map((entry) => (
                <li key={entry.id}>{timeAgo(entry.created_at)}: {entry.actor} {entry.event}
                  {typeof entry.details.to === "string" ? ` → ${entry.details.to}` : ""}</li>
              ))}</ul>
            </details>
          </section>
        )}

        {(closed.data?.length ?? 0) > 0 && (
          <details className="text-sm"><summary className="text-muted">Done and rejected ({closed.data?.length})</summary>
            <ul className="mt-2 space-y-2">{closed.data?.map(card)}</ul>
          </details>
        )}
      </div>
    </AppShell>
  );
}
