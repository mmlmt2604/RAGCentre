import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { request, TEAM_HEADER } from "./client";
import { attachQueryClient, setScope } from "./scope";

const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });

afterEach(() => {
  vi.restoreAllMocks();
  setScope({ actor: null, team: null });
});

describe("request scope", () => {
  it("names the active team on collection routes and nowhere else", async () => {
    setScope({ actor: "u1", team: "team-a" });
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(() => Promise.resolve(json({})));
    await request("/corpora");
    await request("/corpora/abc");
    await request("/auth/me");
    const sent = fetch.mock.calls.map(([url, init]) => [new URL(String(url)).pathname, (init?.headers as Record<string, string>)[TEAM_HEADER] ?? null]);
    expect(sent).toEqual([
      ["/v1/corpora", "team-a"],
      ["/v1/corpora/abc", null],
      ["/v1/auth/me", null],
    ]);
  });

  it("aborts a request in flight when the team changes", async () => {
    setScope({ actor: "u1", team: "team-a" });
    let seen: AbortSignal | undefined;
    vi.spyOn(globalThis, "fetch").mockImplementation((_url, init) => {
      seen = init?.signal ?? undefined;
      return new Promise((_resolve, reject) => init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))));
    });
    const pending = request("/corpora");
    await Promise.resolve();
    setScope({ actor: "u1", team: "team-b" });
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    expect(seen?.aborted).toBe(true);
  });

  it("discards an answer that arrives after the scope changed, even when the transport ignores the abort", async () => {
    setScope({ actor: "u1", team: "team-a" });
    let answer!: () => void;
    vi.spyOn(globalThis, "fetch").mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = () => resolve(json({ items: ["team A's corpus"] }));
        }),
    );
    const pending = request("/corpora");
    await Promise.resolve();
    setScope({ actor: "u1", team: "team-b" });
    answer();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  });
});

describe("scope change", () => {
  it("empties the query and mutation caches but keeps who is signed in", async () => {
    const qc = new QueryClient();
    attachQueryClient(qc);
    setScope({ actor: "u1", team: "team-a" });
    qc.setQueryData(["auth", "me"], { id: "u1" });
    qc.setQueryData(["corpora", "u1/team-a"], { items: ["A"] });
    qc.setQueryData(["providers", "u1/team-a"], { items: ["A"] });
    await qc.getMutationCache().build(qc, { mutationFn: () => Promise.resolve(1) }).execute(undefined);
    expect(qc.getMutationCache().getAll()).toHaveLength(1);

    setScope({ actor: "u1", team: "team-b" });
    expect(qc.getQueryData(["corpora", "u1/team-a"])).toBeUndefined();
    expect(qc.getQueryData(["providers", "u1/team-a"])).toBeUndefined();
    expect(qc.getMutationCache().getAll()).toHaveLength(0);
    expect(qc.getQueryData(["auth", "me"])).toEqual({ id: "u1" });
  });

  it("forgets a platform administrator's team list when the user changes, not when the team does", () => {
    const qc = new QueryClient();
    attachQueryClient(qc);
    setScope({ actor: "u1", team: "team-a" });
    qc.setQueryData(["auth", "teams"], { items: ["A", "B"] });
    setScope({ actor: "u1", team: "team-b" });
    expect(qc.getQueryData(["auth", "teams"])).toBeDefined();
    setScope({ actor: "u2", team: null });
    expect(qc.getQueryData(["auth", "teams"])).toBeUndefined();
  });
});
