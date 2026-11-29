// Seed a fresh server: a platform admin, team Alpha (owner, editor, viewer, a spare viewer), team Beta (editor),
// a candidate with no team, and one corpus with one document in each team.
import { randomBytes } from "node:crypto";
import { Client, origin, redeem, writeWorld, type World } from "./world";
import { request } from "@playwright/test";

const doc = (text: string) => ({ file: { name: "note.md", mimeType: "text/markdown", buffer: Buffer.from(text) }, external_id: "note.md" });

export default async function globalSetup(): Promise<void> {
  const password = randomBytes(16).toString("hex");
  const anon = await request.newContext({ baseURL: origin });
  const config = (await (await anon.get("/v1/auth/config")).json()) as { setup_required: boolean };
  if (!config.setup_required) throw new Error("The teams run needs a fresh data directory.");
  const setup = await anon.post("/v1/auth/setup", { data: { username: "root", display_name: "Root Admin", password, team_name: "Alpha" } });
  if (setup.status() !== 201) throw new Error(`setup: ${setup.status()} ${await setup.text()}`);
  await anon.dispose();

  const admin = await Client.signIn("root", password);
  try {
    const teams = await admin.call<{ items: { id: string; slug: string; name: string }[] }>("GET", "/teams");
    const alpha = teams.items.find((t) => t.name === "Alpha")!;
    const beta = await admin.call<{ id: string; slug: string; name: string }>("POST", "/teams", { json: { name: "Beta" } });

    const people: [string, string, string | null, string | null][] = [
      ["alpha-owner", "Alice Owner", alpha.id, "owner"],
      ["alpha-editor", "Eddie Editor", alpha.id, "editor"],
      ["alpha-viewer", "Vera Viewer", alpha.id, "viewer"],
      ["alpha-spare", "Sam Spare", alpha.id, "viewer"],
      ["beta-editor", "Bea Editor", beta.id, "editor"],
      ["newcomer", "Nia Newcomer", null, null],
    ];
    for (const [username, display_name, team_id, role] of people) {
      const made = await admin.call<{ setup_link: { token: string } }>("POST", "/users", { json: { username, display_name, team_id, role } });
      await redeem(made.setup_link.token, password);
    }
    // One person in both teams, viewer in Alpha and editor in Beta, for the switching tests.
    const dual = await admin.call<{ setup_link: { token: string } }>("POST", "/users", { json: { username: "dual", display_name: "Dale Dual", team_id: alpha.id, role: "viewer" } });
    await redeem(dual.setup_link.token, password);
    await admin.call("PUT", `/teams/${beta.id}/members/dual`, { json: { role: "editor" } });

    const corpus = async (team: string, name: string, text: string) => {
      const c = await admin.call<{ id: string }>("POST", "/corpora", { team, json: { name } });
      const d = doc(text);
      await admin.call("POST", `/corpora/${c.id}/documents`, { form: { file: d.file, external_id: d.external_id } });
      return c.id;
    };
    const world: World = {
      password,
      alpha: { id: alpha.id, name: "Alpha", corpus: "alpha-handbook", document: "note.md" },
      beta: { id: beta.id, name: "Beta", corpus: "beta-runbook", document: "note.md" },
    };
    await corpus(alpha.id, world.alpha.corpus, "# Alpha\n\nAlpha only text about warranty.\n");
    await corpus(beta.id, world.beta.corpus, "# Beta\n\nBeta only text about shipping.\n");
    writeWorld(world);
  } finally {
    await admin.dispose();
  }
}
