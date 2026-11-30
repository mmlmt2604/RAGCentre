// Two-team end-to-end run against a real RAGCentre server (P9a: teams in the web UI).
//
//   npm run build
//   npm run e2e:teams
//
// Playwright starts `ragcentre serve` on a fresh, temporary data directory. The global setup seeds it
// with a platform admin, team Alpha (owner, editor, viewer), team Beta (editor) and one corpus with a
// document in each team. A mock OpenID Connect provider (ragcentre.testing.mock_idp, not Dex or Keycloak) runs
// beside it for the single sign-on tests. Set RAGCENTRE_TEAMS_SHOTS to choose where screenshots go.
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig, devices } from "@playwright/test";

const port = Number(process.env.RAGCENTRE_TEAMS_PORT ?? 8721);
const idpPort = Number(process.env.RAGCENTRE_TEAMS_IDP_PORT ?? 8722);
export const baseURL = `http://127.0.0.1:${port}`;
const dataDir = process.env.RAGCENTRE_TEAMS_DATA_DIR ?? mkdtempSync(join(tmpdir(), "ragcentre-teams-"));
process.env.RAGCENTRE_TEAMS_DATA_DIR = dataDir; // workers re-evaluate this file; keep one directory
process.env.RAGCENTRE_TEAMS_PORT = String(port);
process.env.RAGCENTRE_TEAMS_IDP_PORT = String(idpPort);

const root = resolve(fileURLToPath(new URL(".", import.meta.url)), "..");

export default defineConfig({
  testDir: "./e2e/teams",
  fullyParallel: false,
  workers: 1,
  reporter: "list",
  globalSetup: "./e2e/teams/global-setup.ts",
  timeout: 90_000,
  expect: { timeout: 15_000 },
  use: {
    baseURL,
    trace: "retain-on-failure",
    ...devices["Desktop Chrome"],
    viewport: { width: 1440, height: 900 },
  },
  webServer: [
    {
      command: `uv run python -m ragcentre.testing.mock_idp --port ${idpPort} --client-id ragcentre`,
      cwd: root,
      url: `http://127.0.0.1:${idpPort}/.well-known/openid-configuration`,
      reuseExistingServer: false,
      timeout: 60_000,
    },
    {
      command: `uv run ragcentre serve --port ${port} --workers 2`,
      cwd: root,
      url: `${baseURL}/v1/health`,
      reuseExistingServer: false,
      timeout: 60_000,
      env: {
        RAGCENTRE_DATA_DIR: dataDir,
        RAGCENTRE_LOG_LEVEL: "WARNING",
        // Short enough for the expiry test to wait it out; every other test is active well inside it.
        RAGCENTRE_SESSION_IDLE_SECONDS: process.env.RAGCENTRE_TEAMS_IDLE ?? "40",
        RAGCENTRE_OIDC_ISSUER: `http://127.0.0.1:${idpPort}`,
        RAGCENTRE_OIDC_CLIENT_ID: "ragcentre",
        RAGCENTRE_OIDC_REDIRECT_URI: `${baseURL}/v1/auth/oidc/callback`,
        RAGCENTRE_OIDC_ADMIN_GROUP: "platform-admins",
        // The provider is on loopback, which the egress policy refuses unless it is listed; the shared-provider
        // test publishes a provider at a name that does not resolve, which an allowlist also has to name.
        RAGCENTRE_EGRESS_ALLOW: "127.0.0.1,embed-shared.sentinel.test",
      },
    },
  ],
});
