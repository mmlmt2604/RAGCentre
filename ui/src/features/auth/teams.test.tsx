import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { setLatency } from "../../mocks/handlers";
import { DEV_ACCOUNT, signInAs, TEAM_B_ID } from "../../mocks/scenarios";
import { MOCK_TEAM_ID, type MockState } from "../../mocks/store";
import { renderApp } from "../../test/render";

/** Sign in as `username`, optionally with a team already chosen in this tab. */
const as = (username: string, team?: string) => (state: MockState) => {
  const user = signInAs(state, username);
  if (team) window.sessionStorage.setItem(`ragcentre.team.${user.id}`, team);
};

const docsOf = (name: string) => (state: MockState) => `/corpora/${state.corpora.find((c) => c.name === name)!.id}/documents`;

/** Records whether `text` was ever in the page from now until `stop()`, whatever the page did in between. */
function watchFor(text: string) {
  const seen = { leaked: false };
  const check = () => {
    if (document.body.textContent?.includes(text)) seen.leaked = true;
  };
  const observer = new MutationObserver(check);
  observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  return { seen, stop: () => observer.disconnect() };
}

const footer = () => screen.getByRole("contentinfo");
const switchTo = async (user: ReturnType<typeof userEvent.setup>, team: string) => {
  await user.click(await screen.findByRole("button", { name: /Switch team/ }));
  return () => user.click(screen.getByRole("menuitemradio", { name: team }));
};

afterEach(() => setLatency(0, 0));

describe("team switching", () => {
  it("empties the caches and shows none of the old team's rows at any moment", async () => {
    const user = userEvent.setup();
    const { queryClient } = renderApp("/", "teams", as("dual"));
    await user.click(await screen.findByRole("button", { name: /Support/ }));
    expect(await screen.findByRole("link", { name: "support-handbook" })).toBeInTheDocument();

    const pick = await switchTo(user, "Legal");
    const watch = watchFor("support-handbook");
    await pick();
    expect(await screen.findByRole("link", { name: "legal-contracts" })).toBeInTheDocument();
    watch.stop();

    expect(watch.seen.leaked).toBe(false);
    const scoped = queryClient.getQueryCache().getAll().filter((q) => !["auth", "health"].includes(String(q.queryKey[0])));
    expect(scoped.length).toBeGreaterThan(0);
    for (const q of scoped) expect(String(q.queryKey.at(-1))).toMatch(new RegExp(`/${TEAM_B_ID}$`));
    expect(within(footer()).getByText(/dual · Legal · Editor/)).toBeInTheDocument();
  });

  it("discards the old team's answer when it arrives after the switch", async () => {
    const user = userEvent.setup();
    setLatency(150, 150);
    renderApp("/", "teams", as("dual", MOCK_TEAM_ID));
    const watch = watchFor("support-handbook");
    const pick = await switchTo(user, "Legal");
    await pick();
    expect(await screen.findByRole("link", { name: "legal-contracts" })).toBeInTheDocument();
    await act(() => new Promise((r) => setTimeout(r, 400)));
    watch.stop();
    expect(watch.seen.leaked).toBe(false);
    expect(screen.queryByRole("link", { name: "support-handbook" })).not.toBeInTheDocument();
  });

  it("opens a deep link into another team on that team, with its controls and a notice", async () => {
    renderApp(docsOf("legal-contracts"), "teams", as("dual", MOCK_TEAM_ID));
    expect(await screen.findByRole("heading", { name: "Documents" })).toBeInTheDocument();
    expect(await screen.findByText(/legal-contracts belongs to Legal, so you are now working in Legal/)).toBeInTheDocument();
    expect(within(footer()).getByText(/dual · Legal · Editor/)).toBeInTheDocument();
    // An editor in Legal uploads; a viewer in Support, where the tab started, could not.
    expect(screen.getByRole("button", { name: "Upload files" })).toBeInTheDocument();
  });

  it("asks which team to work in when a person is in several and has not chosen", async () => {
    renderApp("/", "teams", as("dual"));
    expect(await screen.findByRole("heading", { name: "Choose a team" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "support-handbook" })).not.toBeInTheDocument();
  });
});

describe("role-aware controls", () => {
  it("gives a viewer no write controls and never the first-run wizard", async () => {
    renderApp("/", "teams", (s) => {
      as("support-viewer")(s);
      s.corpora = s.corpora.filter((c) => c.team_id !== MOCK_TEAM_ID);
    });
    expect(await screen.findByText(/creates corpora/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /New corpus/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Guided setup/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Members" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Admin" })).not.toBeInTheDocument();
  });

  it("shows a viewer the documents without upload, replace, edit or delete", async () => {
    renderApp(docsOf("support-handbook"), "teams", as("support-viewer"));
    await waitFor(() => expect(screen.getAllByRole("row").length).toBeGreaterThan(3));
    expect(screen.queryByRole("button", { name: "Upload files" })).not.toBeInTheDocument();
    expect(screen.queryAllByRole("button", { name: /^(Delete|Replace the file|Edit metadata)/ })).toHaveLength(0);
  });

  it("gives an editor corpus controls but no provider or member controls", async () => {
    const user = userEvent.setup();
    const { router } = renderApp(docsOf("support-handbook"), "teams", as("support-editor"));
    expect(await screen.findByRole("button", { name: "Upload files" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Members" })).not.toBeInTheDocument();
    await act(() => router.navigate("/providers"));
    expect(await screen.findByRole("heading", { name: "Providers" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /New provider/ })).not.toBeInTheDocument();
    await act(() => router.navigate("/members"));
    expect(await screen.findByRole("heading", { name: "You do not have access to this page" })).toBeInTheDocument();
    expect(user).toBeDefined();
  });

  it("gives an owner provider and member controls, and the wizard on an empty team", async () => {
    renderApp("/", "teams", (s) => {
      as("support-owner")(s);
      s.corpora = s.corpora.filter((c) => c.team_id !== MOCK_TEAM_ID);
    });
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Members" })).toBeInTheDocument();
  });
});

describe("session and account states", () => {
  it("sends an ended session to sign in with a notice and back to the same page and query", async () => {
    const user = userEvent.setup();
    const { state, router } = renderApp("/", "teams", as("support-editor"));
    await screen.findByRole("link", { name: "support-handbook" });

    state.sessionProblem = "expired";
    await act(() => router.navigate("/providers?kind=embedder"));
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(screen.getByText(/Your session ended/)).toBeInTheDocument();

    await user.type(screen.getByLabelText("Username"), "support-editor");
    await user.type(screen.getByLabelText("Password"), DEV_ACCOUNT.password);
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("heading", { name: "Providers" })).toBeInTheDocument();
    expect(router.state.location.pathname + router.state.location.search).toBe("/providers?kind=embedder");
  });

  it("tells a signed-in person their account was disabled, and tells the login form nothing", async () => {
    const { state, router } = renderApp("/", "teams", as("support-editor"));
    await screen.findByRole("link", { name: "support-handbook" });
    state.sessionProblem = "disabled";
    await act(() => router.navigate("/providers"));
    expect(await screen.findByRole("heading", { name: "This account is disabled" })).toBeInTheDocument();
  });

  it("answers a disabled account on the login form like a wrong password", async () => {
    const user = userEvent.setup();
    renderApp("/login", "teams", (s) => {
      s.users.find((u) => u.username === "support-editor")!.status = "disabled";
    });
    await user.type(await screen.findByLabelText("Username"), "support-editor");
    await user.type(screen.getByLabelText("Password"), DEV_ACCOUNT.password);
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("Wrong username or password.")).toBeInTheDocument();
    expect(screen.queryByText(/disabled/i)).not.toBeInTheDocument();
  });

  it("lands a removed member on access-pending on the next navigation", async () => {
    const { state, router } = renderApp("/", "teams", as("support-editor"));
    await screen.findByRole("link", { name: "support-handbook" });
    const editor = state.users.find((u) => u.username === "support-editor")!;
    state.memberships = state.memberships.filter((m) => m.user_id !== editor.id);
    await act(() => router.navigate("/providers"));
    expect(await screen.findByRole("heading", { name: "Waiting for access" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "support-handbook" })).not.toBeInTheDocument();
  });

  it("shows an archived team as archived, with the person's other teams to choose from", async () => {
    const user = userEvent.setup();
    const { state, router } = renderApp("/", "teams", as("dual", MOCK_TEAM_ID));
    await screen.findByRole("link", { name: "support-handbook" });
    state.teams.find((t) => t.id === MOCK_TEAM_ID)!.status = "archived";
    await act(() => router.navigate("/providers"));
    expect(await screen.findByRole("heading", { name: "Support is archived" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Legal" }));
    expect(await screen.findByRole("heading", { name: "Providers" })).toBeInTheDocument();
    expect(within(footer()).getByText(/dual · Legal · Editor/)).toBeInTheDocument();
  });
});

describe("join page", () => {
  const link = (state: "valid" | "expired" | "used") => (s: MockState) => {
    s.setupLinks.push({ token: "the-link", username: "newcomer", team_id: MOCK_TEAM_ID, role: "editor", state });
  };

  it("sets a password with a link and signs in to the team it names", async () => {
    const user = userEvent.setup();
    renderApp("/join/the-link", "teams", link("valid"));
    expect(await screen.findByRole("heading", { name: "Choose your password" })).toBeInTheDocument();
    expect(screen.getByText(/joining/)).toHaveTextContent("Support as editor");
    expect(screen.getByText("newcomer")).toBeInTheDocument();

    await user.type(screen.getByLabelText("Password"), "a-long-enough-password");
    await user.type(screen.getByLabelText("Confirm password"), "a-long-enough-password");
    await user.click(screen.getByRole("button", { name: "Set password and sign in" }));
    expect(await screen.findByRole("link", { name: "support-handbook" })).toBeInTheDocument();
    expect(within(footer()).getByText(/newcomer · Support · Editor/)).toBeInTheDocument();
  });

  it("says an expired link expired", async () => {
    renderApp("/join/the-link", "teams", link("expired"));
    expect(await screen.findByRole("heading", { name: "This link has expired" })).toBeInTheDocument();
  });

  it("answers an unknown link with generic copy that says nothing about why", async () => {
    renderApp("/join/not-a-link", "teams");
    expect(await screen.findByRole("heading", { name: "This link can't be used" })).toBeInTheDocument();
    expect(screen.queryByText(/expired/i)).not.toBeInTheDocument();
  });
});

describe("members page", () => {
  it("lets an owner add a person by username search, then remove them", async () => {
    const user = userEvent.setup();
    renderApp("/members", "teams", as("support-owner"));
    expect(await screen.findByRole("heading", { name: "Members" })).toBeInTheDocument();
    expect(await screen.findByText("support-editor")).toBeInTheDocument();

    await user.type(screen.getByLabelText("Username"), "ne");
    expect(screen.getByText("Type at least 3 characters.")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Username"), "w");
    await user.click(await screen.findByRole("button", { name: "Add as viewer" }));
    expect(await screen.findByLabelText("Role of newcomer")).toHaveValue("viewer");

    await user.click(screen.getByRole("button", { name: "Remove newcomer" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(screen.queryByLabelText("Role of newcomer")).not.toBeInTheDocument());
  });

  it("says plainly that a team cannot lose its last owner", async () => {
    const user = userEvent.setup();
    renderApp("/members", "teams", as("support-owner"));
    await user.selectOptions(await screen.findByLabelText("Role of support-owner"), "editor");
    expect(await screen.findByText(/at least one owner/)).toBeInTheDocument();
  });
});
