# OrderFlow Enterprise RAG

**Evidence-grounded Enterprise RAG System**

**Early Alpha — v0.1.0-alpha**

OrderFlow is a Python project for turning enterprise documents into retrievable, versioned evidence and using that evidence to support answers. It explores a practical RAG problem: finding relevant text is not enough if an answer cannot be traced to an authorized, current source or if missing and conflicting information is presented as certainty.

The offline example below exercises the actual document parser, canonical schema, chunkers and parent-child builder with a synthetic Markdown document. The wider application contains retrieval, evidence, HTTP/SSE and evaluation implementations, but they require additional services and have not yet been packaged as a verified one-command deployment.

## Architecture

```mermaid
flowchart LR
  A[Document] --> B[Parser Adapter]
  B --> C[Canonical Schema]
  C --> D[Structure-aware chunking]
  D --> E[Parent-child context]
  E --> F[Index publication]
  F --> G[(Qdrant)]
  F --> H[(MySQL)]
  Q[Authenticated question] --> I[Authorization and source scope]
  H --> I
  I --> J[Dense and BM25 retrieval]
  G --> J
  J --> K[RRF fusion]
  K --> L[Evidence package]
  L --> M[Citation and source validation]
  M --> N[Answer publication: HTTP / SSE]
  N --> O[Feedback and evaluation]
```

## Core workflow

1. **Parse and normalize.** Parser Adapter extracts supported document formats into a Canonical Schema with block structure and source locations.
2. **Chunk and index.** Recursive, heading-aware and table-aware chunkers produce source-linked chunks. Parent-child relationships retain broader context; index publication tracks eligible document versions and runs.
3. **Retrieve.** Dense retrieval and BM25-style text retrieval provide ranked candidates. Reciprocal Rank Fusion (RRF) combines the lists within the authorized source scope.
4. **Validate evidence.** An Evidence Package carries selected source records. Citation and source eligibility checks run before an answer is published; supported paths can return partial, insufficient or conflicting results.
5. **Deliver and evaluate.** HTTP and SSE paths serve answers. Evaluation modules provide scoring, feedback review and regression replay building blocks.

Valid citations identify evidence; they do not by themselves prove semantic entailment. Exact answer behavior is bounded by the implemented question and validation contracts.

## Technology

- Python, Pydantic and FastAPI; HTTP and Server-Sent Events (SSE).
- MySQL and SQLAlchemy/Alembic for application state; Qdrant for vector and text retrieval.
- Redis and Celery for asynchronous processing; external generation and embedding services where configured.
- Pytest and GitHub Actions for the service-independent offline checks.

The minimal example needs only Python and Pydantic. It does **not** start MySQL, Qdrant, Redis, an API server or a model.

## Install and run the offline example

From a fresh checkout with Python 3.12 or 3.13:

```bash
git clone https://github.com/wangnaixin1-maker/orderflow-enterprise-rag-public.git
cd orderflow-enterprise-rag
python -m venv .venv
source .venv/bin/activate             # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements-demo.txt
python examples/minimal_demo.py
```

**Input:** the script writes a short, synthetic Markdown policy into a temporary directory.

**Output:** JSON containing the input text, canonical block types, chunks for each of the three strategies and parent-child links. For this sample, the canonical document has five blocks and the heading-aware strategy produces three child chunks. IDs may vary with parser configuration and Python version.

The example uses the real `ExistingParserAdapter`, `chunk_document` and `build_parent_child` implementations. The sample has no table, so it shows that the table-aware strategy accepts ordinary text; it is not a demonstration of table extraction, model generation or end-to-end RAG.

## Configuration and deployment

The offline example requires no environment variables or credentials. The full application requires an isolated MySQL database, Qdrant, Redis/Celery, document storage, authentication secrets and compatible embedding/generation services. Optional OCR and non-Markdown parsers need additional packages or model assets. Do not put secrets or private documents in the repository.

The existing Compose configuration covers Redis, Qdrant and a worker, and expects other services separately. A complete backend dependency lock, clean database bootstrap and end-to-end deployment recipe have **not** been validated. See [deployment notes](docs/deployment.md) and [architecture](docs/architecture.md) before experimenting with isolated resources.

## Tests

Install the offline test dependency and run the same service-independent checks used by CI:

```bash
python -m pip install -r requirements-demo-test.txt
python -m compileall -q app examples tests
python examples/minimal_demo.py
python -m pytest -q tests/test_canonical_schemas.py tests/test_minimal_demo.py
```

CI runs these commands on pull requests and pushes to `main`. The selected tests cover the Canonical Schema and the offline example; they do **not** validate production authentication, database migrations, retrieval services, HTTP/SSE integration, model behavior or Docker deployment. Other tests may depend on excluded historical fixtures or external services and must be run only with explicitly isolated resources.

## Limitations

- This is early alpha software, not a production-ready deployment. The service boundary still shares code with authentication, orders, inventory and MCP.
- Full installation, database migration, distributed indexing, model integration and end-to-end API/SSE behavior are not verified by the offline checks.
- The repository does not include private development data, original historical evaluation artifacts or all historical test fixtures. Some legacy tests require those omitted resources.
- Historical M4 retrieval, M5 evidence and CE-00 to CE-04 continuous-evaluation work is described in [evaluation notes](docs/evaluation.md). Those reports concern earlier isolated runs and are **not** test results or benchmarks for this release.
- Security, production isolation, third-party dependency licensing and representative evaluation coverage require further work before production use.

## Roadmap

- Publish a complete backend dependency and deployment specification with reproducible isolated migrations.
- Exercise API/SSE, retrieval and index publication against disposable services in a separate integration workflow.
- Expand synthetic evaluation coverage and publish reproducible datasets and evidence where rights allow.
- Narrow shared application boundaries and document operational security and recovery procedures.

## License

Project-owned code is licensed under the [Apache License 2.0](LICENSE). Copyright 2026 Wang Naixin. Third-party dependencies and assets retain their own licenses; see [NOTICE](NOTICE).
