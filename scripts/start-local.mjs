/** Start the configured native stack. The only download is a one-time pull of the local embedding model. */
import { spawn, execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { createWriteStream } from "node:fs";
import { access, mkdir, readFile } from "node:fs/promises";
import { get as httpsGet } from "node:https";
import { homedir } from "node:os";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import nextEnvironment from "@next/env";

const root = fileURLToPath(new URL("..", import.meta.url));
const nativeEnvironment = { ...process.env };
const python = resolve(root, "myenev/bin/python");
const output = resolve(root, ".local/runtime");
const development = process.argv.includes("--dev");
const children = [];
let stopping = false;

function backendCommand(code) {
  try {
    return execFileSync(python, ["-c", code], {
      cwd: root, env: nativeEnvironment, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], timeout: 15000,
    });
  } catch {
    throw new Error("Backend prerequisites failed. Check myenev, backend/.env and the database privately.");
  }
}

function loopbackOrigin(value, label, allowHttps = false) {
  let url;
  try { url = new URL(value); } catch { throw new Error(`${label} requires a configured loopback origin.`); }
  if (!(url.protocol === "http:" || (allowHttps && url.protocol === "https:")) || !["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)
      || url.username || url.password || url.pathname !== "/" || url.search || url.hash) {
    throw new Error(`${label} requires an ${allowHttps ? "HTTP(S)" : "HTTP"} loopback origin without credentials or a path.`);
  }
  return url;
}

async function frontendReady(origin) {
  try {
    const url = `${origin}/sign-up`;
    if (!origin.startsWith("https://")) {
      return (await fetch(url, { signal: AbortSignal.timeout(2000), redirect: "manual" })).status === 200;
    }
    const ca = await readFile(resolve(root, ".local/https/localhost.pem"));
    return await new Promise((done) => {
      const request = httpsGet(url, { ca }, (response) => {
        response.resume();
        done(response.statusCode === 200);
      });
      request.setTimeout(2000, () => request.destroy());
      request.on("error", () => done(false));
    });
  } catch { return false; }
}

// Optional services (local embeddings) never stop the stack: search falls back to lexical without them.
function start(name, executable, args, environment = nativeEnvironment, { optional = false } = {}) {
  const log = createWriteStream(resolve(output, `${name}.log`), { flags: "a", mode: 0o600 });
  const child = spawn(executable, args, { cwd: root, env: environment, detached: true, stdio: ["ignore", "pipe", "pipe"] });
  children.push(child);
  child.stdout.pipe(log, { end: false });
  child.stderr.pipe(log, { end: false });
  child.on("close", () => log.end());
  child.on("error", () => {
    if (optional) {
      console.warn(`Could not start optional ${name} (${executable}); lexical search continues without it.`);
      return;
    }
    console.error(`Could not start ${name}. Check .local/runtime/${name}.log.`);
    void stop(1);
  });
  child.on("exit", (code) => {
    if (stopping) return;
    if (optional) {
      console.warn(`Optional ${name} stopped (${code ?? "signal"}); lexical search continues. Check .local/runtime/${name}.log.`);
      return;
    }
    console.error(`${name} stopped (${code ?? "signal"}). Check .local/runtime/${name}.log.`);
    void stop(1);
  });
  console.log(`Starting ${name}; log: .local/runtime/${name}.log`);
  return child;
}

async function ensureEmbeddings(url, revision) {
  const embeddings = new URL(url);
  if (!(await getJson(`${embeddings.origin}/api/version`))) {
    if (!["127.0.0.1", "localhost", "[::1]"].includes(embeddings.hostname)) {
      console.warn("EMBEDDINGS__URL is not reachable; lexical search is used until that Ollama service is available.");
      return;
    }
    const child = start("embeddings", "ollama", ["serve"], {
      ...nativeEnvironment,
      OLLAMA_HOST: `${embeddings.hostname}:${embeddings.port || "11434"}`,
      OLLAMA_MODELS: process.env.OLLAMA_MODELS || resolve(homedir(), ".ollama/models"),
      OLLAMA_NO_CLOUD: "1",
    }, { optional: true });
    try {
      await waitFor(async () => child.pid !== undefined && child.exitCode === null && Boolean(await getJson(`${embeddings.origin}/api/version`)), "Local embeddings");
    } catch {
      console.warn("Local embeddings (Ollama) did not start; install it from https://ollama.com/download. Lexical search works meanwhile.");
      return;
    }
  }
  const installed = (await getJson(`${embeddings.origin}/api/tags`))?.models ?? [];
  let model = installed.find((item) => String(item.name).split(":")[0] === "nomic-embed-text");
  if (!model) {
    console.log("Pulling nomic-embed-text (about 270 MB, one time) into the project Ollama...");
    try {
      const pulled = await fetch(`${embeddings.origin}/api/pull`, {
        method: "POST", body: JSON.stringify({ model: "nomic-embed-text", stream: false }),
        signal: AbortSignal.timeout(15 * 60 * 1000), redirect: "error",
      });
      if (!pulled.ok) throw new Error(String(pulled.status));
    } catch {
      console.warn(`Could not pull nomic-embed-text; run OLLAMA_HOST=${embeddings.host} ollama pull nomic-embed-text. Lexical search works meanwhile.`);
      return;
    }
    model = ((await getJson(`${embeddings.origin}/api/tags`))?.models ?? []).find((item) => String(item.name).split(":")[0] === "nomic-embed-text");
  }
  if (model && !String(model.digest).startsWith(revision)) {
    console.warn("Installed nomic-embed-text weights differ from EMBEDDINGS__REVISION; hybrid search stays off until they match.");
  }
}

async function getJson(url) {
  try {
    const response = await fetch(url, { signal: AbortSignal.timeout(2000), redirect: "error" });
    return response.ok ? await response.json() : null;
  } catch { return null; }
}

async function waitFor(check, label, seconds = 30) {
  const deadline = Date.now() + seconds * 1000;
  while (Date.now() < deadline && !stopping) {
    if (await check()) return;
    await new Promise((done) => setTimeout(done, 500));
  }
  throw new Error(`${label} did not become ready. Check .local/runtime/ logs and configuration.`);
}

async function stop(code) {
  if (stopping) return;
  stopping = true;
  const running = children.filter((child) => child.pid && child.exitCode === null && child.signalCode === null);
  for (const child of running) {
    try { process.kill(-child.pid, "SIGTERM"); } catch { /* Already exited. */ }
  }
  await Promise.race([
    Promise.all(running.map((child) => new Promise((done) => child.once("exit", done)))),
    new Promise((done) => setTimeout(done, 5000)),
  ]);
  for (const child of running) {
    if (child.exitCode === null && child.signalCode === null) {
      try { process.kill(-child.pid, "SIGKILL"); } catch { /* Already exited. */ }
    }
  }
  process.exit(code);
}
process.on("SIGINT", () => { void stop(0); });
process.on("SIGTERM", () => { void stop(0); });

try {
  await access(python);
  await mkdir(output, { recursive: true, mode: 0o700 });
  const configuration = JSON.parse(backendCommand(`
import hashlib, json
from pathlib import Path
from backend.config import get_settings
s = get_settings()
u = s.sqlalchemy_url()
print(json.dumps({
    "gateway_hash": hashlib.sha256(s.fixflow_api_token.get_secret_value().encode()).hexdigest() if s.fixflow_api_token else None,
    "public_origin": s.connectors.public_url,
    "local_database": u.query.get("host") == str(Path(".local/postgres").resolve()),
    "embeddings_url": s.embeddings.url if s.embeddings.configured else None,
    "embeddings_revision": s.embeddings.revision,
}))
`));
  process.env.NODE_ENV = development ? "development" : "production";
  nextEnvironment.loadEnvConfig(root, development);
  const token = process.env.FIXFLOW_API_TOKEN;
  if (!token || createHash("sha256").update(token).digest("hex") !== configuration.gateway_hash) {
    throw new Error("Frontend and backend FIXFLOW_API_TOKEN must match. Review environment files privately.");
  }
  if (!process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY || !process.env.CLERK_SECRET_KEY) {
    throw new Error("Configure both Clerk keys in the native frontend environment.");
  }
  const frontend = loopbackOrigin(configuration.public_origin, "CONNECTORS__PUBLIC_URL", development);
  const backend = loopbackOrigin(process.env.INTERNAL_API_URL || process.env.NEXT_PUBLIC_API_URL, "INTERNAL_API_URL");
  if (process.env.CONNECTORS__PUBLIC_URL && new URL(process.env.CONNECTORS__PUBLIC_URL).origin !== frontend.origin) {
    throw new Error("Frontend and backend CONNECTORS__PUBLIC_URL must match.");
  }
  process.env.CONNECTORS__PUBLIC_URL = frontend.origin;
  if (!development) {
    try { await access(resolve(root, ".next/standalone/server.js")); }
    catch { throw new Error("Production build is missing. Run npm run build, or use npm run dev:local."); }
  }
  if (configuration.local_database) {
    execFileSync("/bin/bash", ["scripts/local_postgres.sh", "start"], { cwd: root, stdio: "pipe", timeout: 15000 });
  }
  const database = JSON.parse(backendCommand(`
import asyncio, json
from backend.services.readiness import database_readiness
from backend.db.session import close_database
async def check():
    try:
        print(json.dumps(await database_readiness()))
    finally:
        await close_database()
asyncio.run(check())
`));
  if (database.status !== "ok") throw new Error("Database/schema is unavailable. Review configuration and required migrations.");
  if (configuration.embeddings_url) await ensureEmbeddings(configuration.embeddings_url, configuration.embeddings_revision);
  const existingBackend = await getJson(`${backend.origin}/health`);
  if (existingBackend?.service !== "fixflow-api" || existingBackend.status !== "ok") {
    start("backend", python, ["-m", "uvicorn", "backend.main:app", "--host", backend.hostname.replace(/^\[|\]$/g, ""),
      "--port", backend.port || "80"]);
    await waitFor(async () => (await getJson(`${backend.origin}/health`))?.status === "ok", "Backend");
  }
  const authenticated = await fetch(`${backend.origin}/api/readiness`, {
    headers: { Authorization: `Bearer ${token}`, "X-FixFlow-User-Id": "user_launch_probe" },
    signal: AbortSignal.timeout(10000), redirect: "error",
  });
  if (!authenticated.ok) throw new Error("The running backend rejected the configured gateway. Restart it with the current native environment.");
  start("frontend", process.execPath, development
    ? [resolve(root, "scripts/start-development.mjs"), "--hostname", frontend.hostname, "--port", frontend.port || (frontend.protocol === "https:" ? "443" : "80")]
    : [resolve(root, "scripts/start-production.mjs"), "--hostname", frontend.hostname, "--port", frontend.port || "80"],
  { ...process.env });
  await waitFor(() => frontendReady(frontend.origin), "Frontend", 60);
  console.log(`FixFlow is ready at ${frontend.origin}. Ctrl+C stops processes started by this command; PostgreSQL stays running.`);
} catch (error) {
  console.error(error instanceof Error ? error.message : "Local startup failed.");
  await stop(1);
}
