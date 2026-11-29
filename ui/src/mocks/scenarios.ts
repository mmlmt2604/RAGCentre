// Named starting states for the mock API (IMPLEMENTATION_PLAN.md §21.3).
import { completeRuns, createPipeline, fail, refreshProviderUsage } from "./engine";
import { SEEDED_RUN_ID, seedFinishedRun, importDataset } from "./eval";
import { allProviders, builtinText, corpus, documents, goldenJsonl, hybrid, provider, providerTypes } from "./fixtures";
import { uuidFrom } from "./hash";
import { ago, emptyState, MOCK_TEAM_ID, type MockState, type UserRec } from "./store";
import type { TeamRole } from "../api/types";

export const SCENARIOS = ["empty", "no-shim", "building", "degraded", "ready", "auth", "teams"] as const;
export type ScenarioName = (typeof SCENARIOS)[number];

export const SCENARIO_LABELS: Record<ScenarioName, string> = {
  empty: "Empty — first run",
  "no-shim": "Empty, no OCR shim running",
  building: "Building — ingestion in progress",
  degraded: "Degraded — failed and blocked runs",
  ready: "Ready — everything built",
  auth: "Auth — account required",
  teams: "Teams — two teams, every role",
};

export const DEV_ACCOUNT = { username: "alice", display_name: "Alice", password: "correct-horse-battery-staple" };

export const TEAM_B_ID = "00000000-0000-4000-8000-00000000b001";

export function addUser(state: MockState, username: string, opts: { admin?: boolean; display_name?: string; teams?: [teamId: string, role: TeamRole][] } = {}): UserRec {
  const user: UserRec = {
    id: uuidFrom(`user:${username}`),
    username,
    display_name: opts.display_name ?? username,
    password: DEV_ACCOUNT.password,
    is_platform_admin: Boolean(opts.admin),
    status: "active",
  };
  state.users.push(user);
  for (const [team_id, role] of opts.teams ?? []) state.memberships.push({ team_id, user_id: user.id, role });
  return user;
}

export function signInAs(state: MockState, username: string): UserRec {
  const user = state.users.find((u) => u.username === username)!;
  state.sessionUserId = user.id;
  state.sessionProblem = null;
  return user;
}

/** A server nobody has set up yet: no accounts, no teams, no session. */
export function clearAccounts(state: MockState): void {
  state.users = [];
  state.teams = [];
  state.memberships = [];
  state.sessionUserId = null;
  state.sessionProblem = null;
}

export function buildScenario(name: ScenarioName): MockState {
  const state = emptyState();
  state.providerTypes = providerTypes;
  state.teams.push({ id: MOCK_TEAM_ID, name: "Support", slug: "support", status: "active", created_at: ago(60 * 24 * 40) });

  if (name === "empty" || name === "no-shim") {
    // A fresh install: no RAGCENTRE_SECRET_KEY yet, so only environment-variable secrets work.
    state.providers = [builtinText()];
    state.secretStorage = false;
    if (name === "empty") state.runningShims = ["http://docling:8701"];
    return state;
  }

  if (name === "teams") return teamsScenario(state);

  state.providers = allProviders();
  const support = corpus("support-docs", undefined, 34);
  const contracts = corpus("contracts-2025", { fields: { party: { type: "str", default: "" }, year: { type: "int", default: 2025 } } }, 9);
  const wiki = corpus("eng-wiki", { fields: {} }, 2);
  state.corpora.push(support, contracts, wiki);
  state.documents.push(...documents(support, 640, 7), ...documents(contracts, 212, 11), ...documents(wiki, 38, 13));

  // support-docs
  const baseline = createPipeline(state, support.id, hybrid("baseline-hybrid"), 60 * 24 * 12);
  support.active_pipeline_id = baseline.id;
  completeRuns(state, baseline.nodes.map((n) => n.node_fp), undefined, 60 * 24 * 11);
  const rerank = createPipeline(state, support.id, hybrid("rerank-jina", { rerank: true }), 60 * 24 * 5);
  completeRuns(state, rerank.nodes.map((n) => n.node_fp));
  // The same indexes as the baseline plus a query transform, so it needs no indexing of its own.
  const multi = createPipeline(state, support.id, hybrid("multi-query", { transform: { mode: "multi_query", provider: "local-chat", n: 3 } }), 60 * 24 * 2);
  completeRuns(state, multi.nodes.map((n) => n.node_fp));

  const structure = createPipeline(state, support.id, hybrid("structure-1200", { chunk: "structure", maxChars: 1200 }), name === "ready" ? 60 * 26 : 180);
  const supportDocs = state.documents.filter((d) => d.corpus_id === support.id);
  const newFps = structure.nodes.filter((n) => n.type !== "parse").map((n) => n.node_fp);
  if (name === "ready") completeRuns(state, newFps, undefined, 60 * 25);
  else completeRuns(state, newFps, new Set(supportDocs.slice(0, Math.round(supportDocs.length * 0.31)).map((d) => d.id)), 5);

  if (name !== "building") {
    const swap = createPipeline(state, support.id, hybrid("bge-m3-swap", { embedder: "bge-m3" }), 60 * 30);
    const swapFps = swap.nodes.map((n) => n.node_fp);
    completeRuns(state, swapFps, undefined, 60 * 29);
    if (name === "degraded") {
      const embedFp = swap.nodes.find((n) => n.type === "embed")!.node_fp;
      const failing = state.runs.filter((r) => r.node_fp === embedFp).slice(40, 54);
      const failingDocs = new Set(failing.map((r) => r.document_id));
      for (const run of state.runs) {
        if (!failingDocs.has(run.document_id)) continue;
        if (run.node_fp === embedFp) fail(run, "provider_error", "bge-m3 at http://gpu-02:8080/v1 returned 503 Service Unavailable after 5 attempts.", 40);
        else if (run.node_type === "index_vector" && swapFps.includes(run.node_fp)) {
          run.status = "pending";
          run.stats = null;
          run.started_at = null;
          run.finished_at = null;
        }
      }
    }
  }

  // contracts-2025: one ready pipeline on Qdrant
  const contractsCfg = hybrid("contracts-qdrant", { chunk: "structure", maxChars: 1600 });
  contractsCfg.nodes = contractsCfg.nodes.map((n) => (n.type === "index_vector" ? { ...n, provider: "qdrant-main" } : n));
  const cp = createPipeline(state, contracts.id, contractsCfg, 60 * 24 * 8);
  contracts.active_pipeline_id = cp.id;
  completeRuns(state, cp.nodes.map((n) => n.node_fp), undefined, 60 * 24 * 7);

  // An evaluation dataset for support-docs; in "ready", a finished run comparing two chunkers.
  const golden = importDataset(state, support.id, "support-golden", goldenJsonl(supportDocs), new Date(Date.now() - 60 * 24 * 3 * 60_000).toISOString());
  if (name === "ready") {
    const finished = seedFinishedRun(state, { dataset_id: golden.id, pipeline_ids: [baseline.id, structure.id] }, 60 * 20);
    finished.id = SEEDED_RUN_ID;
  }

  if (name === "degraded") {
    state.serviceFaults["bge-m3"] = { down: "POST http://gpu-02:8080/v1/embeddings returned 503 Service Unavailable" };
    state.serviceFaults["docling"] = { version: "2.15.1" };
  }

  refreshProviderUsage(state);
  if (name === "auth") addUser(state, DEV_ACCOUNT.username, { admin: true, display_name: DEV_ACCOUNT.display_name });
  return state;
}

/**
 * Two teams. A (support) owns the providers and a ready pipeline; B (legal) has its own corpus and provider.
 * alice administers; `dual` is a viewer in A and an editor in B; every password is the dev password.
 */
function teamsScenario(state: MockState): MockState {
  state.teams = [
    { id: MOCK_TEAM_ID, name: "Support", slug: "support", status: "active", created_at: ago(60 * 24 * 40) },
    { id: TEAM_B_ID, name: "Legal", slug: "legal", status: "active", created_at: ago(60 * 24 * 30) },
  ];
  addUser(state, DEV_ACCOUNT.username, { admin: true, display_name: DEV_ACCOUNT.display_name });
  addUser(state, "support-owner", { display_name: "Sam Owner", teams: [[MOCK_TEAM_ID, "owner"]] });
  addUser(state, "support-editor", { display_name: "Erin Editor", teams: [[MOCK_TEAM_ID, "editor"]] });
  addUser(state, "support-viewer", { display_name: "Vic Viewer", teams: [[MOCK_TEAM_ID, "viewer"]] });
  addUser(state, "legal-editor", { display_name: "Lee Legal", teams: [[TEAM_B_ID, "editor"]] });
  addUser(state, "dual", { display_name: "Dana Dual", teams: [[MOCK_TEAM_ID, "viewer"], [TEAM_B_ID, "editor"]] });
  addUser(state, "newcomer", { display_name: "Nia Newcomer" });

  state.providers = allProviders();
  state.providers.push({ ...provider("legal-hash", "embedder", "builtin_hash", { dimensions: 256, impl_version: 1 }), team_id: TEAM_B_ID });
  const handbook = corpus("support-handbook", undefined, 20);
  const contracts = corpus("legal-contracts", { fields: {} }, 12, TEAM_B_ID);
  state.corpora.push(handbook, contracts);
  state.documents.push(...documents(handbook, 14, 5), ...documents(contracts, 9, 17));
  const baseline = createPipeline(state, handbook.id, hybrid("handbook-hybrid"), 60 * 24 * 10);
  handbook.active_pipeline_id = baseline.id;
  completeRuns(state, baseline.nodes.map((n) => n.node_fp), undefined, 60 * 24 * 9);
  refreshProviderUsage(state);
  return state;
}
