"""Independent CE-01 assertions for one authorized PDF table case."""
import re


def valid_cell_citation(binding, anchor, expected_value, proof, citation, evidence):
    evidence_id = citation.get("evidence_id")
    observed = evidence.get(evidence_id, {}) if isinstance(evidence_id, str) else {}
    point = next((item for item in binding.points if item.point_id == observed.get("point_id")), None)
    source = {"document_id": binding.document_id, "document_version_id": binding.version_id,
              "version_number": binding.version_number, "index_run_id": binding.index_run_id}
    expected_proof = {"kind": "table", "block_id": binding.block_id, "row_index": anchor.row,
                      "column_index": anchor.column, "quote": expected_value, "evidence_id": evidence_id}
    location = citation.get("location")
    spans = location.get("spans") if isinstance(location, dict) else None
    return bool(
        point and all(type(citation.get(k)) is int and citation[k] == observed.get(k) == v for k, v in source.items())
        and citation.get("chunk_id") == observed.get("chunk_id") == point.chunk_id
        and observed.get("payload_sha256") == point.payload_sha256 and citation.get("pages") == [anchor.page]
        and location == observed.get("location") and isinstance(spans, list)
        and all(span in spans for span in binding.cell_locator["spans"])
        and proof == expected_proof and type(proof["row_index"]) is int and type(proof["column_index"]) is int
    )


def score(case, question, binding, response, observation, history, original_hash, publication_current):
    anchor, = case.evidence
    expected, = case.answer.claims
    result = response.body
    evidence = observation.get("evidence", {})
    route = observation.get("route")
    tool_calls = observation.get("tool_calls")
    claims = result.get("claims", [])
    citations = result.get("citations", [])
    claim = claims[0] if isinstance(claims, list) and len(claims) == 1 and isinstance(claims[0], dict) else {}
    proofs = claim.get("evidence")
    proof = proofs[0] if isinstance(proofs, list) and len(proofs) == 1 and isinstance(proofs[0], dict) else {}
    citation = (citations[0] if isinstance(citations, list) and len(citations) == 1
                and isinstance(citations[0], dict) else {})
    evidence_id = citation.get("evidence_id")
    observed = evidence.get(evidence_id, {}) if isinstance(evidence_id, str) else {}
    citation_valid = valid_cell_citation(binding, anchor, expected.value, proof, citation, evidence)
    # M1 publishes a deterministic table answer. A full-match also catches dates
    # inserted into prose while the structured claims remain unchanged.
    quantity = re.escape(expected.value)
    sku = re.escape(anchor.row_values[2])
    cited_id = re.escape(evidence_id) if isinstance(evidence_id, str) else ""
    sentence = rf"{sku} 的采购数量为 {quantity}。 \[{cited_id}\]\s*当前依据无法确认预计到货日期。"
    answer = result.get("answer")
    answer_valid = isinstance(answer, str) and bool(re.fullmatch(sentence, answer))
    history_valid = (isinstance(history, list) and len(history) == 2 and all(isinstance(row, dict) for row in history)
                     and history[0].get("role") == "user" and history[0].get("content") == question
                     and history[1].get("role") == "assistant" and history[1].get("content") == answer
                     and history[1].get("result") == result)
    checks = {
        "http": response.status == case.publication.http_status,
        "sse": response.transport == "sync" or (response.events == case.publication.stream_events
                                                and response.stream_text == answer and response.stream_verified),
        "route": route == case.route,
        "tools": tool_calls == len(case.tools) and result.get("tools") == [],
        "status": result.get("answer_status") == case.answer.status,
        "claims": (claim.get("field"), claim.get("value")) == (expected.field, expected.value),
        "missing_fields": result.get("missing_fields") == case.answer.missing_fields,
        "answer_text": answer_valid,
        "evidence": citation_valid,
        "history": history_valid == case.publication.history_visible,
        "source_hash": original_hash == anchor.source.sha256,
        "source_current": publication_current,
    }
    failures = [key for key, ok in checks.items() if not ok]
    if not response.trace_id or (response.status == case.publication.http_status and not observation):
        state = "UNSCORABLE"
        failures.insert(0, "trace")
    else:
        state = "FAIL" if failures else "PASS"
    return {"status": state, "checks": checks, "failed_stages": failures, "expected_route": case.route,
            "actual_route": route, "expected_claims": [{"field": expected.field, "value": expected.value}],
            "actual_claims": [{"field": claim.get("field"), "value": claim.get("value")}] if claim else [],
            "expected_missing_fields": case.answer.missing_fields, "actual_missing_fields": result.get("missing_fields"),
            "expected_evidence": {"anchor": anchor.key, "page": anchor.page, "row": anchor.row, "column": anchor.column},
            "actual_evidence": {"evidence_id": evidence_id, "pages": citation.get("pages"),
                                "chunk_id": citation.get("chunk_id"), "row": proof.get("row_index"),
                                "column": proof.get("column_index"), "point_id": observed.get("point_id"),
                                "version_id": citation.get("document_version_id"), "run_id": citation.get("index_run_id")},
            "citation_valid": citation_valid, "publication_status": result.get("answer_status"),
            "history_consistent": history_valid, "observed_tool_calls": tool_calls}
