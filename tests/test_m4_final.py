"""M4-05 regressions for source-preserving rerank and explicit graph routes."""

import pytest

from test_chat_knowledge import create_run, lab, model, setup, state
from app.ai_graph import run_ai_query
from app import m4_final_retrieval
from app.m4_chat_plan import plan_routes
from scripts.score_m4_reranker import permute


def pool():
    return [{"point_id": str(i), "text": f"passage {i}", "source_locator": {"page": i}} for i in range(7)]


def test_only_order_can_change():
    original = pool()

    def rank(_, rows, **kwargs):
        rows[0]["source_locator"]["page"] = 999
        rows[0]["text"] = "generated text"
        return list(reversed(rows))

    result, status, _ = permute("question", original, rank)
    assert status == "valid"
    assert result == list(reversed(original[:5])) + original[5:]
    assert original == pool()


@pytest.mark.parametrize("fault,expected", [("duplicate", "invalid"), ("foreign", "invalid"), ("timeout", "unavailable")])
def test_invalid_or_unavailable_model_preserves_rrf(fault, expected):
    original = pool()

    def rank(_, rows, **kwargs):
        if fault == "timeout":
            raise TimeoutError("fixture")
        rows[1] = rows[0] if fault == "duplicate" else {"point_id": "outside_scope"}
        return rows

    result, status, _ = permute("question", original, rank)
    assert status == expected and result == original


@pytest.mark.parametrize("question,expected", [
    ("LAB-A 的最低备货标准是多少？", ["DOCUMENT"]),
    ("查询 SKU LAB-A 的当前库存", ["AUTO"]),
    ("LAB-A 现在有多少？低于最低备货标准吗？", ["AUTO", "DOCUMENT"]),
])
def test_explicit_routes_use_separate_graph_tools(monkeypatch, setup, question, expected):
    fixture, counts = setup
    create_run(fixture)
    model(monkeypatch, setup, [])
    plans = plan_routes(question, document_id=1)
    assert [plan.mode for plan in plans] == expected
    assert all(plan.document_id == 1 for plan in plans)
    for plan in plans:
        initial = {**state(), "messages": [{"role": "user", "content": question}]}
        result = run_ai_query(initial, engine=fixture.engine, run_id=1, chat_plan=plan)
        assert result["status"] == "SUCCESS"
        tool, = result["tool_results"]
        if plan.mode == "AUTO":
            assert tool["sku"] == "LAB-A" and tool["stock"] == 50
            assert "备货" not in plan.query
        else:
            assert tool["tool_name"] == "search_knowledge_documents"
            assert tool["sources"][0]["document_id"] == 1
            assert tool["evidence"][0]["text"] == "LAB-A最低备货量为20件。"
            assert "当前库存" not in plan.query
    assert counts["mcp"] == int("AUTO" in expected)
    assert counts["embedding"] == int("DOCUMENT" in expected)


def test_no_scope_switch_or_old_query_is_inferred_from_history():
    history = [{"role": "user", "content": "采购表里的 LAB-F-006 对应哪个物料编码？"}]
    plan, = plan_routes("那它的数量是多少？", history, document_id=2)
    assert plan.mode == "DOCUMENT" and plan.query == "LAB-F-006 的数量是多少？" and plan.document_id == 2
    plan, = plan_routes("请查文档3的最低备货量", history, document_id=2)
    assert plan.mode == "CLARIFY" and plan.document_id == 2


@pytest.mark.parametrize("condition", ["next_version", "competing_table", "parent_omitted"])
def test_table_recovery_requires_one_visible_and_current_parent(monkeypatch, condition):
    hit = {"point_id": "row", "document_version_id": 10, "index_run_id": 20, "parent_chunk_id": "table",
           "source_slices": [{"kind": "table"}]}
    parent = {"document_version_id": 10, "index_run_id": 20, "parent_id": "table", "blocks": [{"type": "table"}]}
    result = {"children": [hit], "parent_contexts": [parent], "structural_evidence": []}
    if condition == "competing_table":
        result["parent_contexts"].append({**parent, "parent_id": "other"})
    if condition == "parent_omitted":
        result["parent_contexts"].clear()
    empty = {"children": [], "parent_contexts": [], "structural_evidence": []}
    results = iter((result, empty))
    monkeypatch.setattr(m4_final_retrieval, "search_parent_child", lambda *a, **kw: next(results))
    snapshots = iter(({(10, 20): {"row": "digest"}}, {}))
    monkeypatch.setattr(m4_final_retrieval, "_snapshot", lambda *a: next(snapshots))
    monkeypatch.setattr(m4_final_retrieval, "_load_parent_batch", lambda *a: object())
    monkeypatch.setattr(m4_final_retrieval, "_find_structural_evidence", lambda *a: ("row", {"raw": True}))
    actual = m4_final_retrieval.search_final(None, None, None, None, 1, "续页最后一笔是多少？", [])
    assert actual == (empty if condition == "next_version" else result)
    assert actual["structural_evidence"] == []
