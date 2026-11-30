import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAccounts, DEV_ACCOUNT, signInAs } from "../../mocks/scenarios";
import { renderApp } from "../../test/render";

describe("authentication", () => {
  it("rejects a wrong password and signs in with the right one", async () => {
    const user = userEvent.setup();
    renderApp("/", "auth");
    await screen.findByRole("heading", { name: "Sign in" });

    await user.type(screen.getByLabelText("Username"), DEV_ACCOUNT.username);
    await user.type(screen.getByLabelText("Password"), "wrong-password-here");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("Wrong username or password.")).toBeInTheDocument();

    await user.clear(screen.getByLabelText("Password"));
    await user.type(screen.getByLabelText("Password"), DEV_ACCOUNT.password);
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("link", { name: "support-docs" })).toBeInTheDocument();
  });

  it("creates the first account from first-run setup and signs straight in", async () => {
    const user = userEvent.setup();
    const { state } = renderApp("/setup", "empty", clearAccounts);
    await screen.findByRole("heading", { name: "Create your account" });

    await user.type(screen.getByLabelText("Username"), "alice");
    await user.type(screen.getByLabelText("Team name"), "Support");
    await user.type(screen.getByLabelText("Password"), "correct-horse-battery-staple");
    await user.type(screen.getByLabelText("Confirm password"), "correct-horse-battery-staple");
    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(await screen.findByRole("heading", { name: "Corpora" })).toBeInTheDocument();
    expect(state.users[0]?.username).toBe("alice");
    expect(state.sessionUserId).toBe(state.users[0]!.id);
  });

  it("sends a fresh visitor to first-run setup instead of the open app", async () => {
    renderApp("/", "empty", clearAccounts);
    await screen.findByRole("heading", { name: "Create your account" });
  });

  it("signs out and returns to the login screen", async () => {
    const user = userEvent.setup();
    renderApp("/account", "auth", (s) => signInAs(s, DEV_ACCOUNT.username));
    await screen.findByRole("heading", { name: "Account" });
    await user.click(screen.getByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
  });

  it("offers single sign-on only when an identity provider is set up", async () => {
    renderApp("/login", "auth");
    await screen.findByRole("heading", { name: "Sign in" });
    expect(screen.queryByRole("button", { name: /single sign-on/i })).not.toBeInTheDocument();
  });

  describe("with an identity provider", () => {
    afterEach(() => vi.unstubAllGlobals());

    it("sends the browser to the provider's start route, keeping the page it came for", async () => {
      const assign = vi.fn();
      vi.stubGlobal("location", { ...window.location, assign });
      const user = userEvent.setup();
      renderApp("/corpora?tab=1", "auth", (s) => {
        s.sso = true;
      });
      await user.click(await screen.findByRole("button", { name: "Sign in with single sign-on" }));
      expect(assign).toHaveBeenCalledWith(`/v1/auth/oidc/start?return_to=${encodeURIComponent("/corpora?tab=1")}`);
      expect(screen.getByLabelText("Username")).toBeInTheDocument();
    });

    it("says only that sign-in did not work when the provider flow failed", async () => {
      renderApp("/login?sso=failed", "auth", (s) => {
        s.sso = true;
      });
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Single sign-on did not work.");
      expect(alert.textContent).not.toMatch(/state|nonce|token|issuer|audience|signature/i);
    });
  });
});
