import { useMutation, useQuery as useRawQuery, useQueryClient, type Query, type QueryKey, type UseQueryOptions } from "@tanstack/react-query";
import { useMayDo } from "../features/auth/workspaceContext";
import { ApiError, request, setCsrf, upload } from "./client";
import { scoped, scopeKey, setScope, useScope } from "./scope";
import type {
  AuthConfig,
  AuthSession,
  Chunk,
  GcReport,
  Corpus,
  Document,
  EvalDataset,
  EvalItem,
  EvalItemComparison,
  EvalRun,
  EvalRunCreate,
  EvalRunDetail,
  CorpusCreate,
  Health,
  LoginRequest,
  Me,
  Member,
  MemberCandidate,
  MemberPut,
  ApiKey,
  ApiKeyCreate,
  ApiKeyCreated,
  AuditEvent,
  MetadataSchema,
  NodeRun,
  OcrStatus,
  Page,
  PasswordChangeRequest,
  Pipeline,
  PipelineConfig,
  PipelineDiff,
  PipelinePlan,
  PipelineStatus,
  Provider,
  ProviderInfo,
  PublishedProvider,
  SetupLink,
  SetupLinkIssue,
  User,
  UserCreate,
  UserCreated,
  UserPatch,
  TeamCreate,
  TeamPatch,
  ProviderCheck,
  ProviderCreate,
  ProviderType,
  QueryRequest,
  QueryResponse,
  SecretSet,
  SetupLinkInfo,
  SetupRequest,
  Team,
  TeamRole,
} from "./types";

const POLL_MS = 2000;
const OCR_POLL_MS = 3000;
const OCR_BUSY_POLL_MS = 1000;

/** Poll every 2 s while `busy(data)` is true; TanStack pauses polling when the tab is hidden. */
function pollWhile<T>(busy: (data: T) => boolean) {
  return (query: Query<T, Error, T, readonly unknown[]>) => (query.state.data && busy(query.state.data) ? POLL_MS : false);
}

const pipelineBusy = (p: { status: string }) => p.status === "building";

/**
 * A query for the current user and team: its key ends with that scope, so the same question asked for
 * another team is another cache entry and nothing is ever read across teams. (A change of scope also
 * drops the whole cache; the suffix is the second lock.)
 */
function useQuery<TData, TError = Error>(options: UseQueryOptions<TData, TError, TData, QueryKey>) {
  const scope = useScope();
  return useRawQuery({ ...options, queryKey: [...options.queryKey, scopeKey(scope)] });
}

export const keys = {
  health: ["health"] as const,
  authConfig: ["auth", "config"] as const,
  me: ["auth", "me"] as const,
  teams: ["auth", "teams"] as const,
  teamKeys: ["keys"] as const,
  audit: (params: Record<string, string | undefined>) => ["audit", params] as const,
  users: ["users"] as const,
  userKeys: (id: string) => ["users", id, "keys"] as const,
  sharedProviders: ["shared-providers"] as const,
  members: (teamId: string) => ["teams", teamId, "members"] as const,
  candidates: (teamId: string, q: string) => ["teams", teamId, "candidates", q] as const,
  setupLink: (token: string) => ["setup-link", token] as const,
  corpora: ["corpora"] as const,
  corpus: (id: string) => ["corpora", id] as const,
  pipelines: (corpusId: string, archived: boolean) => ["corpora", corpusId, "pipelines", { archived }] as const,
  pipeline: (id: string) => ["pipelines", id] as const,
  pipelineStatus: (id: string) => ["pipelines", id, "status"] as const,
  pipelineDiff: (a: string, b: string) => ["pipelines", a, "diff", b] as const,
  plan: (corpusId: string, config: string) => ["corpora", corpusId, "plan", config] as const,
  providers: ["providers"] as const,
  provider: (id: string) => ["providers", id] as const,
  providerTypes: ["provider-types"] as const,
  ocr: ["ocr-services"] as const,
  nodeRuns: (params: Record<string, string | undefined>) => ["node-runs", params] as const,
  documents: (corpusId: string, params: Record<string, string | undefined>) => ["corpora", corpusId, "documents", params] as const,
  document: (id: string) => ["documents", id] as const,
  parsed: (id: string, pipelineId: string) => ["documents", id, "parsed", pipelineId] as const,
  chunks: (id: string, pipelineId: string, nodeId: string) => ["documents", id, "chunks", pipelineId, nodeId] as const,
};

export function useHealth() {
  return useRawQuery({ queryKey: keys.health, queryFn: () => request<Health>("/health"), refetchInterval: 15_000, retry: false });
}

// ---------- Authentication and API keys ----------

export function useAuthConfig() {
  return useRawQuery({ queryKey: keys.authConfig, queryFn: () => request<AuthConfig>("/auth/config"), retry: false });
}

export function useMe() {
  return useRawQuery({ queryKey: keys.me, queryFn: () => request<Me>("/auth/me"), retry: false });
}

/** Invalidate auth state after a login/logout/setup so the gate and account menu catch up. */
function useInvalidateAuth() {
  const qc = useQueryClient();
  return (session: AuthSession) => {
    setCsrf(session.csrf);
    // Optimistically reflect the sign-in so the gate settles immediately, without a window where a
    // stale setup_required (or a missing me) sends the visitor back to setup/login.
    qc.setQueryData(keys.me, session.user);
    qc.setQueryData(keys.authConfig, {
      auth_required: true,
      setup_required: false,
      login_available: true,
      setup_allowed: true,
    });
    void qc.invalidateQueries({ queryKey: keys.me });
    void qc.invalidateQueries({ queryKey: keys.authConfig });
  };
}

export function useLogin() {
  const invalidate = useInvalidateAuth();
  return useMutation({
    mutationFn: (body: LoginRequest) => request<AuthSession>("/auth/login", { method: "POST", body }),
    onSuccess: (session) => invalidate(session),
  });
}

export function useSetup() {
  const invalidate = useInvalidateAuth();
  return useMutation({
    mutationFn: (body: SetupRequest) => request<AuthSession>("/auth/setup", { method: "POST", body }),
    onSuccess: (session) => invalidate(session),
  });
}

export function useLogout() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => request<void>("/auth/logout", { method: "POST" }),
    onSuccess: () => {
      setCsrf(null);
      setScope({ actor: null, team: null });
      qc.clear();
    },
  });
}

/** Choose a password with a setup link. Signs in like a login does. */
export function useRedeemSetupLink(token: string) {
  const invalidate = useInvalidateAuth();
  return useMutation({
    mutationFn: (password: string) => request<AuthSession>(`/auth/setup-link/${encodeURIComponent(token)}`, { method: "POST", body: { password } }),
    onSuccess: (session) => invalidate(session),
  });
}

/** What a setup link may say: who is joining which team in which role. A bad link is one 404; an old one a 410. */
export function useSetupLink(token: string) {
  return useRawQuery({
    queryKey: keys.setupLink(token),
    queryFn: () => request<SetupLinkInfo>(`/auth/setup-link/${encodeURIComponent(token)}`),
    retry: false,
    staleTime: Infinity,
  });
}

/** The teams a platform administrator may act in (members find theirs in `me.memberships`). */
export function useTeams(enabled: boolean) {
  return useRawQuery({ queryKey: keys.teams, queryFn: () => request<Page<Team>>("/teams", { query: { limit: 500 } }), enabled, retry: false });
}

// ---------- Members ----------

export function useMembers(teamId: string | null) {
  return useQuery({
    queryKey: keys.members(teamId ?? ""),
    queryFn: () => request<Page<Member>>(`/teams/${teamId}/members`, { query: { limit: 500 } }),
    enabled: Boolean(teamId),
    retry: false,
  });
}

/** People who could be added, found by name. Waits for three characters, as the server does. */
export function useMemberCandidates(teamId: string | null, q: string) {
  const term = q.trim();
  return useQuery({
    queryKey: keys.candidates(teamId ?? "", term),
    queryFn: () => request<MemberCandidate[]>(`/teams/${teamId}/member-candidates`, { query: { q: term } }),
    enabled: Boolean(teamId) && term.length >= 3,
    retry: false,
  });
}

export function usePutMember(teamId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ username, role }: { username: string } & MemberPut) =>
      request<Member>(`/teams/${teamId}/members/${encodeURIComponent(username)}`, { method: "PUT", body: { role } }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.members(teamId) });
      void qc.invalidateQueries({ queryKey: ["teams", teamId, "candidates"] });
    },
  });
}

export function useRemoveMember(teamId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (username: string) => request<void>(`/teams/${teamId}/members/${encodeURIComponent(username)}`, { method: "DELETE" }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.members(teamId) });
      void qc.invalidateQueries({ queryKey: ["teams", teamId, "candidates"] });
    },
  });
}

export type { TeamRole };

// ---------- Keys ----------

/** The active team's keys: every key for an owner, one's own for anyone else. */
export function useKeys() {
  return useQuery({ queryKey: keys.teamKeys, queryFn: () => request<Page<ApiKey>>("/keys", { query: { limit: 500 } }), retry: false });
}

export function useCreateKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: ApiKeyCreate) => request<ApiKeyCreated>("/keys", { method: "POST", body }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: keys.teamKeys }),
  });
}

export function useRevokeKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => request<void>(`/keys/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.teamKeys });
      void qc.invalidateQueries({ queryKey: ["users"] });
    },
  });
}

// ---------- Audit ----------

/** One team's audit events, or every team's (`teamId` null, platform administrators only), newest first. */
export function useAudit(teamId: string | null, filters: { action?: string; actor_kind?: string }, enabled = true) {
  const query = { ...filters, limit: 100 };
  return useQuery({
    queryKey: keys.audit({ team: teamId ?? "*", ...filters }),
    queryFn: () => request<Page<AuditEvent>>(teamId ? `/teams/${teamId}/audit` : "/audit", { query }),
    enabled,
    retry: false,
  });
}

// ---------- Platform administration ----------

export function useCreateTeam() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: TeamCreate) => request<Team>("/teams", { method: "POST", body }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: keys.teams }),
  });
}

export function usePatchTeam() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }: TeamPatch & { id: string }) => request<Team>(`/teams/${id}`, { method: "PATCH", body }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: keys.teams }),
  });
}

export function useUsers() {
  return useQuery({ queryKey: keys.users, queryFn: () => request<Page<User>>("/users", { query: { limit: 500 } }), retry: false });
}

/** The keys disabling this user would revoke, in every team. */
export function useUserKeys(id: string | null) {
  return useQuery({
    queryKey: keys.userKeys(id ?? ""),
    queryFn: () => request<Page<ApiKey>>(`/users/${id}/keys`),
    enabled: Boolean(id),
    retry: false,
    gcTime: 0,
  });
}

export function useCreateUser() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: UserCreate) => request<UserCreated>("/users", { method: "POST", body }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: keys.users }),
  });
}

export function usePatchUser() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }: UserPatch & { id: string }) => request<User>(`/users/${id}`, { method: "PATCH", body }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.users });
      void qc.invalidateQueries({ queryKey: keys.teamKeys });
    },
  });
}

export function useReissueSetupLink() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }: SetupLinkIssue & { id: string }) => request<SetupLink>(`/users/${id}/setup-link`, { method: "POST", body }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: keys.users }),
  });
}

/** Every shared provider with the teams it is enabled for. Platform administrators only. */
export function useSharedProviders(enabled = true) {
  return useQuery({
    queryKey: keys.sharedProviders,
    queryFn: () => request<Page<PublishedProvider>>("/shared-providers", { query: { limit: 500 } }),
    enabled,
    retry: false,
  });
}

export function useSetProviderEnabled() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ providerId, teamId, enabled }: { providerId: string; teamId: string; enabled: boolean }) =>
      request<void>(`/providers/${providerId}/teams/${teamId}`, { method: enabled ? "PUT" : "DELETE" }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.sharedProviders });
      void qc.invalidateQueries({ queryKey: keys.providers });
    },
  });
}

export function useChangePassword() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: PasswordChangeRequest) => request<void>("/auth/password", { method: "POST", body }),
    onSuccess: () => {
      setCsrf(null);
      setScope({ actor: null, team: null });
      qc.clear();
    },
  });
}

export function useCorpora() {
  return useQuery({
    queryKey: keys.corpora,
    queryFn: () => request<Page<Corpus>>("/corpora", { query: { limit: 500 } }),
    refetchInterval: pollWhile<Page<Corpus>>((d) => d.items.some((c) => c.pipelines.some(pipelineBusy))),
  });
}

export function useCorpus(id: string | undefined) {
  return useQuery({
    queryKey: keys.corpus(id ?? ""),
    queryFn: () => request<Corpus>(`/corpora/${id}`),
    enabled: Boolean(id),
    refetchInterval: pollWhile<Corpus>((c) => c.pipelines.some(pipelineBusy)),
  });
}

export function usePipelines(corpusId: string | undefined, archived = false) {
  return useQuery({
    queryKey: keys.pipelines(corpusId ?? "", archived),
    queryFn: () => request<Page<Pipeline>>(`/corpora/${corpusId}/pipelines`, { query: { archived, limit: 500 } }),
    enabled: Boolean(corpusId),
    refetchInterval: pollWhile<Page<Pipeline>>((d) => d.items.some(pipelineBusy)),
  });
}

export function usePipeline(id: string | undefined) {
  return useQuery({
    queryKey: keys.pipeline(id ?? ""),
    queryFn: () => request<Pipeline>(`/pipelines/${id}`),
    enabled: Boolean(id),
    refetchInterval: pollWhile<Pipeline>(pipelineBusy),
  });
}

export function usePipelineStatus(id: string | undefined) {
  return useQuery({
    queryKey: keys.pipelineStatus(id ?? ""),
    queryFn: () => request<PipelineStatus>(`/pipelines/${id}/status`),
    enabled: Boolean(id),
    refetchInterval: pollWhile<PipelineStatus>((s) => s.nodes.some((n) => n.counts.pending + n.counts.running > 0 && s.status === "building")),
  });
}

export function useProviders() {
  return useQuery({ queryKey: keys.providers, queryFn: () => request<Page<ProviderInfo>>("/providers", { query: { limit: 500 } }) });
}

/** OCR shims and their readiness. Polls while the tab is visible, faster while a test runs. */
export function useOcr() {
  const admin = useMayDo("system:admin"); // the OCR services are the server's, so only a platform administrator sees them
  return useQuery({
    queryKey: keys.ocr,
    queryFn: () => request<OcrStatus>("/ocr-services"),
    enabled: admin,
    retry: false,
    refetchInterval: ({ state }) => {
      if (state.error instanceof ApiError && (state.error.status === 401 || state.error.status === 403)) return false;
      const busy = state.data?.scanning || state.data?.services.some((s) => s.state === "checking" || s.state === "looking" || s.rechecking);
      return busy ? OCR_BUSY_POLL_MS : OCR_POLL_MS;
    },
  });
}

export function useOcrScan() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => request<OcrStatus>("/ocr-services/scan", { method: "POST" }),
    onSuccess: (status) => qc.setQueryData(scoped(keys.ocr), status),
  });
}

export function useOcrCheck(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => request<OcrStatus>(`/providers/${id}/ocr-check`, { method: "POST" }),
    onSuccess: (status) => qc.setQueryData(scoped(keys.ocr), status),
  });
}

export function useProvider(id: string | undefined) {
  return useQuery({ queryKey: keys.provider(id ?? ""), queryFn: () => request<ProviderInfo>(`/providers/${id}`), enabled: Boolean(id) });
}

export function useProviderTypes() {
  return useQuery({ queryKey: keys.providerTypes, queryFn: () => request<Page<ProviderType>>("/provider-types"), staleTime: Infinity });
}

export function useNodeRuns(params: Record<string, string | undefined>, opts: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: keys.nodeRuns(params),
    queryFn: () => request<Page<NodeRun>>("/node-runs", { query: { limit: 500, ...params } }),
    enabled: opts.enabled ?? true,
    refetchInterval: pollWhile<Page<NodeRun>>((d) => d.items.some((r) => r.status === "pending" || r.status === "running")),
  });
}

// ---------- Documents ----------

const docBusy = (d: Document) => d.status === "deleting" || d.ingestion.some((i) => i.state === "pending" || i.state === "running");

export function useDocuments(corpusId: string, params: Record<string, string | undefined>) {
  return useQuery({
    queryKey: keys.documents(corpusId, params),
    queryFn: () => request<Page<Document>>(`/corpora/${corpusId}/documents`, { query: { limit: 50, ...params } }),
    enabled: Boolean(corpusId),
    placeholderData: (prev) => prev,
    refetchInterval: pollWhile<Page<Document>>((d) => d.items.some(docBusy)),
  });
}

export function useDocument(id: string | undefined) {
  return useQuery({
    queryKey: keys.document(id ?? ""),
    queryFn: () => request<Document>(`/documents/${id}`),
    enabled: Boolean(id),
    refetchInterval: pollWhile<Document>(docBusy),
  });
}

export function useParsed(id: string, pipelineId: string | null) {
  return useQuery({
    queryKey: keys.parsed(id, pipelineId ?? ""),
    queryFn: () => request<Record<string, unknown>>(`/documents/${id}/parsed`, { query: { pipeline_id: pipelineId } }),
    enabled: Boolean(pipelineId),
    retry: false,
  });
}

export function useChunks(id: string, pipelineId: string | null, nodeId: string | null) {
  return useQuery({
    queryKey: keys.chunks(id, pipelineId ?? "", nodeId ?? ""),
    queryFn: () => request<Chunk[]>(`/documents/${id}/chunks`, { query: { pipeline_id: pipelineId, node_id: nodeId } }),
    enabled: Boolean(pipelineId),
  });
}

/** Invalidate document lists, the document, its runs and the corpus counts after a change. */
export function useInvalidateDocuments() {
  const qc = useQueryClient();
  return (doc?: Document) => {
    if (doc) qc.setQueryData(scoped(keys.document(doc.id)), doc);
    void qc.invalidateQueries({ queryKey: ["corpora"] });
    void qc.invalidateQueries({ queryKey: ["documents"] });
    void qc.invalidateQueries({ queryKey: ["node-runs"] });
    void qc.invalidateQueries({ queryKey: ["pipelines"] });
  };
}

export function usePatchDocument(id: string) {
  const invalidate = useInvalidateDocuments();
  return useMutation({
    mutationFn: (body: { metadata?: Record<string, unknown>; attributes?: Record<string, unknown> }) =>
      request<Document>(`/documents/${id}`, { method: "PATCH", body }),
    onSuccess: invalidate,
  });
}

export function useDeleteDocument() {
  const invalidate = useInvalidateDocuments();
  return useMutation({
    mutationFn: (id: string) => request<Document>(`/documents/${id}`, { method: "DELETE" }),
    onSuccess: invalidate,
  });
}

export function useRetryRun() {
  const invalidate = useInvalidateDocuments();
  return useMutation({
    mutationFn: (runId: number) => request<NodeRun>(`/node-runs/${runId}/retry`, { method: "POST" }),
    onSuccess: () => invalidate(),
  });
}

/** Invalidate everything that a change to a corpus's pipelines can affect. */
function useInvalidateCorpus() {
  const qc = useQueryClient();
  return () => {
    void qc.invalidateQueries({ queryKey: ["corpora"] });
    void qc.invalidateQueries({ queryKey: ["pipelines"] });
    void qc.invalidateQueries({ queryKey: ["node-runs"] });
    void qc.invalidateQueries({ queryKey: keys.providers });
  };
}

export function useRetryFailed() {
  const invalidate = useInvalidateCorpus();
  return useMutation({
    mutationFn: (pipelineId: string) => request<{ retried: number }>(`/pipelines/${pipelineId}/retry-failed`, { method: "POST" }),
    onSuccess: invalidate,
  });
}

export function useArchivePipeline() {
  const invalidate = useInvalidateCorpus();
  return useMutation({
    mutationFn: (pipelineId: string) => request<Pipeline>(`/pipelines/${pipelineId}/archive`, { method: "POST" }),
    onSuccess: invalidate,
  });
}

export function useSetActivePipeline() {
  const invalidate = useInvalidateCorpus();
  return useMutation({
    mutationFn: ({ corpusId, pipelineId, force }: { corpusId: string; pipelineId: string; force?: boolean }) =>
      request<Corpus>(`/corpora/${corpusId}/active-pipeline`, { method: "PUT", body: { pipeline_id: pipelineId, force } }),
    onSuccess: invalidate,
  });
}

// ---------- Providers ----------

function useInvalidateProviders() {
  const qc = useQueryClient();
  return (p?: Provider) => {
    if (p) qc.setQueryData(scoped(keys.provider(p.id)), p);
    void qc.invalidateQueries({ queryKey: keys.providers });
    void qc.invalidateQueries({ queryKey: keys.ocr });
  };
}

/** Create a provider the team owns, or (`shared`, platform administrators) publish one every team can be given. */
export function useCreateProvider(shared = false) {
  const invalidate = useInvalidateProviders();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: ProviderCreate) => request<Provider>(shared ? "/shared-providers" : "/providers", { method: "POST", body }),
    onSuccess: (p) => {
      invalidate(p);
      if (shared) void qc.invalidateQueries({ queryKey: keys.sharedProviders });
    },
  });
}

export function usePatchProvider(id: string) {
  const invalidate = useInvalidateProviders();
  return useMutation({
    mutationFn: (config: Record<string, unknown>) => request<Provider>(`/providers/${id}`, { method: "PATCH", body: { config } }),
    onSuccess: invalidate,
  });
}

export function useDeleteProvider() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => request<void>(`/providers/${id}`, { method: "DELETE" }),
    onSuccess: (_, id) => {
      qc.removeQueries({ queryKey: scoped(keys.provider(id)) });
      void qc.invalidateQueries({ queryKey: keys.providers });
      void qc.invalidateQueries({ queryKey: keys.ocr });
    },
  });
}

export function useSetSecret(id: string) {
  const invalidate = useInvalidateProviders();
  return useMutation({
    mutationFn: ({ key, body }: { key: string; body: SecretSet }) =>
      request<Provider>(`/providers/${id}/secrets/${encodeURIComponent(key)}`, { method: "PUT", body }),
    onSuccess: invalidate,
  });
}

export function useDeleteSecret(id: string) {
  const invalidate = useInvalidateProviders();
  return useMutation({
    mutationFn: (key: string) => request<Provider>(`/providers/${id}/secrets/${encodeURIComponent(key)}`, { method: "DELETE" }),
    onSuccess: invalidate,
  });
}

export function useTestProvider(id: string) {
  const qc = useQueryClient();
  return useMutation({
    // A deep test checks a sample document or a vector store's live behavior.
    mutationFn: (deep?: boolean) => request<ProviderCheck>(`/providers/${id}/test`, { method: "POST", query: deep ? { deep: "true" } : undefined }),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.provider(id) }),
  });
}

// ---------- Corpora ----------

function useInvalidateCorpora() {
  const qc = useQueryClient();
  return (c: Corpus) => {
    qc.setQueryData(scoped(keys.corpus(c.id)), c);
    void qc.invalidateQueries({ queryKey: keys.corpora });
  };
}

export function useCreateCorpus() {
  const invalidate = useInvalidateCorpora();
  return useMutation({
    mutationFn: (body: CorpusCreate) => request<Corpus>("/corpora", { method: "POST", body }),
    onSuccess: invalidate,
  });
}

export function useRenameCorpus(id: string) {
  const invalidate = useInvalidateCorpora();
  return useMutation({
    mutationFn: (name: string) => request<Corpus>(`/corpora/${id}`, { method: "PATCH", body: { name } }),
    onSuccess: invalidate,
  });
}

export function useUpdateSchema(id: string) {
  const invalidate = useInvalidateCorpora();
  return useMutation({
    mutationFn: (schema: MetadataSchema) => request<Corpus>(`/corpora/${id}/metadata-schema`, { method: "PATCH", body: schema }),
    onSuccess: invalidate,
  });
}

// ---------- Pipelines: plan, create, diff ----------

/** The dry-run plan for a configuration (always 200, problems included). Keyed by its JSON. */
export function usePlan(corpusId: string, config: PipelineConfig | null) {
  const text = config ? JSON.stringify(config) : "";
  return useQuery({
    queryKey: keys.plan(corpusId, text),
    queryFn: ({ signal }) => request<PipelinePlan>(`/corpora/${corpusId}/pipelines`, { method: "POST", body: config, query: { dry_run: true }, signal }),
    enabled: Boolean(corpusId && config),
    placeholderData: (prev) => prev,
    staleTime: 5000,
  });
}

export function useCreatePipeline(corpusId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (config: PipelineConfig) => request<Pipeline>(`/corpora/${corpusId}/pipelines`, { method: "POST", body: config }),
    onSuccess: (p) => {
      qc.setQueryData(scoped(keys.pipeline(p.id)), p);
      void qc.invalidateQueries({ queryKey: ["corpora"] });
      void qc.invalidateQueries({ queryKey: ["pipelines"] });
      void qc.invalidateQueries({ queryKey: keys.providers });
    },
  });
}

export function usePipelineDiff(a: string | null, b: string | null) {
  return useQuery({
    queryKey: keys.pipelineDiff(a ?? "", b ?? ""),
    queryFn: () => request<PipelineDiff>(`/pipelines/${a}/diff`, { query: { against: b } }),
    enabled: Boolean(a && b && a !== b),
  });
}

// ---------- Query ----------

/**
 * Results for a submitted query. The submitted query lives in the URL, so it is keyed on the
 * request and re-runs on reload; it never refetches on its own (a query may call paid providers).
 */
export function useQueryResults(corpusId: string, body: QueryRequest | null) {
  return useQuery({
    queryKey: ["query", corpusId, body],
    queryFn: ({ signal }) => request<QueryResponse>(`/corpora/${corpusId}/query`, { method: "POST", body: body!, signal }),
    enabled: Boolean(corpusId && body?.query.trim()),
    staleTime: Infinity,
    gcTime: 5 * 60_000,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

// ---------- Evaluation ----------

const runBusy = (r: EvalRun) => r.status === "pending" || r.status === "running";

export function useDatasets(corpusId: string) {
  return useQuery({ queryKey: ["corpora", corpusId, "eval", "datasets"], queryFn: () => request<Page<EvalDataset>>(`/corpora/${corpusId}/eval/datasets`, { query: { limit: 500 } }), enabled: Boolean(corpusId) });
}

export function useDataset(id: string | undefined) {
  return useQuery({ queryKey: ["eval", "datasets", id], queryFn: () => request<EvalDataset>(`/eval/datasets/${id}`), enabled: Boolean(id) });
}

export function useDatasetItems(id: string | undefined) {
  return useQuery({ queryKey: ["eval", "datasets", id, "items"], queryFn: () => request<Page<EvalItem>>(`/eval/datasets/${id}/items`, { query: { limit: 500 } }), enabled: Boolean(id) });
}

export function useEvalRuns(corpusId: string) {
  return useQuery({
    queryKey: ["corpora", corpusId, "eval", "runs"],
    queryFn: () => request<Page<EvalRun>>(`/corpora/${corpusId}/eval/runs`, { query: { limit: 500 } }),
    enabled: Boolean(corpusId),
    refetchInterval: pollWhile<Page<EvalRun>>((d) => d.items.some(runBusy)),
  });
}

export function useEvalRun(id: string | undefined) {
  return useQuery({
    queryKey: ["eval", "runs", id],
    queryFn: () => request<EvalRunDetail>(`/eval/runs/${id}`),
    enabled: Boolean(id),
    refetchInterval: pollWhile<EvalRunDetail>(runBusy),
  });
}

export function useRunItems(runId: string | undefined, a: string | null, b: string | null, metric: string, only: string | null) {
  return useQuery({
    queryKey: ["eval", "runs", runId, "items", a, b, metric, only],
    queryFn: () => request<Page<EvalItemComparison>>(`/eval/runs/${runId}/items`, { query: { a, b, metric, only, limit: 500 } }),
    enabled: Boolean(runId && a && b && a !== b),
  });
}

function useInvalidateEval() {
  const qc = useQueryClient();
  return () => {
    void qc.invalidateQueries({ queryKey: ["corpora"] });
    void qc.invalidateQueries({ queryKey: ["eval"] });
  };
}

export function useImportDataset(corpusId: string) {
  const invalidate = useInvalidateEval();
  return useMutation({
    mutationFn: ({ name, file }: { name: string; file: File }) => {
      const form = new FormData();
      form.set("name", name);
      form.set("file", file, file.name);
      return upload<EvalDataset>(`/corpora/${corpusId}/eval/datasets`, form).then((r) => r.body);
    },
    onSuccess: invalidate,
  });
}

export function useDeleteDataset() {
  const invalidate = useInvalidateEval();
  return useMutation({ mutationFn: (id: string) => request<void>(`/eval/datasets/${id}`, { method: "DELETE" }), onSuccess: invalidate });
}

export function useCreateRun() {
  const invalidate = useInvalidateEval();
  return useMutation({ mutationFn: (body: EvalRunCreate) => request<EvalRun>("/eval/runs", { method: "POST", body }), onSuccess: invalidate });
}

// ---------- Admin ----------

function useInvalidateAdmin() {
  const qc = useQueryClient();
  return () => {
    void qc.invalidateQueries({ queryKey: ["corpora"] });
    void qc.invalidateQueries({ queryKey: ["pipelines"] });
    void qc.invalidateQueries({ queryKey: ["node-runs"] });
    void qc.invalidateQueries({ queryKey: keys.providers });
  };
}

/** Preview what garbage collection would remove (changes nothing). */
export function useGcPreview() {
  const invalidate = useInvalidateAdmin();
  return useMutation({
    mutationFn: () => request<GcReport>("/admin/gc", { method: "POST", body: { dry_run: true } }),
    onSuccess: invalidate,
  });
}

/** Run garbage collection for real. */
export function useGcRun() {
  const invalidate = useInvalidateAdmin();
  return useMutation({
    mutationFn: () => request<GcReport>("/admin/gc", { method: "POST", body: { dry_run: false } }),
    onSuccess: invalidate,
  });
}

