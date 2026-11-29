// What a mock request needs: a collection route acts for the team named in the header; a resource route
// belongs to the team that owns the thing its id names; some routes are for platform administrators only.
// A mirror of the backend's policy table, as far as the UI's calls need it.
import type { Cap } from "./auth";
import type { MockState } from "./store";

export type Policy =
  | { kind: "none" }
  | { kind: "collection"; cap: Cap; action: string }
  | { kind: "resource"; teamId: string; cap: Cap; action: string }
  | { kind: "system"; action: string };

const NONE: Policy = { kind: "none" };
const SEGMENT = "([^/]+)";

function corpusTeam(state: MockState, corpusId: string | null | undefined): string | null {
  return state.corpora.find((c) => c.id === corpusId)?.team_id ?? null;
}

export async function classify(state: MockState, request: Request): Promise<Policy> {
  const url = new URL(request.url);
  const path = url.pathname.replace(/^\/v1/, "");
  const read = request.method === "GET" || request.method === "HEAD";
  const resource = (teamId: string | null, cap: Cap, action: string): Policy => (teamId ? { kind: "resource", teamId, cap, action } : NONE);
  const write = (teamId: string | null) => resource(teamId, read ? "read" : "write", read ? "read this" : "change corpora, documents and pipelines");

  if (path === "/corpora") return read ? { kind: "collection", cap: "read", action: "list corpora" } : { kind: "collection", cap: "write", action: "create corpora" };
  if (path === "/providers") return read ? { kind: "collection", cap: "read", action: "list providers" } : { kind: "collection", cap: "providers", action: "add providers" };
  if (/^\/(ocr-services|admin)(\/|$)/.test(path) || /^\/providers\/[^/]+\/ocr-check$/.test(path)) return { kind: "system", action: "manage OCR and maintenance" };

  let m = path.match(new RegExp(`^/corpora/${SEGMENT}(/.*)?$`));
  if (m) {
    if (request.method === "POST" && m[2] === "/query") return resource(corpusTeam(state, m[1]), "read", "query");
    return write(corpusTeam(state, m[1]));
  }
  m = path.match(new RegExp(`^/documents/${SEGMENT}`));
  if (m) return write(corpusTeam(state, state.documents.find((d) => d.id === m![1])?.corpus_id));
  m = path.match(new RegExp(`^/pipelines/${SEGMENT}`));
  if (m) return write(corpusTeam(state, state.pipelines.find((x) => x.id === m![1])?.corpus_id));
  m = path.match(new RegExp(`^/eval/datasets/${SEGMENT}`));
  if (m) return write(corpusTeam(state, state.datasets.find((d) => d.id === m![1])?.corpus_id));
  m = path.match(new RegExp(`^/eval/runs/${SEGMENT}`));
  if (m) return write(corpusTeam(state, state.evalRuns.find((r) => r.id === m![1])?.corpus_id));
  if (path === "/eval/runs" && request.method === "POST") {
    const dataset = (await request.clone().json().catch(() => ({}))) as { dataset_id?: string };
    return write(corpusTeam(state, state.datasets.find((d) => d.id === dataset.dataset_id)?.corpus_id));
  }
  m = path.match(new RegExp(`^/node-runs/${SEGMENT}/retry$`));
  if (m) return write(corpusTeam(state, state.runs.find((r) => r.id === Number(m![1]))?.corpus_id));
  if (path === "/node-runs") {
    const q = url.searchParams;
    const pipeline = state.pipelines.find((x) => x.id === q.get("pipeline_id"));
    const document = state.documents.find((d) => d.id === q.get("document_id"));
    return resource(corpusTeam(state, q.get("corpus_id") ?? pipeline?.corpus_id ?? document?.corpus_id), "read", "read runs");
  }
  m = path.match(new RegExp(`^/providers/${SEGMENT}`));
  if (m) {
    const provider = state.providers.find((x) => x.id === m![1]);
    // A built-in provider belongs to no team: every member may read it, nobody changes it here.
    if (!provider?.team_id) return NONE;
    return read ? resource(provider.team_id, "read", "read providers") : resource(provider.team_id, "providers", "manage providers");
  }
  return NONE;
}
