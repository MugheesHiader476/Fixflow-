import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { proxyBackend } from "@/lib/server/backend-proxy";
import { validResponse } from "@/lib/response-validation";

vi.mock("@clerk/nextjs/server", () => ({ auth: async () => ({ userId: "user_verified" }) }));

const id = "11111111-1111-4111-8111-111111111111";
const item = {
  id, title: "Fix failing payment tests", kind: "bug", status: "proposed", priority: 2,
  summary: "Integration tests fail.", acceptance_criteria: ["Tests pass"],
  source_refs: [{ evidence_id: "e-" + "a".repeat(32), title: "Atlas release", provider: "gmail", account_id: id }],
  created_by: "pm", created_at: "2026-12-25T10:00:00Z", updated_at: "2026-12-25T10:00:00Z",
};
const detail = {
  ...item, events: [{ id, actor: "pm", event: "created", run_id: id, details: { status: "proposed" }, created_at: item.created_at }],
  runs: [{ id, role: "researcher", status: "completed", error: null, created_at: item.created_at }],
};

const draft = {
  id, account_id: id, kind: "slack_message", status: "draft", provider_message_id: null, error: null,
  payload: { channel_id: "C123", channel: "project", thread_ts: null, text: "Update", evidence_ids: [] },
  payload_hash: "a".repeat(64),
};

describe("work board contracts", () => {
  it("accepts drafts and new activity, and rejects unknown draft kinds", () => {
    expect(validResponse(`/api/work-items/${id}`, { ...detail, actions: [draft] })).toBe(true);
    expect(validResponse(`/api/work-items/${id}/draft`, { ...detail, actions: [{ ...draft, kind: "sms" }] }, "POST")).toBe(false);
    expect(validResponse("/api/work-items/events", [{ id, provider: "gmail", kind: "new_email", title: "Atlas", occurred_at: item.created_at }])).toBe(true);
    expect(validResponse("/api/work-items/events", [{ id, provider: "gmail" }])).toBe(false);
  });
  it("accepts board lists and item details", () => {
    expect(validResponse("/api/work-items", [item])).toBe(true);
    expect(validResponse("/api/work-items/closed", [])).toBe(true);
    expect(validResponse("/api/work-items", detail, "POST")).toBe(true);
    expect(validResponse(`/api/work-items/${id}`, detail)).toBe(true);
    expect(validResponse(`/api/work-items/${id}/transition`, detail, "POST")).toBe(true);
  });
  it("rejects unknown statuses, priorities and creators", () => {
    expect(validResponse("/api/work-items", [{ ...item, status: "shipped" }])).toBe(false);
    expect(validResponse("/api/work-items", [{ ...item, priority: 9 }])).toBe(false);
    expect(validResponse(`/api/work-items/${id}`, { ...detail, created_by: "email" })).toBe(false);
    expect(validResponse(`/api/work-items/${id}`, item)).toBe(false);
  });
});

describe("agent trace contracts", () => {
  const step = {
    id, run_id: id, role: "researcher", kind: "tool", name: "read_resource", outcome: "ok", latency_ms: 120,
    input_tokens: null, output_tokens: null, created_at: item.created_at,
  };
  const trace = { work_item_id: id, steps: [step], total_tokens: 130, total_latency_ms: 120, token_budget: 300000, truncated: false };
  it("accepts a work item trace and rejects malformed steps", () => {
    expect(validResponse(`/api/work-items/${id}/trace`, trace)).toBe(true);
    expect(validResponse(`/api/work-items/${id}/trace`, { ...trace, token_budget: null })).toBe(true);
    expect(validResponse(`/api/work-items/${id}/trace`, { ...trace, steps: [{ ...step, kind: "shell" }] })).toBe(false);
    expect(validResponse(`/api/work-items/${id}/trace`, { ...trace, steps: [{ ...step, latency_ms: -1 }] })).toBe(false);
    expect(validResponse(`/api/work-items/${id}/trace`, detail)).toBe(false);
  });
});

describe("sandbox build contracts", () => {
  const change = {
    id, repository: "acme/payments", base_branch: "main", base_sha: "b".repeat(40), summary: "Fix rounding",
    files: ["src/pay.py", "tests/test_pay.py"], status: "passed",
    last_test: { status: "passed", exit_code: 0, output: "2 passed", finished_at: item.created_at }, updated_at: item.created_at,
  };
  const pullRequest = {
    ...draft, kind: "github_pull_request",
    payload: { repository: "acme/payments", base_branch: "main", branch: "fixflow/1111-fix", title: "Fix", body: "Why", files: ["src/pay.py"] },
  };
  it("accepts code changes, pull request drafts and repository settings", () => {
    expect(validResponse(`/api/work-items/${id}/build`, { ...detail, change }, "POST")).toBe(true);
    expect(validResponse(`/api/work-items/${id}/pull-request`, { ...detail, change, actions: [pullRequest] }, "POST")).toBe(true);
    expect(validResponse(`/api/work-items/${id}`, { ...detail, change: null })).toBe(true);
    const repo = { account_id: id, resource_id: "42", name: "acme/payments", setup_command: null, test_command: "pytest -q" };
    expect(validResponse("/api/work-items/repos", [repo])).toBe(true);
    expect(validResponse(`/api/work-items/repos/${id}/42`, repo, "POST")).toBe(true);
    expect(validResponse("/api/work-items/repos", [{ ...repo, name: 3 }])).toBe(false);
  });
  it("accepts review and QA results and rejects unknown verdicts", () => {
    const review = { kind: "review", verdict: "request_changes", summary: "One problem", findings: [{ path: "src/pay.py", severity: "major", comment: "Rounds twice" }], stale: false, created_at: item.created_at };
    const qa = { kind: "qa", verdict: "pass", summary: "All met", findings: [{ criterion: "Tests pass", status: "met", evidence: "2 passed" }], stale: true, created_at: item.created_at };
    expect(validResponse(`/api/work-items/${id}/checks`, { ...detail, change: { ...change, checks: [review, qa] } }, "POST")).toBe(true);
    expect(validResponse(`/api/work-items/${id}`, { ...detail, change: { ...change, checks: [{ ...review, verdict: "lgtm" }] } })).toBe(false);
    expect(validResponse("/api/work-items/repos", [{ account_id: id, resource_id: "42", name: "a/b", setup_command: null, test_command: "pytest", qa_command: "npx playwright test" }])).toBe(true);
  });
  it("rejects unknown change and sandbox run states", () => {
    expect(validResponse(`/api/work-items/${id}`, { ...detail, change: { ...change, status: "merged" } })).toBe(false);
    expect(validResponse(`/api/work-items/${id}`, { ...detail, change: { ...change, last_test: { status: "ok" } } })).toBe(false);
  });
});

describe("release notes contracts", () => {
  const release = {
    ...draft, kind: "github_release",
    payload: { repository: "acme/payments", tag_name: "v1.4.0", name: "v1.4.0", body: "Fixes", target: "main" },
  };
  it("accepts release and Google Doc drafts on items and rejects unknown kinds", () => {
    const doc = { ...draft, kind: "drive_document", payload: { title: "Release notes", body: "Fixes" } };
    expect(validResponse(`/api/work-items/${id}`, { ...detail, actions: [release, doc] })).toBe(true);
    expect(validResponse(`/api/work-items/${id}`, { ...detail, actions: [{ ...doc, kind: "drive_folder" }] })).toBe(false);
  });
  it("validates release runs as workflow runs", () => {
    expect(validResponse("/api/work-items/releases", [{ id }])).toBe(false);
    expect(validResponse("/api/work-items/releases", { id }, "POST")).toBe(false);
  });
});

describe("work board gateway routes", () => {
  beforeEach(() => {
    vi.stubEnv("CONNECTORS__PUBLIC_URL", "");
    vi.stubEnv("INTERNAL_API_URL", "https://backend.example.test");
    vi.stubEnv("FIXFLOW_API_TOKEN", "test-only-server-token-with-32-characters");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json([])));
  });
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

  it("allows only the board routes the page uses", async () => {
    for (const path of ["api/work-items", "api/work-items/closed", "api/work-items/events", "api/work-items/repos", "api/work-items/releases", `api/work-items/${id}`, `api/work-items/${id}/trace`]) {
      expect((await proxyBackend(new Request(`http://localhost/api/backend/${path}`), path)).status).toBe(200);
    }
    for (const path of ["api/work-items", "api/work-items/triage", "api/work-items/releases", `api/work-items/${id}/transition`, `api/work-items/${id}/research`, `api/work-items/${id}/draft`,
      `api/work-items/${id}/build`, `api/work-items/${id}/pull-request`, `api/work-items/${id}/checks`, `api/work-items/repos/${id}/42`]) {
      expect((await proxyBackend(new Request(`http://localhost/api/backend/${path}`, { method: "POST" }), path)).status).toBe(200);
    }
    vi.mocked(fetch).mockClear();
    for (const path of [`api/work-items/${id}/execute`, `api/work-items/${id}/trace`, "api/work-items/closed", "api/work-items/events",
      "api/work-items/repos", `api/work-items/repos/${id}/a/b`, "internal/sandbox/jobs/claim"]) {
      expect((await proxyBackend(new Request(`http://localhost/api/backend/${path}`, { method: "POST" }), path)).status).toBe(404);
    }
    expect(fetch).not.toHaveBeenCalled();
  });
});
