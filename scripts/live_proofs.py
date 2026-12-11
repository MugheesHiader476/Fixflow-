"""Live negative-path proofs against a running backend (native or Docker). Never prints credentials.

Drives the real HTTP API as two synthetic owners through the gateway contract (bearer FIXFLOW_API_TOKEN +
x-fixflow-user-id), which is exactly what the Clerk gateway sends. Uploads the pipeline fixture corpus (OCR
included) for owner A and proves: parsing/OCR, lexical and hybrid retrieval, per-owner isolation for every
source and evidence route, deactivation and index removal. Writes .local/proofs/backend.json.

  myenev/bin/python -m scripts.live_proofs [--backend http://127.0.0.1:8000]
  myenev/bin/python -m scripts.live_proofs --embeddings-down   # run while Ollama is stopped
"""

from __future__ import annotations

import argparse
import json
import secrets
import time
from pathlib import Path

import httpx

from backend.config import get_settings

FIXTURES = Path("backend/tests/fixtures/pipeline")
OCR_PHRASE = "Validate tokens before opening a session."
PENDING = {"uploaded", "processing", "chunked", "ready_for_embedding", "embedding"}
# Uncertain layouts are never released; they must fail visibly with a review reason (test_difficult_content.py).
HELD_FOR_REVIEW = {"difficult-layout.pdf", "rotated-layout.pdf"}
PROJECT = "workspace"  # every parsed source is indexed and embedded automatically under this project


class Api:
    def __init__(self, base: str, owner: str) -> None:
        token = get_settings().fixflow_api_token
        if token is None:
            raise SystemExit("FIXFLOW_API_TOKEN is not configured")
        self.client = httpx.Client(
            base_url=base.rstrip("/") + "/api", timeout=120, follow_redirects=False, trust_env=False,
            headers={"Authorization": "Bearer " + token.get_secret_value(), "x-fixflow-user-id": owner},
        )

    def call(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        while True:
            response = self.client.request(method, path, **kwargs)  # type: ignore[arg-type]
            if response.status_code != 429:
                return response
            time.sleep(min(60, int(response.headers.get("retry-after", "5"))))


def check(results: list[dict[str, object]], name: str, passed: bool, detail: object = None) -> None:
    results.append({"check": name, "passed": passed, "detail": detail})
    print(("PASS " if passed else "FAIL ") + name + (f" — {detail}" if detail is not None else ""), flush=True)


def wait_parsed(api: Api, source_id: str, timeout: float = 600) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while True:
        body: dict[str, object] = api.call("GET", f"/sources/{source_id}/status").json()
        if body["status"] not in PENDING or time.monotonic() > deadline:
            return body
        time.sleep(2)


def search(api: Api, question: str, source_ids: list[str], retrieval: str = "lexical") -> httpx.Response:
    return api.call("POST", "/evidence/search", json={
        "question": question, "project": PROJECT, "source_ids": source_ids, "retrieval": retrieval,
    })


def texts(response: httpx.Response) -> str:
    if response.status_code != 200:
        return ""
    return " ".join(hit["passage"]["content"] for hit in response.json()["passages"])


def embeddings_down(base: str) -> int:
    """With the embedding service unreachable, a hybrid request must still answer lexically and say so."""
    run = secrets.token_hex(4)
    api = Api(base, f"user_proof_down_{run}")
    results: list[dict[str, object]] = []
    with (FIXTURES / "guide.md").open("rb") as handle:
        created = api.call("POST", "/documents", data={"kind": "upload"}, files={"file": ("guide.md", handle)})
    source = str(created.json()["id"]) if created.status_code == 202 else ""
    parsed = wait_parsed(api, source) if source else {"status": f"http {created.status_code}"}
    check(results, "upload parses while embeddings are down", parsed["status"] == "parsed", parsed["status"])
    def fallback(owner: Api, source_id: str, name: str) -> None:
        response = search(owner, "validate tokens before opening a session", [source_id], "hybrid")
        body = response.json() if response.status_code == 200 else {}
        warned = [w for w in body.get("warnings", []) if "lexical search used" in w.lower()]
        check(results, name,
              response.status_code == 200 and body.get("retrieval") == "lexical" and bool(warned)
              and OCR_PHRASE in texts(response),
              {"http": response.status_code, "retrieval": body.get("retrieval"), "warnings": warned})

    fallback(api, source, "new source (never embedded): hybrid request answers lexically with a warning")
    earlier = Path(".local/proofs/backend.json")
    if earlier.exists():
        # Owner A of the full proof run has embedded sources; now the query embedding itself cannot be made.
        previous = json.loads(earlier.read_text())
        owner = Api(base, f"user_proof_a_{previous['run']}")
        guide = str(previous["uploads"]["guide.md"]["id"])
        fallback(owner, guide, "embedded source: failed query embedding falls back to lexical with a warning")
    output = Path(".local/proofs")
    output.mkdir(parents=True, exist_ok=True)
    (output / "embeddings-down.json").write_text(json.dumps({"run": run, "results": results}, indent=2))
    failed = [r["check"] for r in results if not r["passed"]]
    print(f"{len(results) - len(failed)}/{len(results)} passed; saved .local/proofs/embeddings-down.json")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", default="http://127.0.0.1:8000")
    parser.add_argument("--embeddings-down", action="store_true", help="prove the lexical fallback")
    args = parser.parse_args()
    if args.embeddings_down:
        return embeddings_down(args.backend)
    run = secrets.token_hex(4)
    a, b = Api(args.backend, f"user_proof_a_{run}"), Api(args.backend, f"user_proof_b_{run}")
    results: list[dict[str, object]] = []

    uploads: dict[str, dict[str, object]] = {}
    for path in sorted(FIXTURES.iterdir()):
        with path.open("rb") as handle:
            response = a.call("POST", "/documents", data={"kind": "upload"}, files={"file": (path.name, handle)})
        if response.status_code != 202:
            uploads[path.name] = {"status": f"http {response.status_code}", "error": response.text[:200]}
            continue
        uploads[path.name] = {"id": response.json()["id"]}
    for item in uploads.values():
        if "id" in item:
            body = wait_parsed(a, str(item["id"]))
            item.update(status=body["status"], error=body["error_message"], chunks=body["chunk_count"])
    unexpected = {
        name: (item.get("status"), item.get("error"))
        for name, item in uploads.items()
        if (item.get("status") == "failed") != (name in HELD_FOR_REVIEW)
        or (name in HELD_FOR_REVIEW and "needs review" not in str(item.get("error")))
    }
    check(results, f"fixture corpus: {len(uploads) - len(HELD_FOR_REVIEW)} parsed, uncertain layouts held for review",
          not unexpected, unexpected or None)

    for name in ("scanned.pdf", "scan.png"):
        hit = search(a, "validate tokens before opening a session", [str(uploads[name]["id"])])
        check(results, f"OCR text of {name} is indexed automatically and retrievable", OCR_PHRASE in texts(hit),
              hit.status_code)

    scanned = str(uploads["scanned.pdf"]["id"])
    deadline = time.monotonic() + 300
    while (state := a.call("GET", f"/evidence/sources/{scanned}/embedding-status").json())["status"] not in {
        "complete", "failed", "not_configured"
    } and time.monotonic() < deadline:
        time.sleep(3)
    hybrid = search(a, "check the credential before a session starts", [scanned], "hybrid")
    body = hybrid.json() if hybrid.status_code == 200 else {}
    check(results, "hybrid search embeds the query locally and retrieves the OCR passage",
          state["status"] == "complete" and body.get("retrieval") == "hybrid" and OCR_PHRASE in texts(hybrid),
          {"embedding": state["status"], "retrieval": body.get("retrieval"), "calls": body.get("embedding_calls")})

    a_ids = {str(i["id"]) for i in uploads.values() if "id" in i}
    listed = {item["id"] for item in b.call("GET", "/sources").json()}
    check(results, "owner B lists none of owner A's sources", not (listed & a_ids), len(listed & a_ids))
    statuses = {
        "GET source": b.call("GET", f"/sources/{scanned}").status_code,
        "GET status": b.call("GET", f"/sources/{scanned}/status").status_code,
        "POST availability": b.call("POST", f"/sources/{scanned}/availability", json={"active": False}).status_code,
        "POST index": b.call("POST", f"/evidence/sources/{scanned}/index", json={"project": PROJECT}).status_code,
        "POST remove-index": b.call("POST", f"/evidence/sources/{scanned}/remove-index").status_code,
        "POST embed": b.call("POST", f"/evidence/sources/{scanned}/embed").status_code,
        "GET embedding-status": b.call("GET", f"/evidence/sources/{scanned}/embedding-status").status_code,
    }
    check(results, "owner B gets 404 on every route for owner A's source", set(statuses.values()) == {404}, statuses)
    leaked = OCR_PHRASE in texts(search(b, "validate tokens before opening a session", [scanned]))
    leaked |= OCR_PHRASE in texts(search(b, "validate tokens before opening a session", []))
    check(results, "owner B's searches never return owner A's evidence", not leaked)
    readiness = b.call("GET", "/readiness").json()
    check(results, "owner B readiness counts none of owner A's sources", readiness.get("sources") == 0,
          readiness.get("sources"))
    check(results, "owner A's source is still active after owner B's attempts",
          a.call("GET", f"/sources/{scanned}").json()["is_active"] is True)

    off = a.call("POST", f"/sources/{scanned}/availability", json={"active": False})
    hidden = OCR_PHRASE not in texts(search(a, "validate tokens before opening a session", [scanned]))
    on = a.call("POST", f"/sources/{scanned}/availability", json={"active": True})
    back = OCR_PHRASE in texts(search(a, "validate tokens before opening a session", [scanned]))
    check(results, "deactivated source is excluded from search and returns when reactivated",
          off.status_code == 200 and hidden and on.status_code == 200 and back)

    removed = a.call("POST", f"/evidence/sources/{scanned}/remove-index")
    gone = OCR_PHRASE not in texts(search(a, "validate tokens before opening a session", [scanned]))
    check(results, "removing the index removes the source's passages from search", removed.status_code == 200 and gone,
          removed.json() if removed.status_code == 200 else removed.status_code)

    output = Path(".local/proofs")
    output.mkdir(parents=True, exist_ok=True)
    (output / "backend.json").write_text(json.dumps({"run": run, "uploads": uploads, "results": results}, indent=2))
    failed = [r["check"] for r in results if not r["passed"]]
    print(f"{len(results) - len(failed)}/{len(results)} passed; saved .local/proofs/backend.json")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
