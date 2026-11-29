import "@testing-library/jest-dom/vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import type { ApiKey, PublishedProvider, SharedProvider, User } from "../../api/types";
import { DEV_ACCOUNT, signInAs } from "../../mocks/scenarios";
import { MOCK_TEAM_ID, type MockState } from "../../mocks/store";
import { renderApp, server } from "../../test/render";

const as = (username: string) => (state: MockState) => {
  const user = signInAs(state, username);
  window.sessionStorage.setItem(`ragcentre.team.${user.id}`, MOCK_TEAM_ID);
};
const admin = as(DEV_ACCOUNT.username);
const page = <T,>(items: T[]) => HttpResponse.json({ items, next_cursor: null });

const key = (over: Partial<ApiKey> = {}): ApiKey => ({
  id: "k1", name: "support-ci", scope: "full", team_id: MOCK_TEAM_ID, team_name: "Support", team_slug: "support",
  created_by_user_id: "u1", creator_username: "support-editor", expires_at: "2027-02-01T00:00:00Z", created_at: "2026-11-01T00:00:00Z", last_used_at: null, ...over,
});

const published = (over: Partial<PublishedProvider> = {}): PublishedProvider => ({
  id: "p1", name: "managed-embed", kind: "embedder", type: "openai_compatible", config: { base_url: "https://embed.internal" }, secrets: {},
  fingerprint: "f", created_at: "2026-11-01T00:00:00Z", usage: { corpora: 0, pipelines: 0 }, enabled_team_ids: [], ...over,
} as unknown as PublishedProvider);

describe("keys", () => {
  it("shows team, scope, creator and expiry, and revokes after confirming", async () => {
    const user = userEvent.setup();
    const revoked: string[] = [];
    server.use(
      http.get("/v1/keys", () => page([key()])),
      http.delete("/v1/keys/:id", ({ params }) => { revoked.push(String(params.id)); return new HttpResponse(null, { status: 204 }); }),
    );
    renderApp("/keys", "teams", as("support-owner"));
    const row = (await screen.findByText("support-ci")).closest("tr")!;
    expect(within(row).getByText("support")).toBeInTheDocument();
    expect(within(row).getByText("Full")).toBeInTheDocument();
    expect(within(row).getByText("support-editor")).toBeInTheDocument();
    await user.click(within(row).getByRole("button", { name: "Revoke support-ci" }));
    await user.click(await screen.findByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(revoked).toEqual(["k1"]));
  });

  it("offers a viewer read keys only", async () => {
    server.use(http.get("/v1/keys", () => page([])));
    renderApp("/keys", "teams", as("support-viewer"));
    const scope = await screen.findByLabelText("Scope");
    expect(within(scope).getAllByRole("option").map((o) => o.textContent)).toEqual(["Read"]);
  });

  it("lists the keys a member removal will revoke", async () => {
    const user = userEvent.setup();
    server.use(http.get("/v1/keys", () => page([key(), key({ id: "k2", name: "support-bot", creator_username: "someone-else" })])));
    renderApp("/members", "teams", as("support-owner"));
    await user.click(await screen.findByRole("button", { name: "Remove support-editor" }));
    expect(await screen.findByText("support-ci", { exact: false })).toBeInTheDocument();
    expect(screen.queryByText("support-bot", { exact: false })).not.toBeInTheDocument();
  });
});

describe("who sees administration", () => {
  it.each(["support-viewer", "support-editor"])("hides audit, members and admin from %s and refuses the pages", async (name) => {
    renderApp("/audit", "teams", as(name));
    expect(await screen.findByText("You do not have access to this page")).toBeInTheDocument();
    for (const label of ["Audit", "Members", "Admin"]) expect(screen.queryByRole("link", { name: label })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Keys" })).toBeInTheDocument();
  });

  it.each(["/admin/teams", "/admin/users", "/admin/shared-providers", "/admin/shared-providers/new"])("refuses %s to an owner", async (path) => {
    renderApp(path, "teams", as("support-owner"));
    expect(await screen.findByText("You do not have access to this page")).toBeInTheDocument();
  });

  it("gives an owner the audit page", async () => {
    server.use(http.get("/v1/teams/:id/audit", () => page([{ id: 1, at: "2026-11-02T00:00:00Z", actor_kind: "session", actor_id: "abcdef012345", team_id: MOCK_TEAM_ID, action: "key.create", target_type: "key", target_id: "k1", outcome: "ok", key_creator_user_id: null, key_scope: null }])));
    renderApp("/audit", "teams", as("support-owner"));
    expect(await screen.findByText("key.create")).toBeInTheDocument();
  });
});

describe("platform administration", () => {
  it("publishes through the matrix: enabling a team sends one PUT and shows the admin view", async () => {
    const user = userEvent.setup();
    const calls: string[] = [];
    let enabled: string[] = [];
    server.use(
      http.get("/v1/shared-providers", () => page([published({ enabled_team_ids: enabled })])),
      http.put("/v1/providers/:id/teams/:team", ({ params }) => { calls.push(`PUT ${params.id} ${params.team}`); enabled = [String(params.team)]; return new HttpResponse(null, { status: 204 }); }),
    );
    renderApp("/admin/shared-providers", "teams", admin);
    const box = await screen.findByRole("checkbox", { name: "Enable managed-embed for Support" });
    expect(screen.getByRole("checkbox", { name: "Enable managed-embed for Legal" })).not.toBeChecked();
    await user.click(box);
    await waitFor(() => expect(calls).toEqual([`PUT p1 ${MOCK_TEAM_ID}`]));
    await waitFor(() => expect(screen.getByRole("checkbox", { name: "Enable managed-embed for Support" })).toBeChecked());
  });

  it("archives a team after a confirmation", async () => {
    const user = userEvent.setup();
    const patches: unknown[] = [];
    server.use(http.patch("/v1/teams/:id", async ({ request }) => { patches.push(await request.json()); return HttpResponse.json({}); }));
    renderApp("/admin/teams", "teams", admin);
    await user.click(await screen.findByRole("button", { name: "Archive Legal" }));
    expect(screen.getByText(/Nobody can open Legal/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Archive" }));
    await waitFor(() => expect(patches).toEqual([{ status: "archived" }]));
  });

  it("lists the keys disabling a user revokes, in every team", async () => {
    const user = userEvent.setup();
    const target: User = { id: "u9", username: "dana", display_name: "", status: "active", is_platform_admin: false, created_at: "2026-11-01T00:00:00Z", memberships: [], setup_pending: false };
    server.use(
      http.get("/v1/users", () => page([target])),
      http.get("/v1/users/u9/keys", () => page([key({ name: "support-ci", creator_username: "dana" }), key({ id: "k3", name: "legal-etl", team_name: "Legal", team_slug: "legal" })])),
    );
    renderApp("/admin/users", "teams", admin);
    await user.click(await screen.findByRole("button", { name: "Disable dana" }));
    expect(await screen.findByText("support-ci", { exact: false })).toBeInTheDocument();
    expect(screen.getByText("legal-etl", { exact: false })).toBeInTheDocument();
  });
});

describe("shared providers for a team", () => {
  const summary: SharedProvider = { id: "s1", name: "managed-embed", kind: "embedder", type: "openai_compatible", model: "m", shared: true, dimensions: 8, capabilities: null, options_schema: null };

  it("renders only the redacted summary and never asks for secrets or configuration", async () => {
    const seen: string[] = [];
    server.events.on("request:start", ({ request }) => { seen.push(`${request.method} ${new URL(request.url).pathname}`); });
    server.use(http.get("/v1/providers", () => page([summary])), http.get("/v1/providers/s1", () => HttpResponse.json(summary)));
    renderApp("/providers/s1", "teams", as("support-editor"));
    expect(await screen.findByText("Managed by your platform administrator")).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/https?:\/\/|base_url|api_key/);
    expect(seen.filter((r) => /secrets|shared-providers|\/teams\//.test(r) && !/\/teams$/.test(r))).toEqual([]);
    server.events.removeAllListeners();
  });
});
