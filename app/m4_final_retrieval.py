"""Keep raw RRF ranks while resolving a unique, explicit continuation question."""

from app.m4_fusion import _eligible_payload, _snapshot
from app.m4_lexical import identifier_terms
from app.m4_parent_child import (
    AMBIGUOUS_ROW, CONTINUATION_LAST, _find_structural_evidence, _load_parent_batch, _parent_key, search_parent_child,
)


RANK_FIELDS = {"point_id", "score", "dense_rank", "bm25_rank", "dense_score", "bm25_score",
               "rrf_score", "selection_reason"}


def published_payload(hit):
    return {key: value for key, value in hit.items() if key not in RANK_FIELDS}


def search_final(engine, client, root, profile, user_id, question, query_vector, *, version_ids=None, **settings):
    args = engine, client, root, profile, user_id, question, query_vector
    result = search_parent_child(*args, version_ids=version_ids, **settings)
    text = question.strip()
    if (result["structural_evidence"] or identifier_terms(text) or not CONTINUATION_LAST.search(text)
            or AMBIGUOUS_ROW.search(text)):
        return result

    table_hits = [hit for hit in result["children"] if any(part["kind"] == "table" for part in hit["source_slices"])]
    keys = {_parent_key(hit) for hit in table_hits}
    if len(keys) != 1:
        return result
    key, = keys
    contexts = {(item["document_version_id"], item["index_run_id"], item["parent_id"]): item
                for item in result["parent_contexts"]}
    if key not in contexts or any(other != key and any(block["type"] == "table" for block in item["blocks"])
                                  for other, item in contexts.items()):
        return result

    scope = _snapshot(engine, user_id, profile, version_ids)
    if key[:2] not in scope:
        return search_parent_child(*args, version_ids=version_ids, **settings)
    try:
        batch = _load_parent_batch(engine, root, table_hits[0])
    except (OSError, ValueError, KeyError, TypeError):
        batch = None
    selected = None if batch is None else _find_structural_evidence(
        client, profile, text, (), table_hits, contexts, {key[1]: batch}, scope, user_id,
    )
    current = _snapshot(engine, user_id, profile, version_ids)
    if not all(_eligible_payload(published_payload(hit), hit["point_id"], current, user_id) for hit in result["children"]):
        return search_parent_child(*args, version_ids=version_ids, **settings)
    if selected and _eligible_payload(selected[1], selected[0], current, user_id):
        result["structural_evidence"] = [{
            **selected[1], "point_id": selected[0], "selection_reason": "last_continuation_row",
        }]
    return result
