import { Navigate, type RouteObject } from "react-router";
import { CorpusList, ErrorBoundary, NotFound, RouteError } from "./app/pages";
import { CorpusLayout, PageLayout, Shell } from "./app/Shell";
import { ActivityPage } from "./features/activity/ActivityPage";
import { AdminPage } from "./features/admin/AdminPage";
import { SharedProvidersAdmin } from "./features/admin/SharedProvidersAdmin";
import { TeamsAdmin } from "./features/admin/TeamsAdmin";
import { UsersAdmin } from "./features/admin/UsersAdmin";
import { AuditPage } from "./features/audit/AuditPage";
import { KeysPage } from "./features/keys/KeysPage";
import { AccountPage } from "./features/auth/Account";
import { AuthLayout } from "./features/auth/AuthLayout";
import { Join } from "./features/auth/Join";
import { Login } from "./features/auth/Login";
import { RequireAuth } from "./features/auth/RequireAuth";
import { RequireCan } from "./features/auth/RequireCan";
import { Setup } from "./features/auth/Setup";
import { MembersPage } from "./features/members/MembersPage";
import { CorpusNew } from "./features/corpora/CorpusNew";
import { CorpusSettings } from "./features/corpora/CorpusSettings";
import { DocumentDetail } from "./features/documents/DocumentDetail";
import { DocumentList } from "./features/documents/DocumentList";
import { PipelineBuilder } from "./features/pipelines/PipelineBuilder";
import { PipelineDetail } from "./features/pipelines/PipelineDetail";
import { PipelineDiff } from "./features/pipelines/PipelineDiff";
import { PipelineList } from "./features/pipelines/PipelineList";
import { DatasetDetail } from "./features/eval/DatasetDetail";
import { EvalHome } from "./features/eval/EvalHome";
import { ItemDiff } from "./features/eval/ItemDiff";
import { RunComparison } from "./features/eval/RunComparison";
import { QueryPlayground } from "./features/query/QueryPlayground";
import { ProviderDetail } from "./features/providers/ProviderDetail";
import { ProviderList } from "./features/providers/ProviderList";
import { ProviderNew } from "./features/providers/ProviderNew";

const wrap = (el: React.ReactNode) => <ErrorBoundary>{el}</ErrorBoundary>;

export const routes: RouteObject[] = [
  {
    element: <AuthLayout />,
    children: [
      { path: "login", element: <Login /> },
      { path: "setup", element: <Setup /> },
      { path: "join/:token", element: <Join /> },
    ],
  },
  {
    element: <RequireAuth />,
    errorElement: <RouteError />,
    children: [
      {
        element: <Shell />,
        children: [
          {
            element: <PageLayout />,
            children: [
              { index: true, element: wrap(<CorpusList />) },
              { path: "corpora/new", element: wrap(<RequireCan capability="corpus:write" what="create corpora"><CorpusNew /></RequireCan>) },
              { path: "providers", element: wrap(<ProviderList />) },
              { path: "providers/new", element: wrap(<RequireCan capability="providers:manage" what="add providers"><ProviderNew /></RequireCan>) },
              { path: "providers/:providerId", element: wrap(<ProviderDetail />) },
              { path: "activity", element: wrap(<ActivityPage />) },
              { path: "admin", element: wrap(<RequireCan capability="system:admin" what="open server administration"><AdminPage /></RequireCan>) },
              { path: "admin/teams", element: wrap(<RequireCan capability="system:admin" what="manage teams"><TeamsAdmin /></RequireCan>) },
              { path: "admin/users", element: wrap(<RequireCan capability="system:admin" what="manage users"><UsersAdmin /></RequireCan>) },
              { path: "admin/shared-providers", element: wrap(<RequireCan capability="system:admin" what="manage shared providers"><SharedProvidersAdmin /></RequireCan>) },
              { path: "admin/shared-providers/new", element: wrap(<RequireCan capability="system:admin" what="publish shared providers"><ProviderNew shared /></RequireCan>) },
              { path: "keys", element: wrap(<KeysPage />) },
              { path: "audit", element: wrap(<RequireCan capability="audit:read" what="read the audit log"><AuditPage /></RequireCan>) },
              { path: "members", element: wrap(<RequireCan capability="members:manage" what="manage members"><MembersPage /></RequireCan>) },
              { path: "account", element: wrap(<AccountPage />) },
              { path: "*", element: <NotFound /> },
            ],
          },
          {
            path: "corpora/:corpusId",
            element: <CorpusLayout />,
            children: [
              { index: true, element: <Navigate to="pipelines" replace /> },
              { path: "documents", element: wrap(<DocumentList />) },
              { path: "documents/:documentId", element: wrap(<DocumentDetail />) },
              { path: "pipelines", element: wrap(<PipelineList />) },
              { path: "pipelines/new", element: wrap(<RequireCan capability="corpus:write" what="build pipelines"><PipelineBuilder /></RequireCan>) },
              { path: "pipelines/compare", element: wrap(<PipelineDiff />) },
              { path: "pipelines/:pipelineId", element: wrap(<PipelineDetail />) },
              { path: "query", element: wrap(<QueryPlayground />) },
              { path: "eval", element: wrap(<EvalHome />) },
              { path: "eval/datasets/:datasetId", element: wrap(<DatasetDetail />) },
              { path: "eval/runs/:runId", element: wrap(<RunComparison />) },
              { path: "eval/runs/:runId/items", element: wrap(<ItemDiff />) },
              { path: "settings", element: wrap(<CorpusSettings />) },
              { path: "*", element: <NotFound /> },
            ],
          },
        ],
      },
    ],
  },
];
