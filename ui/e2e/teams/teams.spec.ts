// Teams in the web UI, against a real server seeded by global-setup.ts. Screenshots of each state are
// written to RAGCENTRE_TEAMS_SHOTS (default: a folder under the system temp directory).
import { expect, test, type Page } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Client, readWorld, redeem } from "./world";

const shots = process.env.RAGCENTRE_TEAMS_SHOTS ?? join(tmpdir(), "ragcentre-teams-shots");
mkdirSync(shots, { recursive: true });
const shot = (page: Page, name: string) => page.screenshot({ path: join(shots, `${name}.png`), fullPage: false });

const world = () => readWorld();

async function signIn(page: Page, username: string, path = "/login"): Promise<void> {
  await page.goto(path);
  await page.getByRole("textbox", { name: "Username", exact: true }).fill(username);
  await page.getByLabel("Password", { exact: true }).fill(world().password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
}

async function adminClient(): Promise<Client> {
  return Client.signIn("root", world().password);
}

/** A user with a password who belongs to the given team with the given role. */
async function createUser(admin: Client, username: string, teamId: string, role: string): Promise<string> {
  const made = await admin.call<{ user: { id: string }; setup_link: { token: string } }>("POST", "/users", {
    json: { username, display_name: `${username} person`, team_id: teamId, role },
  });
  await redeem(made.setup_link.token, world().password);
  return made.user.id;
}

const unique = (prefix: string) => `${prefix}-${Date.now().toString(36)}`;

test("a viewer sees no write controls and never the wizard", async ({ page }) => {
  await signIn(page, "alpha-viewer");
  await expect(page.getByRole("heading", { name: "Corpora", exact: true })).toBeVisible();
  await expect(page.getByText("alpha-handbook")).toBeVisible();
  await expect(page.getByLabel("Signed in as")).toContainText("Alpha");
  await expect(page.getByLabel("Signed in as")).toContainText(/viewer/i);
  await expect(page.getByRole("link", { name: "New corpus" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Members" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Admin" })).toHaveCount(0);
  await shot(page, "01-viewer-corpora");

  await page.goto("/?setup");
  await expect(page.getByRole("heading", { name: "Corpora", exact: true })).toBeVisible();
  await expect(page.getByText("Set up your first pipeline")).toHaveCount(0);

  await page.getByText("alpha-handbook").click();
  await page.getByRole("link", { name: /^Documents/ }).first().click();
  await expect(page.getByText("note.md").first()).toBeVisible();
  for (const name of [/upload/i, /add document/i, /delete/i, /reindex/i, /new /i]) {
    await expect(page.getByRole("main").getByRole("button", { name })).toHaveCount(0);
  }
  await shot(page, "02-viewer-documents");

  await page.goto("/members");
  await expect(page.getByRole("heading", { name: "Members", exact: true })).toHaveCount(0);
  await shot(page, "03-viewer-members-refused");
});

test("an editor can write but sees no provider or member controls", async ({ page }) => {
  await signIn(page, "alpha-editor");
  await expect(page.getByRole("link", { name: "New corpus" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Members" })).toHaveCount(0);
  await expect(page.getByText("Set up your first pipeline")).toHaveCount(0);
  await shot(page, "04-editor-corpora");
});

test("switching Alpha to Beta shows no Alpha rows at any moment", async ({ page }) => {
  await signIn(page, "dual");
  await page.getByRole("button", { name: /Alpha/ }).first().click(); // the team chooser, first sign-in
  await expect(page.getByText("alpha-handbook")).toBeVisible();
  await expect(page.getByLabel("Signed in as")).toContainText(/viewer/i);
  await shot(page, "05-dual-in-alpha");

  // Once armed, record every moment the DOM text mentions an Alpha-only name. It is armed just before the
  // switch is chosen, because until then Alpha's rows are rightly on screen.
  await page.evaluate(`(() => {
    const w = window;
    w.__alphaSeen = 0;
    w.__betaSeen = false;
    w.__armed = false;
    const check = () => {
      if (!w.__armed) return;
      const text = document.body.innerText;
      if (text.includes("alpha-handbook")) w.__alphaSeen += 1;
      if (text.includes("beta-runbook")) w.__betaSeen = true;
    };
    new MutationObserver(check).observe(document.body, { subtree: true, childList: true, characterData: true });
  })()`);
  await page.getByRole("button", { name: /Switch team/ }).click();
  await shot(page, "06-team-switcher-open");
  await page.evaluate(`window.__armed = true`);
  await page.getByRole("menuitemradio", { name: /Beta/ }).click();
  await expect(page.getByText("beta-runbook")).toBeVisible();
  await expect(page.getByLabel("Signed in as")).toContainText(/editor/i);
  await expect(page.getByRole("link", { name: "New corpus" })).toBeVisible();
  await page.waitForTimeout(500);
  const seen = (await page.evaluate(`({ alpha: window.__alphaSeen, beta: window.__betaSeen })`)) as { alpha: number; beta: boolean };
  expect(seen.beta).toBe(true);
  expect(seen.alpha).toBe(0);
  await shot(page, "07-dual-in-beta");

  // Back to Alpha: the role follows the team, and Beta's rows are gone.
  await page.getByRole("button", { name: /Switch team/ }).click();
  await page.getByRole("menuitemradio", { name: /Alpha/ }).click();
  await expect(page.getByText("alpha-handbook")).toBeVisible();
  await expect(page.getByText("beta-runbook")).toHaveCount(0);
  await expect(page.getByRole("link", { name: "New corpus" })).toHaveCount(0);
});

test("a removed member lands on access-pending on the next navigation", async ({ page }) => {
  const admin = await adminClient();
  const name = unique("gone");
  try {
    await createUser(admin, name, world().alpha.id, "viewer");
    await signIn(page, name);
    await expect(page.getByText("alpha-handbook")).toBeVisible();
    await admin.call("DELETE", `/teams/${world().alpha.id}/members/${name}`);
    await page.getByRole("link", { name: "Providers" }).click();
    await expect(page.getByRole("heading", { name: "Waiting for access" })).toBeVisible();
    await expect(page.getByText("alpha-handbook")).toHaveCount(0);
    await shot(page, "08-access-pending");
  } finally {
    await admin.dispose();
  }
});

test("an owner adds and removes a member by username", async ({ page }) => {
  await signIn(page, "alpha-owner");
  await page.getByRole("link", { name: "Members" }).click();
  await expect(page.getByRole("heading", { name: "Members", exact: true })).toBeVisible();
  await expect(page.getByText("alpha-viewer").first()).toBeVisible();
  await shot(page, "09-members");

  const username = page.getByRole("textbox", { name: "Username", exact: true });
  await username.fill("ne");
  await expect(page.getByText("Type at least 3 characters.")).toBeVisible();
  await username.fill("newc");
  const row = page.locator(".member-candidates li", { hasText: "newcomer" });
  await expect(row).toBeVisible();
  await expect(row).toContainText("Nia Newcomer");
  await shot(page, "10-members-candidate");
  await row.getByRole("button", { name: /^Add as/ }).click();
  await expect(page.getByLabel("Role of newcomer")).toBeVisible();
  await shot(page, "11-members-added");

  await page.getByRole("button", { name: "Remove newcomer" }).click();
  await shot(page, "12-members-remove-confirm");
  await page.getByRole("dialog").getByRole("button", { name: "Remove", exact: true }).click();
  await expect(page.getByLabel("Role of newcomer")).toHaveCount(0);
});

test("the last owner cannot be removed and the error says why", async ({ page }) => {
  await signIn(page, "alpha-owner");
  await page.getByRole("link", { name: "Members" }).click();
  await expect(page.getByRole("heading", { name: "Members", exact: true })).toBeVisible();
  await page.getByLabel("Role of alpha-owner").selectOption("viewer");
  await expect(page.getByText(/at least one owner/i).first()).toBeVisible();
  await shot(page, "13-last-owner-error");
});

test("the join page redeems a link end to end", async ({ page }) => {
  const admin = await adminClient();
  const name = unique("joiner");
  try {
    const made = await admin.call<{ setup_link: { token: string } }>("POST", "/users", {
      json: { username: name, display_name: "Jo Iner", team_id: world().alpha.id, role: "editor" },
    });
    await page.goto(`/join/${made.setup_link.token}`);
    await expect(page.getByRole("heading", { name: "Choose your password" })).toBeVisible();
    await expect(page.getByText(name)).toBeVisible();
    await expect(page.getByText("Alpha").first()).toBeVisible();
    await shot(page, "14-join");
    await page.getByLabel("Password", { exact: true }).fill(world().password);
    await page.getByLabel("Confirm password", { exact: true }).fill(world().password);
    await page.getByRole("button", { name: "Set password and sign in" }).click();
    await expect(page.getByText("alpha-handbook")).toBeVisible();
    await expect(page.getByLabel("Signed in as")).toContainText(/editor/i);
    await shot(page, "15-join-signed-in");

    // The link is spent: a second visit gets the generic failure copy.
    await page.context().clearCookies();
    await page.goto(`/join/${made.setup_link.token}`);
    await expect(page.getByRole("heading", { name: "This link can't be used" })).toBeVisible();
    await shot(page, "16-join-used");
  } finally {
    await admin.dispose();
  }
});

test("an unknown join link gets the generic failure copy", async ({ page }) => {
  await page.goto("/join/not-a-real-token");
  await expect(page.getByRole("heading", { name: "This link can't be used" })).toBeVisible();
});

test("disabling a user through the API ends their session: they get the sign-in form, and a wrong password stays generic", async ({ page }) => {
  const admin = await adminClient();
  const name = unique("off");
  try {
    const id = await createUser(admin, name, world().alpha.id, "viewer");
    await signIn(page, name);
    await expect(page.getByText("alpha-handbook")).toBeVisible();
    await admin.call("PATCH", `/users/${id}`, { json: { status: "disabled" } });
    await page.getByRole("link", { name: "Providers" }).click();
    await expect(page.getByRole("heading", { name: "Sign in", exact: true })).toBeVisible();
    await expect(page.getByRole("heading", { name: "This account is disabled" })).toHaveCount(0);
    await shot(page, "17-disabled-by-api-signs-in-again");

    await page.getByRole("textbox", { name: "Username", exact: true }).fill(name);
    await page.getByLabel("Password", { exact: true }).fill(world().password);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await expect(page.getByRole("alert")).toBeVisible();
    await expect(page.getByRole("heading", { name: "This account is disabled" })).toHaveCount(0);
    await shot(page, "18-login-failed-generic");
  } finally {
    await admin.dispose();
  }
});

test("a known session whose user was switched off shows the account-disabled screen", async ({ page }) => {
  // The API's own disable deletes the sessions, so the server answers user_disabled only for a session that
  // outlived the change. Flip the status in the database alone to reach that state.
  const admin = await adminClient();
  const name = unique("held");
  try {
    await createUser(admin, name, world().alpha.id, "viewer");
    await signIn(page, name);
    await expect(page.getByText("alpha-handbook")).toBeVisible();
    execFileSync("sqlite3", [join(process.env.RAGCENTRE_TEAMS_DATA_DIR!, "ragcentre.db"), `.timeout 5000`, `UPDATE users SET status = 'disabled' WHERE username = '${name}'`]);
    await page.getByRole("link", { name: "Providers" }).click();
    await expect(page.getByRole("heading", { name: "This account is disabled" })).toBeVisible();
    await shot(page, "19-account-disabled");
    await page.getByRole("button", { name: "Sign out" }).click();
    await expect(page.getByRole("heading", { name: "Sign in", exact: true })).toBeVisible();
    await expect(page.getByRole("heading", { name: "This account is disabled" })).toHaveCount(0);
  } finally {
    await admin.dispose();
  }
});

test("an idle session returns to the same page and query with a notice", async ({ page }) => {
  await signIn(page, "alpha-editor");
  await expect(page.getByText("alpha-handbook")).toBeVisible();
  await page.goto("/providers?filter=expiry#top");
  await expect(page.getByRole("heading", { name: "Providers", exact: true })).toBeVisible();
  await page.close(); // nothing may keep the session alive while it idles

  const idle = Number(process.env.RAGCENTRE_TEAMS_IDLE ?? 40);
  const context = page.context();
  await new Promise((r) => setTimeout(r, (idle + 8) * 1000));
  const again = await context.newPage();
  await again.goto("/providers?filter=expiry#top");
  await expect(again.getByRole("heading", { name: "Sign in", exact: true })).toBeVisible();
  await expect(again.getByText(/Your session ended/)).toBeVisible();
  await shot(again, "20-session-ended");
  await again.getByRole("textbox", { name: "Username", exact: true }).fill("alpha-editor");
  await again.getByLabel("Password", { exact: true }).fill(world().password);
  await again.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(again).toHaveURL(/\/providers\?filter=expiry#top$/);
  await expect(again.getByRole("heading", { name: "Providers", exact: true })).toBeVisible();
});

test("an archived team shows the archived screen and the way out", async ({ page }) => {
  const admin = await adminClient();
  const w = world();
  try {
    await signIn(page, "dual");
    await page.getByRole("button", { name: /Beta/ }).first().click();
    await expect(page.getByText("beta-runbook")).toBeVisible();
    await admin.call("PATCH", `/teams/${w.beta.id}`, { json: { status: "archived" } });
    try {
      await page.reload();
      await expect(page.getByRole("heading", { name: /Beta is archived/ })).toBeVisible();
      await shot(page, "21-archived-team");
    } finally {
      await admin.call("PATCH", `/teams/${w.beta.id}`, { json: { status: "active" } });
    }
  } finally {
    await admin.dispose();
  }
});

test("a person with no team sees the waiting screen, and the platform admin chooses among every team", async ({ page, browser }) => {
  await signIn(page, "newcomer");
  await expect(page.getByRole("heading", { name: "Waiting for access" })).toBeVisible();
  await shot(page, "22-newcomer-waiting");

  const ctx = await browser.newContext();
  const admin = await ctx.newPage();
  await signIn(admin, "root");
  await expect(admin.getByRole("heading", { name: "Choose a team" })).toBeVisible();
  await expect(admin.getByRole("button", { name: /Alpha/ })).toBeVisible();
  await expect(admin.getByRole("button", { name: /Beta/ })).toBeVisible();
  await shot(admin, "23-admin-choose-team");
  await admin.getByRole("button", { name: /Beta/ }).click();
  await expect(admin.getByLabel("Signed in as")).toContainText("Platform admin");
  await expect(admin.getByText("beta-runbook")).toBeVisible();
  await expect(admin.getByRole("link", { name: "Members" })).toBeVisible();
  await expect(admin.getByRole("link", { name: "Admin" })).toBeVisible();
  await shot(admin, "24-platform-admin");
  await ctx.close();
});
