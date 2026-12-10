# Architecture (review draft)

The entry points and relationships below are based on static source inspection. They do not establish that this staging copy starts or that every optional path is configured.

| Concern | Representative modules |
| --- | --- |
| Parsing and canonical representation | `app/parser_adapter.py`, `app/document_parser.py`, `app/canonical_schemas.py` |
| Chunking and parent-child structure | `app/chunk_schemas.py`, `app/chunking.py`, `app/parent_child.py` |
| Document authorization and source scope | `app/m1_access.py`, `app/m1_knowledge_models.py` |
| Index lifecycle and publication | `app/m1_index.py`, `app/m3_index_lifecycle.py`, `app/m3_index_dispatch.py`, `app/m3_index_publication.py` |
| Dense and lexical retrieval, fusion and context | `app/m1_retrieval.py`, `app/m4_lexical.py`, `app/m4_fusion.py`, `app/m4_parent_child.py`, `app/m4_final_retrieval.py` |
| Evidence and answer validation | `app/m5_evidence_package.py`, `app/m5_citation_validator.py`, `app/m5_claim_answer.py`, `app/m1_answer.py` |
| HTTP and SSE | `app/m1_api.py`, `app/m5_qa.py`, `app/m1_staging.py` |
| Continuous evaluation and review | `app/evals/`, feedback modules, `scripts/run_agent_evaluation.py`, `scripts/run_evaluation_lane.py`, `scripts/run_regression_replay.py` |

The M1 scoped API builds an authenticated FastAPI application. The staging factory combines that application with the legacy application and imports its JWT configuration. The current static dependency closure therefore includes legacy ordering, inventory, identity and MCP modules. For example, `app/m5_qa.py` calls the MCP client for a supported stock route. The closure is not a proof that all dynamic imports, configuration files or data dependencies have been captured.

Indexing associates source versions with lifecycle and publication records. Retrieval applies the caller's authorized source scope, combines ranked dense and text results, then expands evidence context. The answer layer checks evidence references and current source eligibility before publishing. This is a code-level description, not a guarantee of production isolation or semantic correctness.

The development-machine review inventory is retained locally and is not part of this repository.
