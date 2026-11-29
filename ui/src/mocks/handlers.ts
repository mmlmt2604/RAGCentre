// MSW request handlers implementing the API contract (§16, §22) over the in-memory store.
import { delay, http, HttpResponse, type HttpResponseResolver } from "msw";
import type { Page } from "../api/types";
import * as auth from "./auth";
import { db } from "./db";
import { refreshProviderUsage, retryRuns } from "./engine";
import * as out from "./serialize";
import * as admin from "./admin";
import * as docs from "./documents";
import * as ev from "./eval";
import { readForm } from "./multipart";
import * as pls from "./pipelines";
import * as ocr from "./ocr";
import * as ops from "./providers";
import { query } from "./query";
import { pipelineHealth, type MockState, type TeamRec, type UserRec } from "./store";
import { classify } from "./policy";

let latency: [number, number] = [150, 400];

/** Tests set this to [0, 0]. */
export function setLatency(min: number, max: number): void {
  latency = [min, max];
}

function err(status: number, code: string, message: string, details?: Record<string, unknown>) {
  return HttpResponse.json({ error: { code, message, ...(details ? { details } : {}) } }, { status });
}

const notFound = (what: string) => err(404, "not_found", `${what} was not found.`);

function page<T>(items: T[], request: Request): Page<T> {
  const url = new URL(request.url);
  const limit = Math.min(500, Math.max(1, Number(url.searchParams.get("limit") ?? 50)));
  const start = Number(url.searchParams.get("cursor") ?? 0) || 0;
  const slice = items.slice(start, start + limit);
  return { items: slice, next_cursor: start + limit < items.length ? String(start + limit) : null };
}

type Ctx = {
  state: MockState;
  request: Request;
  params: Record<string, string | readonly string[] | undefined>;
  /** The signed-in user; null before the first account exists. */
  user: UserRec | null;
  /** The team a collection route acts for. */
  team: TeamRec | null;
};
type Handler = (ctx: Ctx) => Response | Promise<Response>;

/** Turn a thrown MockError into the API's error response. */
function guarded(handler: Handler): Handler {
  return async (ctx) => {
    try {
      return await handler(ctx);
    } catch (e) {
      if (e instanceof ops.MockError) return err(e.status, e.code, e.message, e.details);
      throw e;
    }
  };
}

async function body<T>(ctx: Ctx): Promise<T> {
  try {
    return (await ctx.request.json()) as T;
  } catch {
    throw new ops.MockError(422, "validation_error", "The request body must be JSON.");
  }
}

/**
 * Wrap a handler with latency, the simulated network failure, authentication and the team policy:
 * who the caller is, which team a collection route acts for, and what their role there allows.
 */
function route(handler: Handler, opts: { public?: boolean } = {}): HttpResponseResolver {
  return async ({ request, params }) => {
    const [min, max] = latency;
    if (max > 0) await delay(min + Math.random() * (max - min));
    const state = db();
    if (state.failNetwork) return HttpResponse.error();
    let user: UserRec | null = null;
    let team: TeamRec | null = null;
    if (!opts.public && auth.authRequired(state)) {
      const signedIn = auth.sessionUser(state);
      if (signedIn instanceof ops.MockError) return err(signedIn.status, signedIn.code, signedIn.message);
      user = signedIn;
      try {
        const policy = await classify(state, request);
        if (policy.kind === "collection") {
          team = auth.resolveTeam(state, user, request.headers.get("X-RAGCentre-Team-ID"));
          auth.authorize(state, user, team.id, policy.cap, policy.action);
        } else if (policy.kind === "resource") auth.authorize(state, user, policy.teamId, policy.cap, policy.action);
        else if (policy.kind === "system" && !user.is_platform_admin) throw new ops.MockError(403, "forbidden", `Only platform administrators can ${policy.action}.`);
      } catch (e) {
        if (e instanceof ops.MockError) return err(e.status, e.code, e.message, e.details);
        throw e;
      }
    } else if (!opts.public) team = state.teams[0] ?? null;
    return guarded(handler)({ state, request, params: params as Ctx["params"], user, team });
  };
}

const p = (ctx: Ctx, name: string) => String(ctx.params[name] ?? "");

export const handlers = [
  http.get("/v1/health", route(({ state }) => HttpResponse.json(out.health(state)), { public: true })),

  // Accounts, sessions, teams and members
  http.get("/v1/auth/config", route(({ state }) => HttpResponse.json(auth.authConfig(state)), { public: true })),
  http.get("/v1/auth/whoami", route(({ state }) => HttpResponse.json(auth.whoami(state)), { public: true })),
  http.post("/v1/auth/setup", route(async (ctx) => {
    const b = await body<{ username: string; display_name?: string; password: string; team_name?: string }>(ctx);
    if (auth.authRequired(ctx.state)) return err(403, "setup_unavailable", "An account already exists; sign in instead.");
    if ((b.password ?? "").length < auth.MIN_PASSWORD_LENGTH)
      return err(422, "validation_error", "Invalid request: password: must be at least 15 characters.");
    if (!(b.team_name ?? "").trim()) return err(422, "validation_error", "Give the team a name.");
    const user = auth.createAccount(ctx.state, b.username, b.display_name ?? "", b.password, b.team_name!.trim());
    return HttpResponse.json({ csrf: auth.MOCK_CSRF, user: auth.meOf(ctx.state, user) }, { status: 201 });
  }, { public: true })),
  http.post("/v1/auth/login", route(async (ctx) => {
    const b = await body<{ username: string; password: string }>(ctx);
    const user = auth.verifyLogin(ctx.state, b.username, b.password);
    if (!user) return err(401, "invalid_credentials", "Wrong username or password.");
    return HttpResponse.json({ csrf: auth.MOCK_CSRF, user: auth.meOf(ctx.state, user) });
  }, { public: true })),
  http.get("/v1/auth/setup-link/:token", route((ctx) => HttpResponse.json(auth.setupLinkInfo(ctx.state, p(ctx, "token"))), { public: true })),
  http.post("/v1/auth/setup-link/:token", route(async (ctx) => {
    const user = auth.redeemSetupLink(ctx.state, p(ctx, "token"), (await body<{ password: string }>(ctx)).password ?? "");
    return HttpResponse.json({ csrf: auth.MOCK_CSRF, user: auth.meOf(ctx.state, user) });
  }, { public: true })),
  http.post("/v1/auth/logout", route(({ state }) => {
    auth.requireSession(state);
    state.sessionUserId = null;
    return new HttpResponse(null, { status: 204 });
  })),
  http.post("/v1/auth/password", route(async (ctx) => {
    const user = auth.requireSession(ctx.state);
    const b = await body<{ current_password: string; new_password: string }>(ctx);
    if (user.password !== b.current_password) return err(401, "invalid_credentials", "Current password is wrong.");
    if ((b.new_password ?? "").length < auth.MIN_PASSWORD_LENGTH)
      return err(422, "validation_error", "Invalid request: new_password: must be at least 15 characters.");
    user.password = b.new_password;
    ctx.state.sessionUserId = null; // password change revokes every session
    return new HttpResponse(null, { status: 204 });
  })),
  http.get("/v1/auth/me", route(({ state }) => HttpResponse.json(auth.meOf(state, auth.requireSession(state))))),
  http.get("/v1/auth/csrf", route(({ state }) => {
    auth.requireSession(state);
    return HttpResponse.json({ token: auth.MOCK_CSRF });
  })),
  http.get("/v1/teams", route(({ state, user, request }) => {
    const mine = user?.is_platform_admin || !user ? state.teams : state.teams.filter((t) => t.status === "active" && auth.roleIn(state, user, t.id));
    return HttpResponse.json(page(mine.map(auth.teamOut), request));
  })),
  http.get("/v1/teams/:id/members", route((ctx) => {
    auth.authorize(ctx.state, ctx.user!, p(ctx, "id"), "members", "see the team's members");
    return HttpResponse.json(page(auth.membersOf(ctx.state, p(ctx, "id")), ctx.request));
  })),
  http.get("/v1/teams/:id/member-candidates", route((ctx) => {
    auth.authorize(ctx.state, ctx.user!, p(ctx, "id"), "members", "add members");
    return HttpResponse.json(auth.candidates(ctx.state, p(ctx, "id"), new URL(ctx.request.url).searchParams.get("q") ?? ""));
  })),
  http.put("/v1/teams/:id/members/:username", route(async (ctx) => {
    auth.authorize(ctx.state, ctx.user!, p(ctx, "id"), "members", "change members");
    return HttpResponse.json(auth.setMember(ctx.state, p(ctx, "id"), p(ctx, "username"), (await body<{ role: "viewer" | "editor" | "owner" }>(ctx)).role));
  })),
  http.delete("/v1/teams/:id/members/:username", route((ctx) => {
    auth.authorize(ctx.state, ctx.user!, p(ctx, "id"), "members", "remove members");
    auth.removeMember(ctx.state, p(ctx, "id"), p(ctx, "username"));
    return new HttpResponse(null, { status: 204 });
  })),

  // Providers
  http.get("/v1/provider-types", route(({ state }) => HttpResponse.json({ items: state.providerTypes, next_cursor: null }))),
  http.get("/v1/ocr-services", route(({ state }) => HttpResponse.json(ocr.ocrStatus(state)))),
  http.post("/v1/ocr-services/scan", route(({ state }) => HttpResponse.json(ocr.ocrStatus(state)))),
  http.post("/v1/providers/:id/ocr-check", route((ctx) => {
    const provider = ops.findProvider(ctx.state, p(ctx, "id"));
    if (provider.kind !== "parser" || provider.type !== "http") return err(409, "conflict", `${provider.name} is not an HTTP parser.`);
    return HttpResponse.json(ocr.ocrStatus(ctx.state), { status: 202 });
  })),
  http.get("/v1/providers", route(({ state, request, team }) => {
    refreshProviderUsage(state);
    return HttpResponse.json(page(state.providers.filter((x) => x.team_id === null || x.team_id === team?.id), request));
  })),
  http.get("/v1/providers/:id", route((ctx) => {
    refreshProviderUsage(ctx.state);
    return HttpResponse.json(ops.findProvider(ctx.state, p(ctx, "id")));
  })),
  http.post("/v1/providers", route(async (ctx) => HttpResponse.json(ops.createProvider(ctx.state, await body(ctx), ctx.team?.id ?? null), { status: 201 }))),
  http.patch("/v1/providers/:id", route(async (ctx) => {
    const b = await body<{ config?: Record<string, unknown> }>(ctx);
    return HttpResponse.json(ops.patchProvider(ctx.state, p(ctx, "id"), b.config ?? {}));
  })),
  http.delete("/v1/providers/:id", route((ctx) => {
    ops.deleteProvider(ctx.state, p(ctx, "id"));
    return new HttpResponse(null, { status: 204 });
  })),
  http.post("/v1/providers/:id/test", route((ctx) => {
    const deep = new URL(ctx.request.url).searchParams.get("deep") === "true";
    return HttpResponse.json(ops.testProvider(ctx.state, p(ctx, "id"), deep));
  })),
  http.put("/v1/providers/:id/secrets/:key", route(async (ctx) =>
    HttpResponse.json(ops.setSecret(ctx.state, p(ctx, "id"), p(ctx, "key"), await body(ctx))),
  )),
  http.delete("/v1/providers/:id/secrets/:key", route((ctx) => HttpResponse.json(ops.deleteSecret(ctx.state, p(ctx, "id"), p(ctx, "key"))))),

  // Corpora
  http.get("/v1/corpora", route(({ state, request, team }) => {
    const index = out.indexRuns(state);
    return HttpResponse.json(page(state.corpora.filter((c) => c.team_id === team?.id).map((c) => out.corpus(state, c, index)), request));
  })),
  http.post("/v1/corpora", route(async (ctx) => {
    const c = ops.createCorpus(ctx.state, await body(ctx), ctx.team!.id);
    return HttpResponse.json(out.corpus(ctx.state, c, out.indexRuns(ctx.state)), { status: 201 });
  })),
  http.patch("/v1/corpora/:id", route(async (ctx) => {
    const c = ops.renameCorpus(ctx.state, p(ctx, "id"), String((await body<{ name?: string }>(ctx)).name ?? ""));
    return HttpResponse.json(out.corpus(ctx.state, c, out.indexRuns(ctx.state)));
  })),
  http.patch("/v1/corpora/:id/metadata-schema", route(async (ctx) => {
    const c = ops.updateSchema(ctx.state, p(ctx, "id"), await body(ctx));
    return HttpResponse.json(out.corpus(ctx.state, c, out.indexRuns(ctx.state)));
  })),
  http.get("/v1/corpora/:id", route((ctx) => {
    const c = ctx.state.corpora.find((x) => x.id === p(ctx, "id"));
    return c ? HttpResponse.json(out.corpus(ctx.state, c, out.indexRuns(ctx.state))) : notFound("Corpus");
  })),
  http.put("/v1/corpora/:id/active-pipeline", route(async (ctx) => {
    const c = ctx.state.corpora.find((x) => x.id === p(ctx, "id"));
    if (!c) return notFound("Corpus");
    const body = (await ctx.request.json()) as { pipeline_id: string; force?: boolean };
    const pl = ctx.state.pipelines.find((x) => x.id === body.pipeline_id && x.corpus_id === c.id);
    if (!pl) return notFound("Pipeline");
    if (pl.archived) return err(409, "pipeline_archived", `${pl.name} is archived and cannot be made active.`);
    const h = pipelineHealth(ctx.state, pl);
    if (h.status !== "ready" && !body.force)
      return err(409, "index_incomplete", `${pl.name} is ${h.status} (${Math.round(h.coverage * 100)}% coverage). Confirm to make it active anyway.`, { status: h.status, coverage: h.coverage });
    c.active_pipeline_id = pl.id;
    return HttpResponse.json(out.corpus(ctx.state, c, out.indexRuns(ctx.state)));
  })),

  // Documents
  http.get("/v1/corpora/:id/documents", route((ctx) => {
    ops.findCorpus(ctx.state, p(ctx, "id"));
    const list = docs.listDocuments(ctx.state, p(ctx, "id"), new URL(ctx.request.url).searchParams);
    const pg = page(list, ctx.request);
    const index = out.indexRuns(ctx.state);
    return HttpResponse.json({ ...pg, items: pg.items.map((d) => out.document(ctx.state, d, index)) });
  })),
  http.post("/v1/corpora/:id/documents", route(async (ctx) => {
    const { doc, created } = docs.upload(ctx.state, p(ctx, "id"), await readForm(ctx.request));
    return HttpResponse.json(out.document(ctx.state, doc, out.indexRuns(ctx.state)), { status: created ? 201 : 200 });
  })),
  http.get("/v1/documents/:id", route((ctx) =>
    HttpResponse.json(out.document(ctx.state, docs.findDocument(ctx.state, p(ctx, "id")), out.indexRuns(ctx.state))),
  )),
  http.patch("/v1/documents/:id", route(async (ctx) => {
    const d = docs.patchDocument(ctx.state, p(ctx, "id"), await body(ctx));
    return HttpResponse.json(out.document(ctx.state, d, out.indexRuns(ctx.state)));
  })),
  http.put("/v1/documents/:id/content", route(async (ctx) => {
    const d = docs.replaceContent(ctx.state, p(ctx, "id"), await readForm(ctx.request));
    return HttpResponse.json(out.document(ctx.state, d, out.indexRuns(ctx.state)));
  })),
  http.delete("/v1/documents/:id", route((ctx) => {
    const d = docs.deleteDocument(ctx.state, p(ctx, "id"));
    return HttpResponse.json(out.document(ctx.state, d, out.indexRuns(ctx.state)), { status: 202 });
  })),
  http.get("/v1/documents/:id/content", route((ctx) => {
    const d = docs.findDocument(ctx.state, p(ctx, "id"));
    return new HttpResponse(docs.content(d), {
      headers: { "Content-Type": d.mime_type, "Content-Disposition": `attachment; filename="${d.filename.split("/").pop()}"` },
    });
  })),
  http.get("/v1/documents/:id/parsed", route((ctx) => {
    const d = docs.findDocument(ctx.state, p(ctx, "id"));
    return HttpResponse.json(docs.parsed(ctx.state, d, new URL(ctx.request.url).searchParams.get("pipeline_id") ?? ""));
  })),
  http.get("/v1/documents/:id/chunks", route((ctx) => {
    const d = docs.findDocument(ctx.state, p(ctx, "id"));
    const q = new URL(ctx.request.url).searchParams;
    return HttpResponse.json(docs.chunks(ctx.state, d, q.get("pipeline_id") ?? "", q.get("node_id")));
  })),

  // Pipelines
  http.get("/v1/corpora/:id/pipelines", route((ctx) => {
    const archived = new URL(ctx.request.url).searchParams.get("archived") === "true";
    const index = out.indexRuns(ctx.state);
    const items = ctx.state.pipelines
      .filter((x) => x.corpus_id === p(ctx, "id") && x.archived === archived)
      .sort((a, b) => b.created_at.localeCompare(a.created_at))
      .map((x) => out.pipeline(ctx.state, x, index));
    return HttpResponse.json(page(items, ctx.request));
  })),
  http.post("/v1/corpora/:id/pipelines", route(async (ctx) => {
    ops.findCorpus(ctx.state, p(ctx, "id"));
    const raw = await body<unknown>(ctx);
    if (new URL(ctx.request.url).searchParams.get("dry_run") === "true") return HttpResponse.json(pls.plan(ctx.state, p(ctx, "id"), raw));
    const rec = pls.create(ctx.state, p(ctx, "id"), raw);
    return HttpResponse.json(out.pipeline(ctx.state, rec, out.indexRuns(ctx.state)), { status: 201 });
  })),
  http.get("/v1/pipelines/:id/diff", route((ctx) =>
    HttpResponse.json(pls.diff(ctx.state, p(ctx, "id"), new URL(ctx.request.url).searchParams.get("against") ?? "")),
  )),
  http.get("/v1/pipelines/:id", route((ctx) => {
    const pl = ctx.state.pipelines.find((x) => x.id === p(ctx, "id"));
    return pl ? HttpResponse.json(out.pipeline(ctx.state, pl, out.indexRuns(ctx.state))) : notFound("Pipeline");
  })),
  http.get("/v1/pipelines/:id/status", route((ctx) => {
    const pl = ctx.state.pipelines.find((x) => x.id === p(ctx, "id"));
    return pl ? HttpResponse.json(out.pipelineStatus(ctx.state, pl, out.indexRuns(ctx.state))) : notFound("Pipeline");
  })),
  http.post("/v1/pipelines/:id/retry-failed", route((ctx) => {
    const pl = ctx.state.pipelines.find((x) => x.id === p(ctx, "id"));
    if (!pl) return notFound("Pipeline");
    const fps = new Set(pl.nodes.map((n) => n.node_fp));
    const retried = retryRuns(ctx.state.runs.filter((r) => r.corpus_id === pl.corpus_id && fps.has(r.node_fp)));
    return HttpResponse.json({ retried });
  })),
  http.post("/v1/pipelines/:id/archive", route((ctx) => {
    const pl = ctx.state.pipelines.find((x) => x.id === p(ctx, "id"));
    if (!pl) return notFound("Pipeline");
    const c = ctx.state.corpora.find((x) => x.id === pl.corpus_id);
    if (c?.active_pipeline_id === pl.id)
      return err(409, "pipeline_is_active", `${pl.name} is the active pipeline. Make another pipeline active before archiving it.`);
    pl.archived = true;
    refreshProviderUsage(ctx.state);
    return HttpResponse.json(out.pipeline(ctx.state, pl, out.indexRuns(ctx.state)));
  })),

  // Evaluation
  http.get("/v1/corpora/:id/eval/datasets", route((ctx) => {
    ops.findCorpus(ctx.state, p(ctx, "id"));
    const items = ctx.state.datasets.filter((d) => d.corpus_id === p(ctx, "id")).sort((a, b) => b.created_at.localeCompare(a.created_at));
    return HttpResponse.json(page(items, ctx.request));
  })),
  http.post("/v1/corpora/:id/eval/datasets", route(async (ctx) =>
    HttpResponse.json(ev.importForm(ctx.state, p(ctx, "id"), await readForm(ctx.request)), { status: 201 }),
  )),
  http.get("/v1/eval/datasets/:id", route((ctx) => HttpResponse.json(ev.findDataset(ctx.state, p(ctx, "id"))))),
  http.get("/v1/eval/datasets/:id/items", route((ctx) => {
    ev.findDataset(ctx.state, p(ctx, "id"));
    return HttpResponse.json(page(ctx.state.datasetItems[p(ctx, "id")] ?? [], ctx.request));
  })),
  http.delete("/v1/eval/datasets/:id", route((ctx) => {
    ev.deleteDataset(ctx.state, p(ctx, "id"));
    return new HttpResponse(null, { status: 204 });
  })),
  http.get("/v1/corpora/:id/eval/runs", route((ctx) => {
    ops.findCorpus(ctx.state, p(ctx, "id"));
    const items = ctx.state.evalRuns.filter((r) => r.corpus_id === p(ctx, "id")).sort((a, b) => b.created_at.localeCompare(a.created_at)).map(ev.runOut);
    return HttpResponse.json(page(items, ctx.request));
  })),
  http.post("/v1/eval/runs", route(async (ctx) => HttpResponse.json(ev.runOut(ev.createRun(ctx.state, await body(ctx))), { status: 201 }))),
  http.get("/v1/eval/runs/:id", route((ctx) => HttpResponse.json(ev.runDetail(ctx.state, ev.findRun(ctx.state, p(ctx, "id")))))),
  http.get("/v1/eval/runs/:id/items", route((ctx) => {
    const run = ev.findRun(ctx.state, p(ctx, "id"));
    const q = new URL(ctx.request.url).searchParams;
    const list = ev.itemComparisons(ctx.state, run, q.get("a") ?? "", q.get("b") ?? "", q.get("metric") ?? "mrr", q.get("only"));
    return HttpResponse.json(page(list, ctx.request));
  })),

  // Query
  http.post("/v1/corpora/:id/query", route(async (ctx) => HttpResponse.json(query(ctx.state, p(ctx, "id"), await body(ctx))))),

  // Node runs
  http.get("/v1/node-runs", route((ctx) => {
    const q = new URL(ctx.request.url).searchParams;
    const index = out.indexRuns(ctx.state);
    const readable = new Set(ctx.state.corpora.filter((c) => !ctx.user || ctx.user.is_platform_admin || auth.roleIn(ctx.state, ctx.user, c.team_id)).map((c) => c.id));
    let runs = ctx.state.runs.filter((r) => readable.has(r.corpus_id));
    const corpusId = q.get("corpus_id");
    const docId = q.get("document_id");
    const pipelineId = q.get("pipeline_id");
    if (corpusId) runs = runs.filter((r) => r.corpus_id === corpusId);
    if (docId) runs = runs.filter((r) => r.document_id === docId);
    if (pipelineId) {
      const pl = ctx.state.pipelines.find((x) => x.id === pipelineId);
      const fps = new Set(pl?.nodes.map((n) => n.node_fp) ?? []);
      runs = runs.filter((r) => r.corpus_id === pl?.corpus_id && fps.has(r.node_fp));
    }
    let items = runs.map((r) => out.nodeRun(ctx.state, r, index));
    const status = q.get("status");
    if (status) items = items.filter((r) => r.status === status);
    items.sort((a, b) => (b.finished_at ?? b.run_after).localeCompare(a.finished_at ?? a.run_after));
    return HttpResponse.json(page(items, ctx.request));
  })),
  // Admin
  http.post("/v1/admin/gc", route(async (ctx) => {
    const dryRun = !((await body<{ dry_run?: boolean }>(ctx)).dry_run === false);
    return HttpResponse.json(admin.collect(ctx.state, dryRun));
  })),

  http.post("/v1/node-runs/:id/retry", route((ctx) => {
    const run = ctx.state.runs.find((r) => r.id === Number(p(ctx, "id")));
    if (!run) return notFound("Node run");
    retryRuns([run]);
    return HttpResponse.json(out.nodeRun(ctx.state, run, out.indexRuns(ctx.state)));
  })),

  // Anything else under /v1 is not implemented by the mock yet.
  http.all("/v1/*", route(({ request }) => err(404, "not_found", `The mock API has no route for ${request.method} ${new URL(request.url).pathname}.`))),
];
