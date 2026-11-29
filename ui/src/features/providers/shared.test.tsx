import "@testing-library/jest-dom/vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { expect, it } from "vitest";
import type { SharedProvider } from "../../api/types";
import { uuidFrom } from "../../mocks/hash";
import { renderApp, server } from "../../test/render";

const shared: SharedProvider = {
  id: "shared-embed", name: "managed-embed", kind: "embedder", type: "openai_compatible",
  model: "managed-model", shared: true, dimensions: 32, capabilities: null, options_schema: null,
};

it("renders the exact shared summary in the providers list", async () => {
  server.use(http.get("/v1/providers", () => HttpResponse.json({ items: [shared], next_cursor: null })));
  renderApp("/providers");
  const row = (await screen.findByRole("link", { name: shared.name })).closest("tr")!;
  expect(within(row).getByText("Managed by your platform administrator")).toBeInTheDocument();
  expect(within(row).queryByRole("button", { name: /fingerprint/ })).not.toBeInTheDocument();
  expect(within(row).queryByText("none needed")).not.toBeInTheDocument();
});

it("shows a managed detail with no configuration or secret controls", async () => {
  server.use(http.get("/v1/providers/shared-embed", () => HttpResponse.json(shared)));
  renderApp("/providers/shared-embed");
  expect(await screen.findByRole("heading", { name: shared.name })).toBeInTheDocument();
  expect(screen.getByText("Managed by your platform administrator")).toBeInTheDocument();
  expect(screen.getByText(/managed-model/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Test connection" })).not.toBeInTheDocument();
  expect(screen.queryByLabelText(/base_url/)).not.toBeInTheDocument();
  expect(screen.queryByText("Secrets")).not.toBeInTheDocument();
});

it("lets the pipeline builder select providers from exact shared summaries", async () => {
  const user = userEvent.setup();
  const embed = { ...shared, name: "bge-small" };
  const store: SharedProvider = { ...shared, id: "shared-store", name: "local-sqlite", kind: "vector_store", type: "sqlite_vec", model: null, dimensions: null };
  const parser: SharedProvider = { ...shared, id: "shared-parser", name: "managed-parser", kind: "parser", type: "http", model: null, dimensions: null, options_schema: { type: "object", properties: { ocr: { type: "boolean", default: true } } } };
  server.use(http.get("/v1/providers", () => HttpResponse.json({ items: [embed, store, parser], next_cursor: null })));
  const corpus = uuidFrom("corpus:support-docs");
  renderApp(`/corpora/${corpus}/pipelines/new?template=dense`);
  const graph = await screen.findByRole("group", { name: "Pipeline steps" });
  await user.click(within(graph).getByText("embed").closest("button")!);
  expect(await screen.findByLabelText("Embedder")).toHaveValue("bge-small");
  await user.click(within(graph).getByText("parse").closest("button")!);
  const picker = screen.getAllByRole("combobox").find((select) => within(select).queryByRole("option", { name: "managed-parser (http)" }));
  expect(picker).toBeTruthy();
  await user.selectOptions(picker!, "managed-parser");
  expect(await screen.findByRole("checkbox", { name: "ocr" })).toBeChecked();
});
