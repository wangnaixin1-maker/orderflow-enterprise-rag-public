"""Check the boundaries of deterministic follow-up planning and retrieval."""

import importlib

import pytest
from sqlalchemy.orm import Session

from app.document_models import DocumentVersion
from app.m3_index_maintenance import disable_document
from test_document_index_task import lab
from test_m3_index_lifecycle import isolated
from test_m3_index_publication import integration
from test_m4_lexical import lexical
from test_m4_parent_child import F02, adapter, prepare, search


@pytest.fixture
def queries(adapter):
    return importlib.import_module("app.m4_query_understanding")


def user(content):
    return {"role": "user", "content": content}


def test_uses_the_last_human_identifier_and_preserves_the_requested_field(queries):
    history = [user("MAT-202 的采购数量是多少？"), user("采购表里的 ｌａｂ－ｆ－００６ 对应哪个物料编码？"),
               {"role": "assistant", "content": "MAT-999 的数量是 999。"}]
    plan = queries.plan_query("那，它的数量是多少？", history)
    assert plan.kind == "entity_followup"
    assert plan.query == "LAB-F-006 的数量是多少？"
    assert plan.identifiers == ("LAB-F-006",)
    assert queries.plan_query("这个物料的供应商是哪家？", history).query == "LAB-F-006 的供应商是哪家？"


@pytest.mark.parametrize("question,history", [
    ("那它的数量是多少？", []),
    ("那它的数量是多少？", [user("MAT-202 和 MAT-206 分别多少？")]),
    ("那它的数量是多少？", [user("MAT-206 多少？"), user("采购规则怎么规定？")]),
    ("那它的数量是多少？", [user("不要查 MAT-206。")]),
    ("那它的数量是多少？", [{"role": "assistant", "content": "MAT-206"}]),
    ("它和 MAT-206 有什么不同？", [user("MAT-202 多少？")]),
    ("MAT-206 和它的区别是什么？", [user("MAT-202 多少？")]),
    ("那它的销量是多少？", [user("MAT-206 是什么？")]),
    ("那已经发货了呢？", [user("怎么查询订单确认时间？")]),
])
def test_ambiguous_or_unsupported_followups_do_not_embed_or_search(queries, monkeypatch, question, history):
    def unexpected(*args, **kwargs):
        pytest.fail("an unresolved question must stop before retrieval")

    monkeypatch.setattr(queries, "search_parent_child", unexpected)
    result = queries.search_with_history(None, None, None, None, 1, question, history, unexpected)
    assert result.status == "clarify" and result.plan.query is None and result.evidence is None


def test_workflow_ellipsis_carries_action_and_replaces_the_condition(queries):
    plan = queries.plan_query("那已经发货了呢？", [user("订单确认之后取消，需要怎么处理？")])
    assert plan.kind == "scenario_followup"
    assert plan.query == "订单已经发货后取消，需要怎么处理？"
    assert plan.identifiers == ()


def test_explicit_current_subject_takes_precedence(queries):
    question = "那 KIT-A-0100 用什么颜色的周转箱？"
    plan = queries.plan_query(question, [user("KIT-A-010 现在用什么颜色？")])
    assert plan.kind == "standalone" and plan.query == question and plan.identifiers == ("KIT-A-0100",)


def test_optional_prior_binding_only_narrows_current_scope(queries, monkeypatch):
    calls = []
    def retrieve(*args, **kwargs):
        calls.append(kwargs["version_ids"])
        return {"children": [{"document_version_id": 11}], "structural_evidence": []}

    monkeypatch.setattr(queries, "search_parent_child", retrieve)
    args = (None, None, None, None, 1)
    history = [user("MAT-206 的物料编码是什么？")]
    assert queries.search_with_history(*args, "那它的数量是多少？", history, str,
                                       version_ids={11, 12}, prior_source_version_id=11).status == "ok"
    assert queries.search_with_history(*args, "那它的数量是多少？", history, str,
                                       version_ids={12}, prior_source_version_id=11).status == "no_evidence"
    assert queries.search_with_history(*args, "MAT-202 的数量是多少？", history, str,
                                       version_ids={12}, prior_source_version_id=11).status == "ok"
    assert calls == [{11}, {12}]


def test_duplicate_identifier_in_multiple_sources_requires_clarification(queries, monkeypatch):
    evidence = {"children": [{"document_version_id": 11}, {"document_version_id": 12}],
                "structural_evidence": [], "parent_contexts": [{"private_to_result": "discard"}]}
    monkeypatch.setattr(queries, "search_parent_child", lambda *args, **kwargs: evidence)
    result = queries.search_with_history(None, None, None, None, 1, "那它的数量是多少？",
                                         [user("MAT-206 的物料编码是什么？")], str)
    assert result.status == "clarify" and result.evidence is None
    assert result.plan.reason == "identifier_matches_multiple_sources"


@pytest.mark.parametrize("retirement", ["new_pending_version", "disabled"])
def test_followup_retrieves_original_row_and_then_obeys_current_publication(
        queries, adapter, integration, monkeypatch, retirement):
    profile, _, status = prepare(integration, adapter, F02)
    assert status == "PUBLISHED"
    direct = search(integration, adapter, profile, monkeypatch, "MAT-206")
    args = (integration.engine, integration.client, integration.directory, profile)
    question = "那它的数量是多少？"
    history = [user("采购表里的 LAB-F-006 对应哪个物料编码？")]
    result = queries.search_with_history(*args, 1, question, history, lambda _: [1., 0., 0.],
                                         version_ids={11}, prior_source_version_id=11)
    assert result.status == "ok"
    child, = result.evidence["children"]
    assert child["point_id"] == direct["children"][0]["point_id"]
    assert child["source_locator"] == direct["children"][0]["source_locator"]
    assert "Quantity: 14" in child["text"] and child["child_page_start"] == 2
    if retirement == "new_pending_version":
        with Session(integration.engine) as session, session.begin():
            version = session.get(DocumentVersion, 11)
            session.add(DocumentVersion(id=30, document_id=version.document_id, version_number=2,
                                        original_filename=version.original_filename, storage_path=version.storage_path,
                                        file_size=version.file_size, sha256=version.sha256, parse_status="PENDING"))
    else:
        assert disable_document(integration.engine, 1, 1)
    result = queries.search_with_history(*args, 1, question, history, lambda _: [1., 0., 0.], version_ids={11, 30})
    assert result.status == "no_evidence"
    assert result.evidence["children"] == result.evidence["parent_contexts"] == []
