"use client";

import { useState } from "react";
import { Badge } from "@/components/ui/badge";
import { workTrace, type AgentStep, type WorkTrace } from "@/lib/work";

function stepTone(step: AgentStep): "success" | "warning" | "muted" {
  if (step.outcome === "ok" || step.outcome === "answered") return "success";
  return step.outcome === "waiting" || step.outcome === "repeated" ? "muted" : "warning";
}

function seconds(milliseconds: number): string {
  return milliseconds < 1000 ? `${milliseconds} ms` : `${(milliseconds / 1000).toFixed(1)} s`;
}

function stepTokens(step: AgentStep): number | null {
  if (step.input_tokens === null && step.output_tokens === null) return null;
  return (step.input_tokens ?? 0) + (step.output_tokens ?? 0);
}

/** Every model and tool step the agents took on one item: loaded when the owner opens it, never polled. */
export function AgentTracePanel({ itemId }: { itemId: string }) {
  const [trace, setTrace] = useState<WorkTrace | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function load() {
    setError(null);
    try {
      setTrace(await workTrace(itemId));
    } catch {
      setError("Could not load the agent steps.");
    }
  }

  return (
    <details className="text-xs" onToggle={(event) => { if (event.currentTarget.open) void load(); }}>
      <summary className="text-muted">Agent steps</summary>
      {error && <p role="alert" className="mt-2 text-danger">{error}</p>}
      {trace && (
        <div className="mt-2 space-y-2">
          <p className="text-muted">
            {trace.steps.length} steps · {trace.total_tokens.toLocaleString()} tokens
            {trace.token_budget ? ` of ${trace.token_budget.toLocaleString()} budget` : ""} · {seconds(trace.total_latency_ms)}
            {trace.truncated ? " · showing the first 500" : ""}
          </p>
          {trace.steps.length === 0 ? <p className="text-muted">No agent has worked on this item yet.</p> : (
            <ol className="space-y-1" aria-label="Agent steps">
              {trace.steps.map((step) => (
                <li key={step.id} className="flex flex-wrap items-center gap-2 rounded border border-border px-2 py-1">
                  <span className="w-20 font-medium">{step.role}</span>
                  <span className="flex-1">{step.kind === "model" ? "Model call" : step.name}</span>
                  <Badge tone={stepTone(step)}>{step.outcome.replaceAll("_", " ")}</Badge>
                  <span className="w-16 text-right text-muted">{seconds(step.latency_ms)}</span>
                  <span className="w-20 text-right text-muted">
                    {stepTokens(step) === null ? "" : `${stepTokens(step)?.toLocaleString()} tok`}
                  </span>
                </li>
              ))}
            </ol>
          )}
        </div>
      )}
    </details>
  );
}
