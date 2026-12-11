import { describe, expect, it } from "vitest";
import { validEvidenceResponse, type EvidenceAnswer } from "@/lib/evidence-contracts";

function result(): EvidenceAnswer {
  return {
    status: "evidence_only", text: "Source evidence is available.", claims: [], model: null,
    input_tokens: null, output_tokens: null, elapsed_ms: 30,
    evidence: { coverage: "project_indexed_snapshots", warnings: ["Snapshot coverage only."], elapsed_ms: 20, evidence_tokens: 45, model_calls: 0, embedding_calls: 0, embedding_input_tokens: null, retrieval: "lexical",
      passages: [{ score: 1, reason: "match", passage: { id: "p-evidence", source_id: "source-1", source_hash: "a".repeat(64), canonical_hash: "b".repeat(64), ordinal: 0, kind: "prose", tokens: 45,
        prefix: "Project: Atlas\nSource: Weekly Report\nSection: Release blockers\nDate: 2026-10-16", content: "Payment testing is incomplete.", warnings: [],
        spans: [{ block_id: "block-1", start: 0, end: 30, unit: "characters", provenance: { page: 2, line_start: null, line_end: null, sheet: null, cell_range: null } }],
      } }],
    },
  };
}

describe("evidence receipt validation", () => {
  it("rejects missing spans, oversized passages and fabricated citation quotes", () => {
    const good = result();
    expect(validEvidenceResponse("/api/evidence/answer", good)).toBe(true);
    const missing = result(); missing.evidence.passages[0].passage.spans = [];
    expect(validEvidenceResponse("/api/evidence/answer", missing)).toBe(false);
    const large = result(); large.evidence.passages[0].passage.tokens = 651;
    expect(validEvidenceResponse("/api/evidence/answer", large)).toBe(false);
    const invented = result(); invented.status = "answered"; invented.claims = [{ text: "Claim", citations: [{ passage_id: "p-evidence", quote: "Invented evidence" }] }];
    expect(validEvidenceResponse("/api/evidence/answer", invented)).toBe(false);
    invented.claims[0].citations[0].quote = "Payment testing is incomplete.";
    expect(validEvidenceResponse("/api/evidence/answer", invented)).toBe(true);
  });

  it("rejects invalid embedding receipts and usage", () => {
    const receipt = { source_id: "source", prepared: 16, remaining: 4, embedding_calls: 1, status: "queued", active: false, error: null, input_tokens: 123, elapsed_ms: 20 };
    expect(validEvidenceResponse("/api/evidence/sources/source/embed", receipt)).toBe(true);
    expect(validEvidenceResponse("/api/evidence/sources/source/embed", { ...receipt, remaining: -1 })).toBe(false);
    expect(validEvidenceResponse("/api/evidence/sources/source/embed", { ...receipt, embedding_calls: -1 })).toBe(false);
    expect(validEvidenceResponse("/api/evidence/sources/source/embedding-status", { ...receipt, embedding_calls: 2 })).toBe(true);
    expect(validEvidenceResponse("/api/evidence/sources/source/embed", { ...receipt, status: "unknown" })).toBe(false);
    const bad = result(); bad.evidence.embedding_calls = 2;
    expect(validEvidenceResponse("/api/evidence/answer", bad)).toBe(false);
  });
});
