"use client";

import { useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { executeWorkflowAction, type WorkflowAction, type WorkflowRun } from "@/lib/agent";
import { draftRelease, type SandboxRepo } from "@/lib/work";

const INPUT = "rounded-md border border-border bg-panel px-3 py-2 text-sm text-foreground";
const TAG = /^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$/;

function repoKey(repo: Pick<SandboxRepo, "account_id" | "resource_id">): string {
  return repo.account_id + "/" + repo.resource_id;
}

export function releaseTarget(action: WorkflowAction): string {
  if (action.kind === "drive_document") return "Google Doc: " + (action.payload.title ?? "untitled");
  return "Draft release " + (action.payload.tag_name ?? "") + " in " + (action.payload.repository ?? "");
}

/** A release agent drafts notes from merged work; the owner approves, and GitHub keeps the release unpublished. */
export function ReleasePanel({ repos, runs, onChange }: {
  repos: SandboxRepo[]; runs: WorkflowRun[]; onChange: () => void;
}) {
  const [choice, setChoice] = useState("");
  const [tag, setTag] = useState("");
  const [previous, setPrevious] = useState("");
  const [note, setNote] = useState("");
  const [doc, setDoc] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  if (!repos.length) return null;
  const target = repos.find((repo) => repoKey(repo) === choice) ?? repos[0];
  const run = async (key: string, task: () => Promise<unknown>, done: string) => {
    setBusy(key); setMessage(null);
    try {
      await task();
      setMessage(done);
      onChange();
    } catch (failure) {
      setMessage(failure instanceof Error ? failure.message : "That did not work.");
    } finally {
      setBusy(null);
    }
  };
  const validTags = TAG.test(tag.trim()) && (!previous.trim() || TAG.test(previous.trim()));
  const approve = (action: WorkflowAction) => {
    const done = action.kind === "drive_document"
      ? "The Google Doc is in your My Drive."
      : "The draft release is on GitHub, unpublished.";
    void run("send:" + action.id, () => executeWorkflowAction(action), done);
  };
  return (
    <details className="text-sm">
      <summary className="text-muted">Release notes</summary>
      <p className="mt-2 text-xs text-muted">
        A release agent reads what changed and drafts release notes. After you approve, GitHub gets an unpublished draft
        release that you publish yourself.
      </p>
      <div className="mt-2 flex flex-wrap items-end gap-2">
        <label className="flex flex-col gap-1 text-xs text-muted">Repository
          <select value={repoKey(target)} onChange={(event) => setChoice(event.target.value)} className={INPUT}>
            {repos.map((repo) => <option key={repoKey(repo)} value={repoKey(repo)}>{repo.name}</option>)}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-xs text-muted">New tag
          <input value={tag} onChange={(event) => setTag(event.target.value)} maxLength={100} className={INPUT} placeholder="v1.4.0" />
        </label>
        <label className="flex flex-col gap-1 text-xs text-muted">Previous tag (optional)
          <input value={previous} onChange={(event) => setPrevious(event.target.value)} maxLength={100} className={INPUT} placeholder="v1.3.0" />
        </label>
        <label className="flex min-w-48 flex-1 flex-col gap-1 text-xs text-muted">Guidance (optional)
          <input value={note} onChange={(event) => setNote(event.target.value)} maxLength={500} className={INPUT}
            placeholder="For example: call out the new board" />
        </label>
        <label className="flex items-center gap-1 text-xs text-muted">
          <input type="checkbox" checked={doc} onChange={(event) => setDoc(event.target.checked)} /> Also draft a Google Doc
        </label>
        <Button size="sm" loading={busy === "release"} disabled={!validTags}
          onClick={() => void run("release", () => draftRelease({
            account_id: target.account_id, resource_id: target.resource_id, tag_name: tag.trim(),
            previous_tag: previous.trim() || null, note: note.trim() || null, google_doc: doc,
          }), "The release agent is writing the notes. The draft appears here for you to approve.")}>
          Draft release notes
        </Button>
      </div>
      {message && <p role="status" className="mt-2 text-xs text-muted">{message}</p>}
      <ul className="mt-2 space-y-2">{runs.map((entry) => (
        <li key={entry.id} className="rounded-md border border-border p-3 text-xs">
          <span className="flex flex-wrap items-center gap-2">
            <span className="flex-1 font-medium">{entry.question}</span>
            <Badge tone={entry.status === "completed" ? "success" : "muted"}>{entry.status}</Badge>
          </span>
          {entry.error && <p className="mt-1 text-danger">{entry.error}</p>}
          {entry.actions.map((action) => (
            <div key={action.id} className="mt-2 rounded border border-border p-2">
              <span className="flex flex-wrap items-center gap-2">
                <span className="flex-1 font-medium">{releaseTarget(action)}</span>
                <Badge tone={action.status === "sent" ? "success" : "muted"}>{action.status}</Badge>
              </span>
              <p className="mt-1 whitespace-pre-wrap">{action.payload.body}</p>
              {action.error && <p className="mt-1 text-danger">{action.error}</p>}
              {action.status === "draft" && (
                <Button size="sm" className="mt-2" loading={busy === "send:" + action.id} onClick={() => approve(action)}>
                  {action.kind === "drive_document" ? "Approve and create the doc" : "Approve and create the draft release"}
                </Button>
              )}
            </div>
          ))}
        </li>
      ))}</ul>
    </details>
  );
}
