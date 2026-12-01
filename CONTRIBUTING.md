# Contributing to RAGCentre

Thanks for helping. RAGCentre is about letting people choose their own OCR engine, embedder, vector
database and reranker, so the most useful contributions are usually **new integrations**, **fixes to
existing ones** and **better docs**. Bug reports and small fixes are just as welcome.

## Ways to contribute

- **Report a bug.** Open an issue with what you ran, what you expected and what happened. Include the
  RAGCentre version, Python version, OS, and the provider types involved (for example `qdrant` +
  `docling`). Remove API keys, connection strings and document text before pasting logs.
- **Suggest a feature.** Open an issue first for anything bigger than a small fix, so we can agree on the
  shape before you spend time on it.
- **Add an integration.** A new vector store, OCR/parser engine, embedder or reranker. See
  [Adding an integration](#adding-an-integration).
- **Improve the docs.** Typos, unclear steps and missing examples are all fair game.
- **Report a security problem privately.** Don't open a public issue. Use the repository's **Security**
  tab (private vulnerability reporting) or contact the maintainer through their GitHub profile.

## Set up

You need [uv](https://docs.astral.sh/uv/) and Python 3.11 or newer (CI runs 3.11 and 3.13). Node 22 is
needed only if you work on the web UI.

```sh
git clone https://github.com/mmlmt2604/RAGCentre.git
cd RAGCentre
uv sync                      # backend and dev tools
uv run ragcentre serve       # http://127.0.0.1:8700, data in ./data
```

To work on the UI against the built-in mock API (no backend needed):

```sh
cd ui
npm ci
npm run dev                  # http://localhost:5173
npm run dev:live             # same, proxying /v1 to a server on 127.0.0.1:8700
```

## Repository layout

| Path | What lives there |
|---|---|
| `src/ragcentre/` | The server, CLI, pipeline engine, providers and vector-store adapters |
| `ui/` | The web UI (React + TypeScript), built into `src/ragcentre/ui_dist/` |
| `packages/ragcentre-mcp/` | The MCP server, packaged separately |
| `examples/` | Parser/OCR shims, example providers and pipelines, and the quickstart |
| `docs/` | Operator guide, protocol specifications and the reference |
| `tests/` | Backend tests; `tests/ocr_live/` holds opt-in checks against real OCR engines |

## Before you open a pull request

Run what CI runs for the part you changed.

**Backend** (`src/`, `tests/`):

```sh
uv run ruff check && uv run ruff format --check
uv run mypy
uv run pytest -m "not integration"
```

`uv run ruff format` fixes formatting. Line length is 120.

**Web UI** (`ui/`):

```sh
cd ui
npm run lint
npm test
npm run check:contract       # regenerates the API types and fails if they drifted
npm run build
npm run e2e                  # Playwright against a real server; needs `npm run build` first
```

**MCP package** (`packages/ragcentre-mcp/`) and **example shims** (`examples/*_shim/`) have their own
`pyproject.toml` and tests. Run `uv run pytest` from inside the directory you changed.

**Vector-store tests** for servers (pgvector, Chroma server, Qdrant server, Weaviate, Milvus, Pinecone
Local and others) need real services. Those marked `integration` run against the containers in
`tests/docker-compose.yml`; `.github/workflows/ci.yml` shows exactly which services and test files the
`stores` job starts:

```sh
docker compose -f tests/docker-compose.yml up -d --wait
uv run pytest -m integration
docker compose -f tests/docker-compose.yml down
```

Tests marked `cloud` need a hosted service and credentials; they are opt-in and never required for a
pull request.

### Rules the tests enforce

- **The core stays light.** `tests/test_no_ml_imports.py` fails if the core imports `numpy`, `torch`,
  `transformers` or `tiktoken`. Heavy engines belong in a separate service that RAGCentre calls over HTTP,
  or behind an optional extra.
- **The README vector-store table is generated.** Don't edit it by hand. After changing a store, run
  `uv run ragcentre store list --markdown` and paste the output between the `vector-stores` markers;
  `tests/test_v7_store_docs.py` fails when it drifts.
- **Secrets never go in provider files.** Example provider files may only reference environment
  variables (`secrets: {api_key: {env: NAME}}`), and URLs may not carry credentials.
- **The API contract is checked.** `ui/src/api/types.ts` is the hand-written contract. After changing an
  API response, run `npm run types:api` in `ui/` and commit the regenerated file.

## Adding an integration

Each kind of integration has a protocol or guide. Start there.

| You want to add | Read |
|---|---|
| A vector database | [Adapter guide](docs/protocols/vector-store-adapter-guide.md) (a Python adapter that must pass the `vector_store_contract` suite), or the [HTTP protocol](docs/protocols/vector-store-v1.md) and [shim guide](docs/protocols/vector-store-shim-guide.md) for a service in any language |
| An OCR or parsing engine | [Parser protocol](docs/protocols/parser-v1.md) and [parser shim guide](docs/protocols/parser-shim-guide.md); copy the closest shim in `examples/` |
| A chunker | [Chunker protocol](docs/protocols/chunker-v1.md) |
| An embedder | [Embedder protocol](docs/protocols/embedder-v1.md) (OpenAI-compatible servers already work without code) |
| A reranker | [Reranker protocol](docs/protocols/reranker-v1.md) |
| A language model | [LLM protocol](docs/protocols/llm-v1.md) |

A good integration pull request includes:

1. The adapter or shim, with its tests. A new vector store must pass the shared contract suite.
2. An example provider file under `examples/providers/` that the example-file tests accept.
3. For a vector store: an optional extra in `pyproject.toml`, an entry in `src/ragcentre/stores/docs.py`,
   and the regenerated README table.
4. For a parser shim: a README in the shim's directory describing how the engine maps to the Document IR,
   and a Compose profile if it makes sense to run it that way.
5. A line in `CHANGELOG.md`.

If a store or engine can't be tested in CI (a paid cloud service, a GPU-only model), say so in the pull
request and describe how you tested it by hand.

## Pull requests

- Branch from `main` and keep each pull request to one change. Small, focused pull requests get reviewed
  faster.
- Add or update tests for behavior you change. Fix a bug with a test that fails without the fix.
- Update the docs and `CHANGELOG.md` (under **Unreleased**) when behavior a user can see changes.
- Write commit messages as `type(scope): summary`, in the imperative, for example
  `fix(auth): scope the sign-in cookie to the whole site`. Types in use: `feat`, `fix`, `docs`, `test`,
  `build`, `refactor`, `chore`.
- In the description, say what changed and why, and what you ran to check it.

## Conventions

- **Python:** typed (`mypy --strict`), formatted and linted by Ruff, targeting Python 3.11.
- **Errors are explicit.** RAGCentre refuses a query or an operation and says what to do rather than
  silently falling back. Follow that when you add a failure path.
- **Pipelines and provider settings that affect output are immutable.** Change them by cloning, so
  fingerprints and shared work stay correct.
- **Docs:** plain, specific and accurate. Don't claim a benchmark, a screenshot or a supported engine that
  you haven't measured, captured or tested.

## License

By contributing, you agree that your contribution is licensed under the project's [MIT license](LICENSE).
