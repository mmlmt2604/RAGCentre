// Type-level check that the backend matches the hand-written API contract (IMPLEMENTATION_PLAN.md M11).
//
// `generated/openapi.ts` is produced from the backend's OpenAPI document by `npm run types:api`.
// Every response the backend declares must be assignable to the type the UI expects, and every
// request body the UI sends must be assignable to what the backend accepts. A mismatch is a
// compile error in this file, so `npm run typecheck` (and CI) fails on drift.
//
// This file has no runtime content and is never imported.
import type { components } from "./generated/openapi";
import type * as T from "./types";

type S = components["schemas"];

/** Compiles only when `From` is assignable to `To`. */
type Assignable<From extends To, To> = [From, To];

// ---- responses: backend -> UI ----------------------------------------------------------------
export type ResponseChecks = [
  Assignable<S["Health"], T.Health>,
  Assignable<S["ProviderType"], T.ProviderType>,
  Assignable<S["Page_ProviderType_"], T.Page<T.ProviderType>>,
  Assignable<S["Provider"], T.Provider>,
  Assignable<S["SharedProvider"], T.SharedProvider>,
  Assignable<S["Page_Union_Provider__SharedProvider__"], T.Page<T.ProviderInfo>>,
  Assignable<S["TeamProviderTestResult"], T.TeamProviderTestResult>,
  Assignable<S["ProviderTestResult"], T.ProviderTestResult>,
  Assignable<S["OcrService"], T.OcrService>,
  Assignable<S["OcrStatus"], T.OcrStatus>,
  Assignable<S["MetadataSchema-Output"], T.MetadataSchema>,
  Assignable<S["PipelineSummary"], T.PipelineSummary>,
  Assignable<S["Corpus"], T.Corpus>,
  Assignable<S["Page_Corpus_"], T.Page<T.Corpus>>,
  Assignable<S["DocumentIngestion"], T.DocumentIngestion>,
  Assignable<S["Document"], T.Document>,
  Assignable<S["Page_Document_"], T.Page<T.Document>>,
  Assignable<S["Chunk"], T.Chunk>,
  Assignable<S["ChunkWindow"], T.ChunkWindow>,
  Assignable<S["DocumentOutline"], T.DocumentOutline>,
  Assignable<S["PipelinePlan"], T.PipelinePlan>,
  Assignable<S["Pipeline"], T.Pipeline>,
  Assignable<S["Page_Pipeline_"], T.Page<T.Pipeline>>,
  Assignable<S["PipelineStatus"], T.PipelineStatus>,
  Assignable<S["PipelineDiff"], T.PipelineDiff>,
  Assignable<S["NodeRun"], T.NodeRun>,
  Assignable<S["Page_NodeRun_"], T.Page<T.NodeRun>>,
  Assignable<S["QueryResponse"], T.QueryResponse>,
  Assignable<S["EvalItem"], T.EvalItem>,
  Assignable<S["Page_EvalItem_"], T.Page<T.EvalItem>>,
  Assignable<S["EvalDataset"], T.EvalDataset>,
  Assignable<S["Page_EvalDataset_"], T.Page<T.EvalDataset>>,
  Assignable<S["EvalRun"], T.EvalRun>,
  Assignable<S["Page_EvalRun_"], T.Page<T.EvalRun>>,
  Assignable<S["EvalRunDetail"], T.EvalRunDetail>,
  Assignable<S["EvalItemComparison"], T.EvalItemComparison>,
  Assignable<S["Page_EvalItemComparison_"], T.Page<T.EvalItemComparison>>,
  Assignable<S["GcReport"], T.GcReport>,
  Assignable<S["AuthConfig"], T.AuthConfig>,
  Assignable<S["WhoAmI"], T.WhoAmI>,
  Assignable<S["Me"], T.Me>,
  Assignable<S["Membership"], T.Membership>,
  Assignable<S["Team"], T.Team>,
  Assignable<S["Page_Team_"], T.Page<T.Team>>,
  Assignable<S["Member"], T.Member>,
  Assignable<S["Page_Member_"], T.Page<T.Member>>,
  Assignable<S["MemberCandidate"], T.MemberCandidate>,
  Assignable<S["SetupLinkInfo"], T.SetupLinkInfo>,
  Assignable<S["AuthSession"], T.AuthSession>,
  Assignable<S["CsrfToken"], T.CsrfToken>,
  Assignable<S["ApiKey"], T.ApiKey>,
  Assignable<S["Page_ApiKey_"], T.Page<T.ApiKey>>,
  Assignable<S["ApiKeyCreated"], T.ApiKeyCreated>,
  Assignable<S["AuditEvent"], T.AuditEvent>,
  Assignable<S["Page_AuditEvent_"], T.Page<T.AuditEvent>>,
  Assignable<S["User"], T.User>,
  Assignable<S["Page_User_"], T.Page<T.User>>,
  Assignable<S["UserCreated"], T.UserCreated>,
  Assignable<S["SetupLink"], T.SetupLink>,
  Assignable<S["PublishedProvider"], T.PublishedProvider>,
  Assignable<S["Page_PublishedProvider_"], T.Page<T.PublishedProvider>>,
];

// ---- request bodies: UI -> backend -----------------------------------------------------------
export type RequestChecks = [
  Assignable<T.ProviderCreate, S["ProviderCreate"]>,
  Assignable<T.ProviderPatch, S["ProviderPatch"]>,
  Assignable<T.CorpusCreate, S["CorpusCreate"]>,
  Assignable<T.CorpusPatch, S["CorpusPatch"]>,
  Assignable<T.MetadataSchema, S["MetadataSchema-Input"]>,
  Assignable<T.SecretSet, S["SecretSet"]>,
  Assignable<T.QueryRequest, S["QueryRequest"]>,
  Assignable<T.EvalRunCreate, S["EvalRunCreate"]>,
  Assignable<T.SetupRequest, S["SetupRequest"]>,
  Assignable<T.LoginRequest, S["LoginRequest"]>,
  Assignable<T.PasswordChangeRequest, S["PasswordChangeRequest"]>,
  Assignable<T.MemberPut, S["MemberPut"]>,
  Assignable<T.SetupLinkRedeem, S["SetupLinkRedeem"]>,
  Assignable<T.ApiKeyCreate, S["ApiKeyCreate"]>,
  Assignable<T.TeamCreate, S["TeamCreate"]>,
  Assignable<T.TeamPatch, S["TeamPatch"]>,
  Assignable<T.UserCreate, S["UserCreate"]>,
  Assignable<T.UserPatch, S["UserPatch"]>,
  Assignable<T.SetupLinkIssue, S["SetupLinkIssue"]>,
];
