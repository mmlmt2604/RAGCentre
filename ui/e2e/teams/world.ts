// The seeded two-team world and the few direct API calls the teams tests make.
import { APIRequestContext, request } from "@playwright/test";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

export const port = Number(process.env.RAGCENTRE_TEAMS_PORT ?? 8721);
export const origin = `http://127.0.0.1:${port}`;
const worldFile = () => join(process.env.RAGCENTRE_TEAMS_DATA_DIR!, "teams-world.json");

export interface World {
  password: string;
  alpha: { id: string; name: string; corpus: string; document: string };
  beta: { id: string; name: string; corpus: string; document: string };
}
export const readWorld = (): World => JSON.parse(readFileSync(worldFile(), "utf8")) as World;
export const writeWorld = (w: World): void => writeFileSync(worldFile(), JSON.stringify(w), { mode: 0o600 });

/** A signed-in API client for one user. It keeps its session cookie and sends the CSRF token on every call. */
export class Client {
  private constructor(private readonly ctx: APIRequestContext, private readonly csrf: string) {}

  static async signIn(username: string, password: string): Promise<Client> {
    const ctx = await request.newContext({ baseURL: origin });
    const login = await ctx.post("/v1/auth/login", { data: { username, password } });
    if (login.status() !== 200) throw new Error(`login ${username}: ${login.status()} ${await login.text()}`);
    return new Client(ctx, ((await login.json()) as { csrf: string }).csrf);
  }

  async call<T = unknown>(method: string, path: string, opts: { team?: string; json?: unknown; form?: Record<string, unknown> } = {}): Promise<T> {
    const headers: Record<string, string> = { "X-RAGCentre-CSRF": this.csrf };
    if (opts.team) headers["X-RAGCentre-Team-ID"] = opts.team;
    const res = await this.ctx.fetch(`/v1${path}`, { method, headers, data: opts.json, multipart: opts.form as never });
    const text = await res.text();
    if (!res.ok()) throw new Error(`${method} ${path} -> ${res.status()}: ${text}`);
    return (text ? JSON.parse(text) : undefined) as T;
  }

  dispose(): Promise<void> {
    return this.ctx.dispose();
  }
}

/** Give a user a password through the setup link, as the join page does. */
export async function redeem(token: string, password: string): Promise<void> {
  const ctx = await request.newContext({ baseURL: origin });
  const res = await ctx.post(`/v1/auth/setup-link/${token}`, { data: { password } });
  if (res.status() !== 200) throw new Error(`redeem: ${res.status()} ${await res.text()}`);
  await ctx.dispose();
}
