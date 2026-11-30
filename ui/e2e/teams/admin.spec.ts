// Administration in the web UI, against the server seeded by global-setup.ts: keys, audit, shared
// providers, teams and users. Every test makes its own names so the order of tests does not matter.
import { expect, request, test, type Page } from "@playwright/test";
import { mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Client, origin, readWorld, redeem } from "./world";

const shots = process.env.RAGCENTRE_TEAMS_SHOTS ?? join(tmpdir(), "ragcentre-teams-shots");
mkdirSync(shots, { recursive: true });
const shot = (page: Page, name: string) => page.screenshot({ path: join(shots, `${name}.png`), fullPage: false });
const unique = (prefix: string) => `${prefix}-${Date.now().toString(36)}`;

async function signIn(page: Page, username: string, team = "Alpha"): Promise<void> {
  await page.goto("/login");
  await page.getByRole("textbox", { name: "Username", exact: true }).fill(username);
  await page.getByLabel("Password", { exact: true }).fill(readWorld().password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  const chooser = page.getByRole("heading", { name: "Choose a team" });
  const keys = page.getByRole("link", { name: "Keys" });
  await expect(chooser.or(keys)).toBeVisible();
  if (await chooser.isVisible()) await page.getByRole("button", { name: new RegExp(`^${team}\\b`) }).click();
  await expect(keys).toBeVisible();
}

function namedRecords(body: string, name: string): Record<string, unknown>[] {
  const found: Record<string, unknown>[] = [];
  const walk = (value: unknown): void => {
    if (Array.isArray(value)) value.forEach(walk);
    else if (value && typeof value === "object") {
      const record = value as Record<string, unknown>;
      if (record.name === name) found.push(record);
      Object.values(record).forEach(walk);
    }
  };
  try {
    walk(JSON.parse(body));
  } catch {
    /* not JSON */
  }
  return found;
}

const admin = () => Client.signIn("root", readWorld().password);

async function newUser(root: Client, username: string, teamId: string, role: string): Promise<void> {
  const made = await root.call<{ setup_link: { token: string } }>("POST", "/users", { json: { username, display_name: username, team_id: teamId, role } });
  await redeem(made.setup_link.token, readWorld().password);
}

async function keyStatus(key: string): Promise<number> {
  const ctx = await request.newContext({ baseURL: origin, extraHTTPHeaders: { Authorization: `Bearer ${key}` } });
  const res = await ctx.get("/v1/corpora");
  await ctx.dispose();
  return res.status();
}

test("an owner mints, lists and revokes a key, and the audit log records it", async ({ page }) => {
  await signIn(page, "alpha-owner");
  await page.getByRole("link", { name: "Keys" }).click();
  await expect(page.getByRole("heading", { name: "Keys", exact: true })).toBeVisible();
  const purpose = unique("ci");
  await page.getByLabel("Purpose").fill(purpose);
  await page.getByLabel("Scope").selectOption("full");
  await page.getByRole("button", { name: "Create key" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText("Copy this key now")).toBeVisible();
  const key = (await dialog.locator("pre code").innerText()).trim();
  await expect(dialog).toContainText("Alpha");
  await expect(dialog).toContainText("alpha-owner");
  await shot(page, "p9b-01-key-created");
  expect(await keyStatus(key)).toBe(200);
  await dialog.getByRole("button", { name: "Done" }).click();

  const row = page.locator("tr", { hasText: `alpha-${purpose}` });
  await expect(row).toContainText("alpha");
  await expect(row).toContainText("Full");
  await expect(row).toContainText("alpha-owner");
  await shot(page, "p9b-02-keys-list");
  await row.getByRole("button", { name: `Revoke alpha-${purpose}` }).click();
  await shot(page, "p9b-03-key-revoke-confirm");
  await page.getByRole("dialog").getByRole("button", { name: "Revoke", exact: true }).click();
  await expect(row).toHaveCount(0);
  expect(await keyStatus(key)).toBe(401);

  await page.getByRole("link", { name: "Audit" }).click();
  await expect(page.getByRole("heading", { name: "Audit", exact: true })).toBeVisible();
  await expect(page.locator("tr", { hasText: "key.create" }).first()).toBeVisible();
  await expect(page.locator("tr", { hasText: "key.revoke" }).first()).toBeVisible();
  await shot(page, "p9b-04-audit-team");
});

test("an editor sees only their own keys and cannot open the audit log or admin pages", async ({ page }) => {
  await signIn(page, "alpha-editor");
  for (const name of ["Audit", "Members", "Admin"]) await expect(page.getByRole("link", { name })).toHaveCount(0);
  await page.getByRole("link", { name: "Keys" }).click();
  await expect(page.getByText("Your keys for Alpha.")).toBeVisible();
  await shot(page, "p9b-05-editor-keys");
  for (const path of ["/audit", "/admin", "/admin/teams", "/admin/users", "/admin/shared-providers"]) {
    await page.goto(path);
    await expect(page.getByText("You do not have access to this page")).toBeVisible();
  }
  await shot(page, "p9b-06-editor-refused");
});

test("a viewer can mint only read keys", async ({ page }) => {
  await signIn(page, "alpha-viewer");
  await page.getByRole("link", { name: "Keys" }).click();
  await expect(page.getByLabel("Scope").locator("option")).toHaveText(["Read"]);
  await page.goto("/admin/users");
  await expect(page.getByText("You do not have access to this page")).toBeVisible();
});

test("removing a member lists the keys that will be revoked, and revokes them", async ({ page }) => {
  const root = await admin();
  const username = unique("temp");
  const w = readWorld();
  await newUser(root, username, w.alpha.id, "editor");
  const theirs = await Client.signIn(username, w.password);
  const made = await theirs.call<{ key: string }>("POST", "/keys", { team: w.alpha.id, json: { name: `alpha-${username}`, scope: "read" } });
  expect(await keyStatus(made.key)).toBe(200);
  await theirs.dispose();
  await root.dispose();

  await signIn(page, "alpha-owner");
  await page.getByRole("link", { name: "Members" }).click();
  await page.getByRole("button", { name: `Remove ${username}` }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("will be revoked");
  await expect(dialog).toContainText(`alpha-${username}`);
  await shot(page, "p9b-07-remove-member-keys");
  await dialog.getByRole("button", { name: "Remove", exact: true }).click();
  await expect(page.getByLabel(`Role of ${username}`)).toHaveCount(0);
  expect(await keyStatus(made.key)).toBe(401);
});

test("disabling a user lists their keys in every team first", async ({ page }) => {
  const root = await admin();
  const username = unique("both");
  const w = readWorld();
  await newUser(root, username, w.alpha.id, "editor");
  await root.call("PUT", `/teams/${w.beta.id}/members/${username}`, { json: { role: "editor" } });
  const theirs = await Client.signIn(username, w.password);
  const a = await theirs.call<{ key: string }>("POST", "/keys", { team: w.alpha.id, json: { name: `alpha-${username}`, scope: "read" } });
  const b = await theirs.call<{ key: string }>("POST", "/keys", { team: w.beta.id, json: { name: `beta-${username}`, scope: "read" } });
  await theirs.dispose();
  await root.dispose();

  await signIn(page, "root");
  await page.getByRole("link", { name: "Admin" }).click();
  await page.getByRole("link", { name: "Users" }).click();
  await expect(page.getByRole("heading", { name: "Admin" })).toBeVisible();
  await shot(page, "p9b-08-admin-users");
  await page.getByRole("button", { name: `Disable ${username}` }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText(`alpha-${username}`);
  await expect(dialog).toContainText(`beta-${username}`);
  await shot(page, "p9b-09-disable-user-keys");
  await dialog.getByRole("button", { name: "Disable and revoke keys" }).click();
  await expect(page.locator("tr", { hasText: username })).toContainText("disabled");
  expect(await keyStatus(a.key)).toBe(401);
  expect(await keyStatus(b.key)).toBe(401);
});

test("an administrator creates and archives a team, then maps an identity provider group", async ({ page }) => {
  await signIn(page, "root");
  await page.goto("/admin/teams");
  const name = unique("Team");
  await page.getByLabel("Name", { exact: true }).fill(name);
  await page.getByRole("button", { name: "Create team" }).click();
  const row = page.locator("tr", { hasText: name });
  await expect(row).toContainText("active");
  await shot(page, "p9b-10-admin-teams");

  await row.getByRole("button", { name: `Edit ${name}` }).click();
  await page.getByLabel("Identity provider group").fill("eng-platform");
  await page.getByRole("dialog").getByRole("button", { name: "Save" }).click();
  await expect(row).toContainText("eng-platform");
  await shot(page, "p9b-11-team-idp-mapping");

  await row.getByRole("button", { name: `Archive ${name}` }).click();
  await shot(page, "p9b-12-team-archive-confirm");
  await page.getByRole("dialog").getByRole("button", { name: "Archive", exact: true }).click();
  await expect(row).toContainText("archived");
  await row.getByRole("button", { name: `Unarchive ${name}` }).click();
  await expect(row).toContainText("active");
});

test("a published shared embedder reaches an Alpha editor as a name only: no endpoint, no secret", async ({ page, browser }) => {
  const w = readWorld();
  const endpoint = "https://embed-shared.sentinel.test/v1";
  const secretEnv = "P9B_SENTINEL_KEY_ENV";
  const name = unique("managed-embed");
  let providerId: string | undefined;
  const context = await browser.newContext();
  try {
    await signIn(page, "root");
    await page.goto("/admin/shared-providers");
    await shot(page, "p9b-13-shared-list");
    await page.getByRole("link", { name: "Publish a provider" }).click();
    await page.locator("label.choice", { hasText: /^Embedder/ }).click();
    await page.locator("label.choice", { hasText: "openai_compatible" }).click();
    await page.getByLabel("Name *").fill(name);
    await page.getByLabel(/base_url/).fill(endpoint);
    await page.getByLabel(/^Model\b/).fill("sentinel-model");
    await page.getByLabel("Environment variable for api_key").fill(secretEnv);
    await shot(page, "p9b-14-publish-form");
    await page.getByRole("button", { name: "Create provider" }).click();
    await expect(page).toHaveURL(/\/admin\/shared-providers$/);
    const matrixRow = page.locator("tr", { hasText: name });
    await expect(matrixRow).toBeVisible();
    const alpha = matrixRow.getByRole("checkbox", { name: `Enable ${name} for Alpha` });
    await alpha.click();
    await expect(alpha).toBeChecked();
    await expect(matrixRow.getByRole("checkbox", { name: `Enable ${name} for Beta` })).not.toBeChecked();
    await shot(page, "p9b-15-enablement-matrix");

    const root = await admin();
    try {
      const published = await root.call<{ items: { id: string; name: string }[] }>("GET", "/shared-providers");
      providerId = published.items.find((p) => p.name === name)?.id;
    } finally {
      await root.dispose();
    }

    const editor = await context.newPage();
    const bodies: string[] = [];
    const reading: Promise<void>[] = [];
    editor.on("response", (res) => {
      if (!res.url().includes("/v1/") || !(res.headers()["content-type"] ?? "").includes("json")) return;
      const label = `${res.request().method()} ${new URL(res.url()).pathname}`;
      reading.push(res.text().then((text) => void bodies.push(`${label}\n${text}`), () => undefined));
    });
    await signIn(editor, "alpha-editor");
    await editor.goto("/providers");
    const link = editor.getByRole("link", { name });
    await expect(link).toBeVisible();
    await expect(editor.locator("tr", { hasText: name })).toContainText("Managed by your platform administrator");
    await shot(editor, "p9b-16-editor-shared-row");
    await link.click();
    await expect(editor.getByText("Managed by your platform administrator")).toBeVisible();
    await shot(editor, "p9b-17-editor-shared-detail");

    await editor.goto("/");
    await editor.getByRole("link", { name: w.alpha.corpus }).click();
    await editor.getByRole("link", { name: "Pipelines" }).first().click();
    await editor.goto(editor.url().replace(/\/pipelines.*$/, "/pipelines/new?template=dense"));
    const graph = editor.getByRole("group", { name: "Pipeline steps" });
    await graph.getByRole("button", { name: /^embed\b/ }).click();
    const picker = editor.getByLabel("Embedder");
    await expect(picker.locator("option", { hasText: name })).toHaveCount(1);
    await picker.selectOption(name);
    await expect(picker).toHaveValue(name);
    await shot(editor, "p9b-18-editor-selects-shared-embedder");

    await Promise.all(reading);
    const dom = await editor.content();
    for (const secret of [endpoint, "embed-shared.sentinel", secretEnv]) expect(dom).not.toContain(secret);
    const leaked = bodies.filter((b) => b.includes("embed-shared.sentinel") || b.includes(secretEnv));
    expect(leaked, leaked.join("\n---\n")).toEqual([]);
    const seen = bodies.flatMap((b) => namedRecords(b.slice(b.indexOf("\n") + 1), name));
    expect(seen.length).toBeGreaterThan(0);
    for (const record of seen) {
      expect(Object.keys(record)).not.toContain("config");
      expect(Object.keys(record)).not.toContain("secrets");
    }
  } finally {
    await context.close();
    if (providerId) {
      const root = await admin();
      try {
        await root.call("DELETE", `/providers/${providerId}/teams/${w.alpha.id}`);
        await root.call("DELETE", `/providers/${providerId}`);
      } finally {
        await root.dispose();
      }
    }
  }
});
