// Single sign-on against the real server and a mock OpenID Connect provider (ragcentre.testing.mock_idp: it speaks
// the protocol and signs RS256 tokens, but it is not Dex or Keycloak). The provider approves at once as whichever
// person the test last named; the browser, the cookies and the callback are the real ones.
import { expect, request, test, type Browser, type Page } from "@playwright/test";
import { mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Client, origin, readWorld } from "./world";

const idpOrigin = `http://127.0.0.1:${process.env.RAGCENTRE_TEAMS_IDP_PORT ?? 8722}`;
const shots = process.env.RAGCENTRE_TEAMS_SHOTS ?? join(tmpdir(), "ragcentre-teams-shots");
mkdirSync(shots, { recursive: true });
const shot = (page: Page, name: string) => page.screenshot({ path: join(shots, `${name}.png`), fullPage: false });

async function idp(path: string, data?: unknown): Promise<void> {
  const ctx = await request.newContext({ baseURL: idpOrigin });
  const res = await ctx.post(path, { data });
  await ctx.dispose();
  if (res.status() !== 204) throw new Error(`idp ${path}: ${res.status()}`);
}

const person = (sub: string, groups?: string[]) =>
  idp("/_test/user", { sub, preferred_username: sub, name: "Eddie Idp", ...(groups ? { groups } : {}) });

async function freshPage(browser: Browser): Promise<Page> {
  return (await browser.newContext()).newPage();
}

interface MemberRow { username: string; role: string; sources: string[] }
const membersOf = async (admin: Client, team: string): Promise<MemberRow[]> =>
  (await admin.call<{ items: MemberRow[] }>("GET", `/teams/${team}/members`, { team })).items;

test.describe.configure({ mode: "serial" });

let admin: Client;
let teamA: string;
const GROUP = "team-a-editors";
const USER = "sso-eddie";

test.beforeAll(async () => {
  admin = await Client.signIn("root", readWorld().password);
  const team = await admin.call<{ id: string }>("POST", "/teams", { json: { name: `SSO Team ${Date.now().toString(36)}` } });
  teamA = team.id;
  await admin.call("PATCH", `/teams/${teamA}`, { json: { external_group: GROUP, external_default_role: "editor" } });
});
test.afterAll(async () => admin.dispose());

test("the sign-in page offers single sign-on and keeps the password form", async ({ page }) => {
  await page.goto("/login");
  await expect(page.getByRole("button", { name: "Sign in with single sign-on" })).toBeVisible();
  await expect(page.getByLabel("Password", { exact: true })).toBeVisible();
  await shot(page, "sso-signin-page");
});

test("a person in the group signs in and holds an idp membership; leaving the group removes it, a manual one stays", async ({ browser }) => {
  await person(USER, [GROUP]);
  const page = await freshPage(browser);
  await page.goto("/login");
  await page.getByRole("button", { name: "Sign in with single sign-on" }).click();
  await expect(page.getByRole("link", { name: "Keys" })).toBeVisible();
  expect(new URL(page.url()).pathname).not.toBe("/login");
  await shot(page, "sso-callback-landing");
  const me = await page.request.get("/v1/auth/me");
  expect(((await me.json()) as { username: string }).username).toBe(USER);

  const rows = await membersOf(admin, teamA);
  expect(rows.find((m) => m.username === USER)).toMatchObject({ role: "editor", sources: ["idp"] });

  const beta = readWorld().beta.id;
  await admin.call("PUT", `/teams/${beta}/members/${USER}`, { team: beta, json: { role: "viewer" } });

  await person(USER, []);
  const again = await freshPage(browser);
  await again.goto("/login");
  await again.getByRole("button", { name: "Sign in with single sign-on" }).click();
  await expect(again.getByRole("link", { name: "Keys" })).toBeVisible();
  expect((await membersOf(admin, teamA)).some((m) => m.username === USER)).toBe(false);
  expect((await membersOf(admin, beta)).find((m) => m.username === USER)).toMatchObject({ role: "viewer", sources: ["local"] });
  await admin.call("DELETE", `/teams/${beta}/members/${USER}`, { team: beta });
});

test("a tampered ID token is refused and the page says only that sign-in did not work", async ({ browser }) => {
  await person("sso-mallory", [GROUP]);
  await idp("/_test/tamper");
  const page = await freshPage(browser);
  await page.goto("/login");
  await page.getByRole("button", { name: "Sign in with single sign-on" }).click();
  await expect(page).toHaveURL(/\/login\?sso=failed$/);
  const alert = page.getByRole("alert");
  await expect(alert).toContainText("Single sign-on did not work.");
  expect(await alert.innerText()).not.toMatch(/signature|token|nonce|issuer|audience/i);
  await shot(page, "sso-failure");
  expect((await page.request.get("/v1/auth/me")).status()).toBe(401);
  expect((await membersOf(admin, teamA)).some((m) => m.username === "sso-mallory")).toBe(false);
});

test("the whole flow works from a plain HTTP client, and a callback cannot be replayed", async () => {
  await person("sso-http", [GROUP]);
  const client = await request.newContext({ baseURL: origin, maxRedirects: 0 });
  const provider = await request.newContext({ maxRedirects: 0 });
  const start = await client.get("/v1/auth/oidc/start");
  expect(start.status()).toBe(302);
  const authorized = await provider.get(start.headers()["location"]!);
  expect(authorized.status()).toBe(302);
  const callbackUrl = new URL(authorized.headers()["location"]!);
  const landed = await client.get(`${callbackUrl.pathname}${callbackUrl.search}`);
  expect(landed.status()).toBe(302);
  expect(landed.headers()["location"]).toBe("/");
  expect(landed.headers()["set-cookie"]).toContain("ragcentre_session=");
  expect(((await (await client.get("/v1/auth/me")).json()) as { username: string }).username).toBe("sso-http");

  const stranger = await request.newContext({ baseURL: origin, maxRedirects: 0 });
  const replay = await stranger.get(`${callbackUrl.pathname}${callbackUrl.search}`);
  expect(replay.headers()["location"]).toBe("/login?sso=failed");
  expect((await stranger.get("/v1/auth/me")).status()).toBe(401);
  await Promise.all([client.dispose(), provider.dispose(), stranger.dispose()]);
});
