<p align="center">
  <img src="docs/assets/ragcentre_icon.svg" alt="RAGCentre" width="120">
</p>

<h1 align="center">RAGCentre</h1>

<p align="center">
  <strong>Build a RAG system in minutes. Choose your own OCR, embedder, vector database and everything.</strong><br>
  Wire in the parser, embedder, vector store and reranker you want, then swap any of them later without
  rewriting the pipeline.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <a href="#"><img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+"></a>
  <img src="https://img.shields.io/badge/deploy-self--hosted-00796b" alt="Self-hosted">
</p>

## What is RAGCentre?

RAGCentre is a self-hosted platform for building, comparing and evaluating retrieval pipelines. You
register your own document parser or OCR service, embedding model, vector database and reranker, wire
them into pipelines over a corpus of documents, and query them — all through one process, a SQLite
data directory and a web UI.

Every step of a pipeline is fingerprinted by what it computes, not by the pipeline it belongs to. Two
pipelines that parse the same way share every parse; change only the chunker and only the chunking
re-runs. A built-in evaluation harness then tells you — with confidence intervals, not vibes — whether
the change actually helped.

## Why RAGCentre

- **Choose every engine.** Bring the parser, OCR, embedder, vector store and reranker you already use
  or want to try, and mix built-ins with your own services.
- **Swap parts, keep the pipeline.** Change one component and only the work downstream of it re-runs.
  Queries are refused rather than silently degraded when an index no longer matches its pipeline.
- **Comparison is the product.** Run two pipelines side by side and see hit rate, recall, precision,
  nDCG and MRR with paired-bootstrap confidence intervals.
- **Easy to run.** One process, SQLite, a web UI. `uv sync && uv run ragcentre serve`, or
  `docker compose up`. The [quickstart](examples/quickstart.md) needs no API keys.
- **Self-hosted.** Your documents stay on your machine unless you deliberately plug in a remote service.

## Quick start

```sh
uv sync
uv run ragcentre serve          # API + web UI on http://127.0.0.1:8700, data in ./data
```

Or with Docker:

```sh
docker compose up --build       # http://localhost:8700 → "Create your account"
```

Then follow [`examples/quickstart.md`](examples/quickstart.md): it builds two pipelines over a small
document set, queries them and evaluates one chunker against another. No model downloads, no API keys,
no external services — a couple of minutes end to end.

## Choose your stack

RAGCentre is engine-agnostic at every step of the pipeline. Everything below works with the same
concepts, CLI and UI — you change a config value, not your code.

### Document parsing & OCR

| Engine | What it's for |
|---|---|
| `builtin_text` | Markdown and plain text, zero dependencies (built in) |
| [Docling](examples/docling_shim/) | PDFs and Office documents with layout and table extraction |
| [MinerU](examples/mineru_shim/) | High-quality PDF parsing, academic and technical documents |
| [PaddleOCR](examples/paddleocr_shim/) | OCR for scanned documents and images, 80+ languages |
| [PaddleOCR-VL](examples/paddleocr_vl_shim/) | Vision-language OCR for complex, mixed-content pages |
| [Surya](examples/surya_shim/) | Multilingual OCR across 90+ languages |
| [EasyOCR](examples/easyocr_shim/) | Text-line OCR grouped into paragraphs, many languages |
| [docTR](examples/doctr_shim/) | Text-line OCR (Latin scripts work best) |
| [Tesseract](examples/providers/tesseract-parser.yaml) | Classic OCR for images (PNG, JPEG, TIFF, BMP, WebP) |
| _Your own_ | Any service speaking the [parser protocol](docs/protocols/parser-v1.md) |

Each shim can run its engine in-process or call a server you already run, takes typed options, and
parses long documents as background jobs. Start one with a Compose profile — for example
`docker compose --profile docling up` — and RAGCentre auto-detects it and checks that its OCR really
reads a scanned page. [`docs/protocols/parser-shim-guide.md`](docs/protocols/parser-shim-guide.md)
shows how to plug in another engine.

### Embedders

- `builtin_hash` — a lexical hashing embedder for demos and tests (built in).
- Any **OpenAI-compatible** `POST /embeddings` server: OpenAI, vLLM, Ollama, TEI, LiteLLM and local
  models alike. See [`examples/providers/openai-embedder.yaml`](examples/providers/openai-embedder.yaml).

### Vector stores

`sqlite_vec` works out of the box; every other store needs its optional extra
(`pip install "ragcentre[qdrant]"`, and so on). Secrets are referenced from environment variables,
never written into a provider file.

<!-- vector-stores:start -->
| Type | Install | Metrics | Exact filters | Consistency | Max dim | Max batch | Config example | Details |
|---|---|---|---|---|---|---|---|---|
| `sqlite_vec` | built in | cosine, l2 | yes | immediate | none known | 1,000 | `{"prefix": "staging_"}` | [example](examples/providers/sqlite-vec-prefixed.yaml) |
| `qdrant` | `ragcentre[qdrant]` | cosine, dot, l2 | yes | immediate | none known | 256 | `{"url": "https://HOST:6333", "quantization": "scalar"}` | [example](examples/providers/qdrant-cloud.yaml) |
| `pgvector` | `ragcentre[pgvector]` | cosine, dot, l2 | yes | immediate | 16,000 | 500 | `{"vector_type": "halfvec", "hnsw_m": 16}` | [example](examples/providers/pgvector-halfvec.yaml) |
| `chroma` | `ragcentre[chroma]` | cosine, dot, l2 | yes | immediate | none known | 1,000 | `{"mode": "http", "host": "localhost", "port": 8000}` | [example](examples/providers/chroma-http.yaml) |
| `lancedb` | `ragcentre[lancedb]` | cosine, dot, l2 | yes | immediate | none known | 1,000 | `{"uri": "lancedb", "index_type": "IVF_FLAT"}` | [example](examples/providers/lancedb-local.yaml) |
| `redis` | `ragcentre[redis]` | cosine, dot, l2 | yes | immediate | none known | 256 | `{"url": "redis://localhost:6379/0", "algorithm": "hnsw"}` | [example](examples/providers/redis-hnsw.yaml) |
| `weaviate` | `ragcentre[weaviate]` | cosine, dot, l2 | yes | immediate | 65,535 | 256 | `{"url": "http://localhost:8080"}` | [example](examples/providers/weaviate.yaml) |
| `elasticsearch` | `ragcentre[elasticsearch]` | cosine, dot, l2 | yes | immediate | 4,096 | 500 | `{"url": "https://localhost:9200", "index_options": "hnsw"}` | [example](examples/providers/elasticsearch.yaml) |
| `opensearch` | `ragcentre[opensearch]` | cosine, dot, l2 | yes | immediate | 16,000 | 500 | `{"url": "https://localhost:9200", "engine": "faiss"}` | [example](examples/providers/opensearch.yaml) |
| `milvus` | `ragcentre[milvus]` | cosine, dot, l2 | yes | immediate | 32,768 | 256 | `{"uri": "milvus.db", "index_type": "FLAT"}` | [example](examples/providers/milvus-lite.yaml) |
| `pinecone` | `ragcentre[pinecone]` | cosine, dot, l2 | **no** | **eventual** | 20,000 | 1,000 | `{"index_name": "ragcentre"}` | [example](examples/providers/pinecone.yaml) |
| `mongodb` | `ragcentre[mongodb]` | cosine, l2 | **no** | **eventual** | 8,192 | 500 | `{"database": "ragcentre", "exact": false}` | [example](examples/providers/mongodb-atlas.yaml) |
| `http` | built in | cosine, dot, l2 | yes | immediate | none known | 1,000 | `{"url": "http://127.0.0.1:8702"}` | [example](examples/providers/http-vector-store.yaml), [protocol](docs/protocols/vector-store-v1.md) |

The guarantees are each type's best case. An instance can report less: `http` reads them from the service's `/info`, Pinecone's depend on the index, Chroma Cloud takes 300 records per write, LanceDB Cloud (`db://`) is eventually consistent without exact filters, and MongoDB with `exact: true` filters exactly. `ragcentre store check` shows what a live store gives. Filters are exact when a filtered search returns `k` matches whenever `k` exist; “eventual” consistency means a write may not be searchable at once.
<!-- vector-stores:end -->

Not your database? Bring your own over the [`vector-store/v1`](docs/protocols/vector-store-v1.md) HTTP
protocol, or write an [adapter](docs/protocols/vector-store-adapter-guide.md). Deployment notes for the
managed stores live in [docs/vector-database-integrations.md](docs/vector-database-integrations.md).

### Rerankers

Cohere/Jina-style `POST /rerank` servers — see
[`examples/providers/http-reranker.yaml`](examples/providers/http-reranker.yaml). Add one line to a
pipeline to rerank the fused results.

### Language models

Any **OpenAI-compatible** chat-completions server (OpenAI, Ollama, vLLM, …) powers optional
[query transforms](#query-transforms), which reshape a query before it is searched.

## Build a pipeline in minutes

A pipeline is a small YAML file — `parse → chunk → embed → index` plus retrieval settings:

```yaml
name: production
nodes:
  - {id: parse, type: parse, routes: [{mime: "text/*", provider: builtin-text},
                                      {mime: "*/*", provider: docling, options: {ocr: true}}]}
  - {id: chunk, type: chunk, inputs: [parse], strategy: structure,
     options: {max_chars: 1200, overlap_chars: 150, include_heading_path: true}}
  - {id: embed, type: embed, inputs: [chunk], provider: openai-small}
  - {id: vec, type: index_vector, inputs: [embed], provider: local-sqlite, options: {metric: cosine}}
  - {id: fts, type: index_fts, inputs: [chunk]}
retrieval:
  sources:
    - {id: dense, index: vec, top_k: 30}
    - {id: sparse, index: fts, top_k: 30}
  fusion: {method: rrf, k: 60}
  rerank: {provider: reranker, top_n: 30}
  top_k: 8
```

Create a corpus, add documents, and you're querying:

```sh
ragcentre corpus create kestrel --schema examples/quickstart/schema.yaml
ragcentre docs add kestrel examples/quickstart/docs/customer/*.md
ragcentre pipeline create kestrel -f pipeline.yaml
ragcentre query kestrel "How long is the warranty on a carbon frame?" --pipeline production --top-k 8
```

Swap `docling` for `mineru`, `openai-small` for another embedder, or `local-sqlite` for Qdrant — only
the changed step re-runs. More examples in [`examples/pipelines/`](examples/pipelines/).

## Measure what a change did

Evaluation is built in. Import a JSON Lines dataset of questions whose answers name a document, page
and text, then compare pipelines:

```sh
ragcentre eval import kestrel questions examples/quickstart/questions.jsonl
ragcentre eval run questions fixed structure --wait
```

You get hit rate, recall, precision, nDCG and MRR at several `k`, with paired-bootstrap confidence
intervals that tell you which differences are statistically significant. The same ground truth works
for any chunking, because answers point at the source text rather than a chunk id.

## Query transforms

A pipeline can ask a language model provider to reshape the query before searching — rewrite it,
generate alternative phrasings (`multi_query`), write a hypothetical answer (`hyde`) or split it into
sub-questions (`decompose`):

```yaml
retrieval:
  transform: {mode: multi_query, provider: ollama-chat, n: 3}
```

A transform changes only the query path: indexes are shared with the pipeline that has no transform,
so adding one never re-indexes anything. See [`examples/pipelines/multi-query.yaml`](examples/pipelines/multi-query.yaml)
and [docs/reference.md](docs/reference.md#query-transforms) for the full behaviour, cost model and
failure semantics.

## Concepts

- **Provider** — a configured parser, chunker, embedder, reranker, language model or vector store.
- **Corpus** — a set of documents with a typed metadata schema for filtering.
- **Pipeline** — `parse → chunk → embed → index`, plus retrieval settings (fusion, reranking, expansion).
- **Team** — the owner of corpora, pipelines, evaluations and API keys. One deployment serves a whole
  organization; people sign in with a local account or through OpenID Connect and see only their teams.
- **Evaluation** — the harness that measures and compares pipelines.

## Documentation

- [Quickstart](examples/quickstart.md) — two pipelines, a query and an evaluation, no API keys.
- [Running RAGCentre for several teams](docs/teams.md) — the operator guide.
- [Vector database integrations](docs/vector-database-integrations.md) — Milvus, Weaviate and Pinecone.
- [Writing your own services](docs/reference.md#writing-your-own-services) — parser, chunker, embedder,
  reranker and vector-store protocols.
- [Reference](docs/reference.md) — settings, command line, users and teams, single sign-on, security
  and OCR detection, in full.

## Contributing

Contributions are welcome — a new OCR engine, vector store or embedder is the most useful kind. Read
[CONTRIBUTING.md](CONTRIBUTING.md) for setup, the checks CI runs, and how to add an integration.

## Development

```sh
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
uv run mypy
```

The web UI lives in [`ui/`](ui/) (React + TypeScript, served as a static build by the backend). The
vector-store table above is generated from the store registry — `ragcentre store list --markdown` — and
a test fails when it drifts.

## License

[MIT](LICENSE)
