"""Own the disposable dependencies and instrument only this evaluation server."""
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
from secrets import token_hex
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
from unittest.mock import patch

from app.evals.agent_telemetry import capture_scoring_telemetry
from app.evals.bindings import BindingError, bind
from app.evals.environment_preflight import PreflightError, isolated_services, local_client, model_service, serve
from app.evals.http_runner import prepare_target, run_questions


@contextmanager
def capture_attempts(answer_module, active_trace):
    rows = {}
    lock = Lock()
    search = answer_module.search_evidence

    def record():
        trace = active_trace.get()
        if trace is None:
            return None
        return rows.setdefault(trace.trace_id, {"route": None, "tool_calls": 0, "evidence": {}})

    def search_with_capture(*args, **kwargs):
        with lock:
            entry = record()
            if entry is not None:
                entry["route"] = "RAG" if not entry["tool_calls"] else "Hybrid"
        package = search(*args, **kwargs)
        with lock:
            if entry is not None:
                entry["evidence"] = {item.evidence_id: {
                    "document_id": item.source.document_id, "document_version_id": item.source.document_version_id,
                    "version_number": item.source.version_number, "index_run_id": item.source.index_run_id,
                    "point_id": item.source.point_id, "chunk_id": item.source.chunk_id,
                    "payload_sha256": item.source.payload_sha256, "location": item.source_locator.model_dump(mode="json"),
                } for item in package.items}
        return package

    def disabled_tool(*args, **kwargs):
        with lock:
            entry = record()
            if entry is not None:
                entry["route"] = "Hybrid" if entry["route"] == "RAG" else "MCP"
                entry["tool_calls"] += 1
        raise RuntimeError("MCP is disabled for CE-01")

    with patch.object(answer_module, "search_evidence", search_with_capture):
        yield rows, disabled_tool


def run_in_isolation(project, model_store, dataset, case, question, source, artifacts):
    from sqlalchemy.exc import OperationalError

    work_root = TemporaryDirectory(prefix="orderflow-ce01-runtime-")
    with work_root as folder, isolated_services(artifacts.run_id) as services:
        # Construct a separate environment before importing any business runtime.
        root = Path(folder) / "documents"
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith(("ORDERFLOW_", "LANGFUSE_", "OTEL_"))
               and not key.lower().endswith("_proxy")}
        env.update(ORDERFLOW_DB_HOST="127.0.0.1", ORDERFLOW_DB_PORT=str(services.database_port),
                   ORDERFLOW_DB_NAME="ce01_lab", ORDERFLOW_DB_USER="ce01_fixture",
                   ORDERFLOW_DB_PASSWORD=services.database_password, ORDERFLOW_QDRANT_URL=services.vector_origin,
                   ORDERFLOW_DOCUMENT_ROOT=str(root), ORDERFLOW_M1_OBSERVABILITY_ENABLED="1",
                   ORDERFLOW_OBSERVABILITY_ENABLED="0", ORDERFLOW_MCP_RESOURCE_URL="http://127.0.0.1:1/mcp",
                   ORDERFLOW_MODEL_HOST="http://127.0.0.1:1", ORDERFLOW_EMBEDDING_BASE_URL="http://127.0.0.1:1")
        artifacts.metadata["isolation"] = {**services.public(), "mcp": "disabled", "mode": "disposable_http"}
        with patch.dict(os.environ, env, clear=True), model_service(model_store) as models:
            import jwt
            import sqlalchemy as sa
            from alembic import command
            from alembic.config import Config
            from qdrant_client import QdrantClient
            from sqlalchemy.orm import Session

            from app import ai_client, embedding_client, m1_answer, m1_observability, m1_retrieval
            from app.database import engine
            from app.document_models import DocumentIndexRun
            from app.embedding_client import embed_texts
            from app.m1_api import build_m1_app
            from app.m1_index import process_pending_indexes
            from app.m1_observability import _TRACE
            from app.m3_index_lifecycle import PipelineProfile
            from app.m4_parent_child import CHUNKER, PROTOCOL
            from app.models import User
            from app.rag_config import EMBEDDING_DIGEST, EMBEDDING_DIMENSION, EMBEDDING_MODEL, INDEX_CHUNK_SIZE, INDEX_OVERLAP

            artifacts.metadata["model"] = models
            artifacts.metadata["isolation"]["model_endpoint"] = os.environ["ORDERFLOW_MODEL_HOST"]
            config = engine.url
            if (config.host, config.port, config.database, config.username, config.password) != (
                    "127.0.0.1", services.database_port, "ce01_lab", "ce01_fixture", services.database_password):
                raise PreflightError("SQLAlchemy engine does not use the owned MySQL instance")
            try:
                deadline = monotonic() + 45
                while True:
                    try:
                        if sa.inspect(engine).get_table_names():
                            raise PreflightError("disposable MySQL schema was not empty")
                        with engine.connect() as connection:
                            mysql_version = connection.exec_driver_sql("SELECT VERSION()").scalar_one()
                        artifacts.metadata["mysql_version"] = mysql_version
                        break
                    except OperationalError:
                        if monotonic() > deadline:
                            raise PreflightError("owned MySQL instance did not become ready") from None
                        sleep(0.4)
                command.upgrade(Config(str(project / "alembic.ini")), "n53c1e2b4010")
                actor_name = f"{case.request.actor}-{artifacts.run_id}"
                with Session(engine) as session, session.begin():
                    actor = User(username=actor_name, hashed_password="disabled-signed-test-identity", role="user")
                    session.add(actor)
                    session.flush()
                    actor_id = actor.id
                secret = token_hex(32)
                bearer = jwt.encode({"sub": str(actor_id), "exp": datetime.now(timezone.utc) + timedelta(minutes=15)},
                                    secret, algorithm="HS256")
                profile = PipelineProfile(parser_version=PROTOCOL, chunker_version=CHUNKER,
                                          collection_name=services.collection, model_name=EMBEDDING_MODEL,
                                          model_digest=EMBEDDING_DIGEST, dimension=EMBEDDING_DIMENSION,
                                          chunk_size=INDEX_CHUNK_SIZE, overlap=INDEX_OVERLAP)
                artifacts.metadata["retrieval"] = {"profile": profile.__dict__, "generation": "M3_PUBLISHED",
                                                   "ranking": "M1 scoped RRF"}
                artifacts.metadata["migration"] = "n53c1e2b4010"

                def embed(_profile, texts):
                    return embed_texts(texts, profile.model_name, profile.model_digest, profile.dimension)

                with local_client(services.vector_origin) as health:
                    version = health.get("/")
                    version.raise_for_status()
                    artifacts.metadata["qdrant_version"] = version.json()["version"]

                with closing(QdrantClient(url=services.vector_origin, timeout=10, trust_env=False)) as vectors:
                    if vectors.get_collections().collections:
                        raise PreflightError("owned Qdrant did not start empty")
                    def publish(run_id):
                        published = process_pending_indexes(engine, root, vectors, embed)
                        if published != {run_id: "PUBLISHED"}:
                            raise BindingError("index worker did not publish the expected run")
                        with Session(engine) as session:
                            return session.get(DocumentIndexRun, run_id).source_processing_run_id

                    instrument = (capture_scoring_telemetry(m1_answer, m1_retrieval, vectors, m1_observability,
                                                            ai_client, embedding_client)
                                  if artifacts.metadata.get("score_version") else nullcontext(None))
                    with instrument as telemetry, capture_attempts(m1_answer, _TRACE) as (observations, disabled_tool):
                        api = build_m1_app(engine, vectors, root, profile, auth_secret=secret,
                                           embed=lambda text: embed(profile, [text])[0], stock=disabled_tool)
                        with serve(api) as origin, local_client(origin, headers={"Authorization": f"Bearer {bearer}"}) as client:
                            artifacts.metadata["isolation"]["m1_http_endpoint"] = origin
                            promoted = (artifacts.metadata.get("replay_binding", {}).get("origin")
                                        not in {None, "FROZEN_CE00"})
                            target = (prepare_target(client, case, actor_id, actor_name, source, publish, promoted=True)
                                      if promoted else prepare_target(client, case, actor_id, actor_name, source, publish))

                            def current():
                                return bind(engine, vectors, profile, dataset.dataset_version, artifacts.run_id, case, target)

                            binding = current()
                            artifacts.save_binding(binding)
                            run_questions(client, case, question, binding, current, observations, artifacts,
                                          telemetry=telemetry)
            finally:
                engine.dispose()
