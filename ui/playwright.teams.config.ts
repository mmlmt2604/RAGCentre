// Two-team end-to-end run against a real RAGCentre server (P9a: teams in the web UI).
//
//   npm run build
//   npm run e2e:teams
//
// Playwright starts `ragcentre serve` on a fresh, temporary data directory. The global setup seeds it
// with a platform admin, team Alpha (owner, editor, viewer), team Beta (editor) and one corpus with a
// document in each team. Nothing is mocked. Set RAGCENTRE_TEAMS_SHOTS to choose where screenshots go.
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig, devices } from "@playwright/test";

const port = Number(process.env.RAGCENTRE_TEAMS_PORT ?? 8721);
export const baseURL = `http://127.0.0.1:${port}`;
const dataDir = process.env.RAGCENTRE_TEAMS_DATA_DIR ?? mkdtempSync(join(tmpdir(), "ragcentre-teams-"));
process.env.RAGCENTRE_TEAMS_DATA_DIR = dataDir; // workers re-evaluate this file; keep one directory
process.env.RAGCENTRE_TEAMS_PORT = String(port);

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
  webServer: {
    command: `uv run ragcentre serve --port ${port} --workers 2`,
    cwd: resolve(fileURLToPath(new URL(".", import.meta.url)), ".."),
    url: `${baseURL}/v1/health`,
    reuseExistingServer: false,
    timeout: 60_000,
    env: {
      RAGCENTRE_DATA_DIR: dataDir,
      RAGCENTRE_LOG_LEVEL: "WARNING",
      // Short enough for the expiry test to wait it out; every other test is active well inside it.
      RAGCENTRE_SESSION_IDLE_SECONDS: process.env.RAGCENTRE_TEAMS_IDLE ?? "40",
    },
  },
});
