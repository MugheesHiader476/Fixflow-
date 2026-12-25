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

describe("work board contracts", () => {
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

describe("work board gateway routes", () => {
  beforeEach(() => {
    vi.stubEnv("CONNECTORS__PUBLIC_URL", "");
    vi.stubEnv("INTERNAL_API_URL", "https://backend.example.test");
    vi.stubEnv("FIXFLOW_API_TOKEN", "test-only-server-token-with-32-characters");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json([])));
  });
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

  it("allows only the board routes the page uses", async () => {
    for (const path of ["api/work-items", "api/work-items/closed", `api/work-items/${id}`]) {
      expect((await proxyBackend(new Request(`http://localhost/api/backend/${path}`), path)).status).toBe(200);
    }
    for (const path of ["api/work-items", "api/work-items/triage", `api/work-items/${id}/transition`, `api/work-items/${id}/research`]) {
      expect((await proxyBackend(new Request(`http://localhost/api/backend/${path}`, { method: "POST" }), path)).status).toBe(200);
    }
    vi.mocked(fetch).mockClear();
    for (const path of [`api/work-items/${id}/execute`, "api/work-items/closed"]) {
      expect((await proxyBackend(new Request(`http://localhost/api/backend/${path}`, { method: "POST" }), path)).status).toBe(404);
    }
    expect(fetch).not.toHaveBeenCalled();
  });
});
