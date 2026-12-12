# Changelog

## 0.0.1

First release.

- Ingest documents, build pipelines from parse, chunk, enrich, embed and index steps, and compare them
  with evaluations. Unchanged work is reused between pipelines.
- Query with vector and keyword retrieval, fusion, reranking, metadata filters and query transforms.
- Parse with the built-in text parser, or with the Docling, MinerU and PaddleOCR PP-StructureV3
  example services. Connect your own over the parser protocol.
- Store vectors in SQLite-vec (default), Qdrant, pgvector or an HTTP vector store.
- Use the API, the CLI, the web UI or the standalone MCP server, with accounts and API keys.
