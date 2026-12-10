# Evaluation (historical context and current status)

The codebase contains evaluation contracts, scoring, telemetry, feedback review and regression replay modules. The available historical reports distinguish synthetic fixtures, isolated real services, mocks and blocked conditions. A historical run does not certify this staging copy.

## Historical milestones

- **M4, 2026-11-23:** the original retrieval report describes 36 frozen questions, including 14 independent acceptance questions, and an isolated comparison of dense/BM25 fusion and reranking. It reports that reranking remained disabled because its measured latency exceeded the stated budget. These are small, environment-specific historical results, not general performance claims.
- **M5, 2026-11-24:** the original evidence report records 11 independent synthetic questions run twice with isolated services, plus controlled scenarios. It describes evidence packages, citation checks, partial answers, conflicts and source-change checks. Scope limitations and two baseline observations are retained in that report.
- **CE-00 to CE-04:** the original project contains a staged evaluation contract and runner, scoring/trace capture, continuous-evaluation controls, feedback collection and review, case promotion and replay. Historical work includes isolated synthetic cases and controlled failure tests. The original reports cover CE-00/01 implementation, CE-02 scoring, CE-03 continuous evaluation, and CE-04 feedback loop. The original reports are not included in this repository. Some evidence and configuration remain in excluded local artifacts; those runs cannot currently be reproduced from this copy alone.

Original reports and raw artifacts were deliberately excluded from this repository. The historical summaries above are not independently verifiable release results. To publish benchmark claims, review and include a safe, minimal dataset, configuration, scoring code, run manifest and raw evidence, then reproduce the run.

## Current verification

No functional, integration, performance or deployment test has been run in this copy. Static review and SHA-256 comparisons do not prove runtime correctness. The previous project's formal release gate remained blocked; creating this staging directory does not change that status.

Future validation should separate pure tests from tests requiring isolated MySQL, Qdrant, Redis, model services, Docker or browser access. Record exact commands, versions, dataset provenance, counts, skipped tests and infrastructure failures. Never replace an unavailable result with a historical number.
