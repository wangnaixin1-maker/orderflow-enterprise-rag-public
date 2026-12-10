"""Isolated, published-candidate retrieval with exact business identifiers."""

import re

from qdrant_client import models
from qdrant_client.http.exceptions import ApiException
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app import m3_index_publication as publication
from app.m3_index_lifecycle import fail_execution
from app.rag_ingest import build_document_chunks
from app.rag_service import fuse_retrieval_hits


CHUNKER_VERSION = "character-v1-m4-lexical-v1"
ID_FIELD = "identifiers"
BIGRAM_FIELD = "lexical_bigrams"
IDENTIFIER = re.compile(
    r"(?<![A-Z0-9_-])(?:KIT|SKU|LAB|MAT)-[A-Z0-9]+(?:-[A-Z0-9]+)*(?![A-Z0-9_-])",
    re.IGNORECASE | re.ASCII,
)
WIDTH = str.maketrans({**{code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)},
                       0x2010: ord("-"), 0x2011: ord("-")})
LEXEME = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+|[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")


def _identifier_spans(text):
    return [(match.start(), match.end(), match.group().upper()) for match in IDENTIFIER.finditer(text.translate(WIDTH))]


def identifier_terms(text):
    return tuple(dict.fromkeys(value for _, _, value in _identifier_spans(text)))


def bigram_text(text):
    tokens = []
    for match in LEXEME.finditer(text.translate(WIDTH)):
        word = match.group().lower()
        if word[0].isascii() or len(word) == 1:
            tokens.append(word)
        else:
            tokens.extend(word[i:i + 2] for i in range(len(word) - 1))
    return " ".join(tokens)


def lexical_chunks(parsed, profile):
    chunks = build_document_chunks(parsed, profile.chunk_size, profile.overlap)
    locations = [_identifier_spans(segment["text"]) for segment in parsed["segments"]]
    for chunk in chunks:
        terms = (code for start, end, code in locations[chunk["segment_index"] - 1]
                 if chunk["start_char"] <= start and end <= chunk["end_char"])
        chunk[ID_FIELD] = list(dict.fromkeys(terms))
        chunk[BIGRAM_FIELD] = bigram_text(chunk["text"])
    return chunks


def create_lexical_indexes(client, collection):
    client.create_payload_index(collection, ID_FIELD, models.PayloadSchemaType.KEYWORD, wait=True)
    client.create_payload_index(collection, BIGRAM_FIELD, models.TextIndexParams(
        type=models.TextIndexType.TEXT, tokenizer=models.TokenizerType.WHITESPACE, scoring=True, lowercase=True,
    ), wait=True)


def process_lexical_candidate(engine, client, embed, execution, parsed):
    """Precompute lexical fields before the existing M3 manifest seals the payload."""
    profile = execution.profile
    if profile.chunker_version != CHUNKER_VERSION:
        raise ValueError("candidate was not pinned to the M4 lexical protocol")
    try:
        chunks = lexical_chunks(parsed, profile)
        if chunks:
            prepared = publication._prepare_manifest(engine, execution, chunks)
            if prepared is None:
                return "STALE"
            payloads, manifest, digest = prepared
            publication._write(engine, execution, client, embed, payloads)
            for attempt in range(2):
                publication._verify(engine, execution, client, manifest)
                try:
                    return "PUBLISHED" if publication._publish(engine, execution, digest) else "STALE"
                except DBAPIError:
                    if publication._committed(engine, execution.candidate.run_id, digest):
                        return "PUBLISHED"
                    if attempt:
                        raise
        code, retryable = "EMPTY_GENERATION", False
    except publication.CandidateLost:
        return "STALE"
    except (ApiException, publication.VerificationFailed, ValueError, RuntimeError):
        code, retryable = "LEXICAL_PIPELINE_ERROR", True
    with Session(engine) as session, session.begin():
        fail_execution(session, execution, code, retryable=retryable)
    return "REJECTED"


def _match(key, value):
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def _scoped_generations(engine, user_id, profile, version_ids):
    return [g for g in publication.published_generations(engine, user_id)
            if g.profile == profile and (version_ids is None or g.version_id in version_ids)]


def _round_robin(hit_lists, limit):
    merged = {}
    for index in range(max(map(len, hit_lists), default=0)):
        for hits in hit_lists:
            if index < len(hits):
                hit = hits[index]
                merged.setdefault(hit["point_id"], hit)
    return list(merged.values())[:limit]


def search_lexical_hybrid(engine, client, profile, user_id, question, query_vector, *,
                          version_ids=None, limit=20, use_bigrams=False):
    """Rank exact referents independently, with no fallback for a missing identifier."""
    if profile.chunker_version != CHUNKER_VERSION or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("invalid lexical retrieval profile or limit")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("a nonempty question is required")
    terms = identifier_terms(question)
    empty = {"dense": [], "bm25": [], "rrf": [], "by_identifier": {code: [] for code in terms},
             "missing_identifiers": list(terms)}
    generations = _scoped_generations(engine, user_id, profile, version_ids)
    if not generations:
        return empty
    if query_vector is None or len(query_vector) != profile.dimension:
        raise ValueError("query embedding dimension differs from the publication profile")
    pairs = {(g.version_id, g.run_id) for g in generations}
    pair_filters = [models.Filter(must=[_match("document_version_id", version), _match("index_run_id", run)])
                    for version, run in sorted(pairs)]
    field = BIGRAM_FIELD if use_bigrams else "text"
    lexical_query = bigram_text(question) if use_bigrams else question.strip()
    terms_or_general = terms or (None,)
    requests, slots = [], []
    for code in terms_or_general:
        conditions = [_match("user_id", user_id)]
        if code is not None:
            conditions.append(_match(ID_FIELD, code))
        scope = models.Filter(must=conditions, should=pair_filters)
        requests.append(models.QueryRequest(query=list(query_vector), filter=scope, limit=limit, with_payload=True))
        slots.append((code, "dense"))
        if lexical_query:
            requests.append(models.QueryRequest(query=models.TextQuery(text=lexical_query), using=field,
                                                filter=scope, limit=limit, with_payload=True))
            slots.append((code, "bm25"))
    responses = client.query_batch_points(profile.collection_name, requests=requests)
    if len(responses) != len(slots):
        raise RuntimeError("Qdrant returned a mismatched query batch")
    scoped_points = []
    for response in responses:
        for hit in response.points:
            payload = hit.payload or {}
            if ((payload.get("document_version_id"), payload.get("index_run_id")) in pairs
                    and payload.get("user_id") == user_id):
                scoped_points.append(hit)
    # Fresh SQL and manifest validation use raw payloads, before scores are added.
    verified = {id(hit) for hit in publication.recheck_published_hits(
        engine, user_id, profile.collection_name, scoped_points,
    )}
    grouped = {code: {"dense": [], "bm25": []} for code in terms_or_general}
    for response, (code, mode) in zip(responses, slots, strict=True):
        for hit in response.points:
            if id(hit) in verified and (code is None or code in hit.payload.get(ID_FIELD, [])):
                hits = grouped[code][mode]
                hits.append({**hit.payload, "point_id": str(hit.id), "score": hit.score})
        if mode == "bm25":
            grouped[code][mode].sort(key=lambda hit: (-hit["score"], hit["chunk_id"]))
    fused = {code: fuse_retrieval_hits(grouped[code]["dense"], grouped[code]["bm25"], limit)
             for code in terms_or_general}
    return {
        "dense": _round_robin([value["dense"] for value in grouped.values()], limit),
        "bm25": _round_robin([value["bm25"] for value in grouped.values()], limit),
        "rrf": _round_robin(list(fused.values()), limit),
        "by_identifier": {code: fused[code] for code in terms},
        "missing_identifiers": [code for code in terms if not fused[code]],
    }
