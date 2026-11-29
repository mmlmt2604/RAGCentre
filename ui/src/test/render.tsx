import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { setupServer } from "msw/node";
import { createMemoryRouter, RouterProvider } from "react-router";
import { setCsrf } from "../api/client";
import { attachQueryClient, setScope } from "../api/scope";
import { ToastProvider } from "../components/Toast";
import { loadScenario } from "../mocks/db";
import { handlers, setLatency } from "../mocks/handlers";
import { addUser, DEV_ACCOUNT, signInAs, type ScenarioName } from "../mocks/scenarios";
import { routes } from "../routes";

export const server = setupServer(...handlers);

beforeAll(() => {
  setLatency(0, 0);
  server.listen();
});
afterEach(() => {
  server.resetHandlers();
  setCsrf(null);
});
afterAll(() => server.close());

/** Render the whole app at `path` against the mock API in the given scenario. */
export function renderApp(path: string, scenario: ScenarioName = "ready", setup?: (state: ReturnType<typeof loadScenario>) => void) {
  const state = loadScenario(scenario);
  // Feature tests drive the app as a signed-in account. Tests for first-run setup or the auth gate
  // clear this in their setup callback to model the empty, unauthenticated server.
  if (state.users.length === 0) {
    addUser(state, DEV_ACCOUNT.username, { admin: true, display_name: DEV_ACCOUNT.display_name });
    signInAs(state, DEV_ACCOUNT.username);
  }
  setup?.(state);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // Each render starts as a fresh browser tab: nobody signed in, no team chosen.
  attachQueryClient(queryClient);
  setScope({ actor: null, team: null });
  window.sessionStorage.clear();
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  const utils = render(
    <QueryClientProvider client={queryClient}>
      <ToastProvider>
        <RouterProvider router={router} />
      </ToastProvider>
    </QueryClientProvider>,
  );
  return { ...utils, router, state, queryClient };
}
