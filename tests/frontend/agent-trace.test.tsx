import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const work = vi.hoisted(() => ({ workTrace: vi.fn() }));
vi.mock("@/lib/work", () => work);

import { AgentTracePanel } from "@/components/workspace/agent-trace-panel";

const id = "11111111-1111-4111-8111-111111111111";
const at = "2026-12-26T10:00:00Z";

afterEach(() => vi.clearAllMocks());

describe("agent trace panel", () => {
  it("loads the steps only when opened and shows outcome, time and tokens", async () => {
    work.workTrace.mockResolvedValue({
      work_item_id: id, total_tokens: 130, total_latency_ms: 1520, token_budget: 300000, truncated: false,
      steps: [
        { id: "a", run_id: id, role: "researcher", kind: "model", name: "chat", outcome: "ok", latency_ms: 1400, input_tokens: 100, output_tokens: 30, created_at: at },
        { id: "b", run_id: id, role: "researcher", kind: "tool", name: "read_resource", outcome: "rate_limited", latency_ms: 120, input_tokens: null, output_tokens: null, created_at: at },
      ],
    });
    const { container } = render(<AgentTracePanel itemId={id} />);
    expect(work.workTrace).not.toHaveBeenCalled();
    const details = container.querySelector("details") as HTMLDetailsElement;
    details.open = true;
    fireEvent(details, new Event("toggle"));
    expect(await screen.findByText(/2 steps · 130 tokens of 300,000 budget · 1.5 s/)).toBeTruthy();
    expect(screen.getByText("Model call")).toBeTruthy();
    expect(screen.getByText("read_resource")).toBeTruthy();
    expect(screen.getByText("rate limited")).toBeTruthy();
    expect(screen.getByText("130 tok")).toBeTruthy();
    expect(work.workTrace).toHaveBeenCalledWith(id);
  });

  it("reports a failed load without crashing", async () => {
    work.workTrace.mockRejectedValue(new Error("offline"));
    const { container } = render(<AgentTracePanel itemId={id} />);
    const details = container.querySelector("details") as HTMLDetailsElement;
    details.open = true;
    fireEvent(details, new Event("toggle"));
    expect((await screen.findByRole("alert")).textContent).toContain("Could not load the agent steps.");
  });
});
