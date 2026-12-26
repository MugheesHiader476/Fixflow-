"use client";

import { useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  buildWorkItem, preparePullRequest, saveSandboxRepo, type CodeChange, type SandboxRepo, type WorkItemDetail,
} from "@/lib/work";

type Act = (key: string, task: () => Promise<WorkItemDetail | null>, done?: string) => Promise<void>;

const BUILDABLE = new Set(["ready", "in_review", "blocked"]);
const CHANGE_LABEL: Record<CodeChange["status"], string> = {
  draft: "Being written", testing: "Tests running", passed: "Tests passed", failed: "Tests failed", opened: "Pull request opened",
};
const INPUT = "rounded-md border border-border bg-panel px-3 py-2 text-sm text-foreground";

function repoKey(repo: Pick<SandboxRepo, "account_id" | "resource_id">): string {
  return repo.account_id + "/" + repo.resource_id;
}

export function changeTone(status: CodeChange["status"]): "success" | "warning" | "muted" {
  if (status === "passed" || status === "opened") return "success";
  return status === "failed" ? "warning" : "muted";
}

/** The owner's setup and test commands per connected GitHub repository. Agents can never change these. */
export function SandboxSettings({ repos, onSaved }: { repos: SandboxRepo[]; onSaved: () => void }) {
  const [drafts, setDrafts] = useState<Record<string, { setup_command: string; test_command: string }>>({});
  const [saving, setSaving] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  if (!repos.length) return null;
  const value = (repo: SandboxRepo) => drafts[repoKey(repo)] ?? {
    setup_command: repo.setup_command ?? "", test_command: repo.test_command ?? "",
  };
  const update = (repo: SandboxRepo, field: "setup_command" | "test_command", text: string) =>
    setDrafts((current) => ({ ...current, [repoKey(repo)]: { ...value(repo), [field]: text } }));
  const save = async (repo: SandboxRepo) => {
    setSaving(repoKey(repo)); setMessage(null);
    try {
      await saveSandboxRepo(repo, value(repo));
      setMessage("Saved the commands for " + repo.name + ".");
      onSaved();
    } catch (failure) {
      setMessage(failure instanceof Error ? failure.message : "The commands could not be saved.");
    } finally {
      setSaving(null);
    }
  };
  return (
    <details className="text-sm">
      <summary className="text-muted">Sandbox test commands for developer agents ({repos.length} repositories)</summary>
      <p className="mt-2 text-xs text-muted">
        Builds run these commands in the separate sandbox container, never in the backend. Agents cannot change them.
      </p>
      <ul className="mt-2 space-y-3">{repos.map((repo) => (
        <li key={repoKey(repo)} className="flex flex-wrap items-end gap-2">
          <span className="w-full text-xs font-medium">{repo.name}</span>
          <label className="flex min-w-48 flex-1 flex-col gap-1 text-xs text-muted">Setup (optional)
            <input value={value(repo).setup_command} maxLength={500} className={INPUT} placeholder="pip install -r requirements.txt"
              onChange={(event) => update(repo, "setup_command", event.target.value)} />
          </label>
          <label className="flex min-w-48 flex-1 flex-col gap-1 text-xs text-muted">Test command
            <input value={value(repo).test_command} maxLength={500} className={INPUT} placeholder="pytest -q"
              onChange={(event) => update(repo, "test_command", event.target.value)} />
          </label>
          <Button size="sm" loading={saving === repoKey(repo)} disabled={!value(repo).test_command.trim()}
            onClick={() => void save(repo)}>Save</Button>
        </li>
      ))}</ul>
      {message && <p role="status" className="mt-2 text-xs text-muted">{message}</p>}
    </details>
  );
}

/** Build a fix for one item, follow its sandbox test runs, and draft a pull request once tests pass. */
export function CodeChangePanel({ item, repos, busy, act }: {
  item: WorkItemDetail; repos: SandboxRepo[]; busy: string | null; act: Act;
}) {
  const ready = repos.filter((repo) => repo.test_command);
  const [choice, setChoice] = useState("");
  const [note, setNote] = useState("");
  const change = item.change ?? null;
  const target = ready.find((repo) => repoKey(repo) === choice) ?? ready[0];
  const hasDraft = item.actions.some((action) => action.kind === "github_pull_request" && action.status === "draft");
  return (
    <div className="space-y-2">
      {change && (
        <div className="rounded-md border border-border p-3 text-sm">
          <span className="flex flex-wrap items-center gap-2">
            <span className="flex-1 font-medium">Code change in {change.repository}</span>
            <Badge tone={changeTone(change.status)}>{CHANGE_LABEL[change.status]}</Badge>
          </span>
          {change.summary && <p className="mt-2 whitespace-pre-wrap">{change.summary}</p>}
          {change.files.length > 0 && <p className="mt-1 text-xs text-muted">Files: {change.files.join(", ")}</p>}
          {change.last_test && (
            <details className="mt-2 text-xs"><summary className="text-muted">
              Last sandbox run: {change.last_test.status}
              {change.last_test.exit_code === null ? "" : ` (exit code ${change.last_test.exit_code})`}
            </summary>
              <pre className="mt-1 max-h-64 overflow-auto whitespace-pre-wrap rounded bg-background p-2">{change.last_test.output}</pre>
            </details>
          )}
          {change.status === "passed" && !hasDraft && (
            <Button size="sm" className="mt-2" loading={busy === "pull-request"}
              onClick={() => void act("pull-request", () => preparePullRequest(item.id),
                "The pull request draft is ready below. It opens only when you approve it.")}>Prepare pull request</Button>
          )}
        </div>
      )}
      {BUILDABLE.has(item.status) && (ready.length ? (
        <div className="flex flex-wrap items-end gap-2">
          <label className="flex flex-col gap-1 text-xs text-muted">Repository
            <select value={target ? repoKey(target) : ""} onChange={(event) => setChoice(event.target.value)} className={INPUT}>
              {ready.map((repo) => <option key={repoKey(repo)} value={repoKey(repo)}>{repo.name}</option>)}
            </select>
          </label>
          <label className="flex min-w-56 flex-1 flex-col gap-1 text-xs text-muted">Guidance for the developer (optional)
            <input value={note} onChange={(event) => setNote(event.target.value)} maxLength={500} className={INPUT}
              placeholder="For example: keep the public API unchanged" />
          </label>
          <Button size="sm" loading={busy === "build"} disabled={!target} onClick={() => target && void act("build", async () => {
            const result = await buildWorkItem(item.id, target, note.trim() || null);
            setNote("");
            return result;
          }, "The developer agent is writing a change. A tester agent checks it once its tests pass.")}>Build a fix</Button>
        </div>
      ) : (
        <p className="text-xs text-muted">To build a fix, set a test command for a connected GitHub repository under sandbox test commands.</p>
      ))}
    </div>
  );
}
