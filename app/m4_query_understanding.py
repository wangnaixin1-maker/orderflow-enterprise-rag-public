"""Resolve supported follow-ups before retrieving fresh, published Child evidence."""

from dataclasses import dataclass
import re
from typing import Literal

from app.m4_lexical import WIDTH, identifier_terms
from app.m4_parent_child import DEFAULT_CONTEXT_BYTES, search_parent_child


REFERENT = re.compile(r"^(?:那\s*[，,]?\s*)?(?:它|其|这个(?:物料|商品|条目)?|该(?:物料|商品|条目))"
                      r"(?=\s*(?:的|有|是多少|多少|是什么|是否))")
UNRESOLVED = re.compile(r"(?:^|[，,、和与及])\s*(?:那(?:么|就)?\s*[，,]?\s*)?"
                        r"(?:它|其(?=的|有)|这个|那个|该(?:物料|商品|条目))|^(?:那|那么)[，,\s]*")
FIELD_QUESTION = re.compile(r"\s*(?:的\s*)?(?:采购数量|数量|库存量|最低库存|物料编码|商品编号|供应商|周转箱颜色)"
                            r"\s*(?:(?:是|为)?\s*(?:多少|什么|哪家|哪个|哪种颜色)|有哪些)\s*[？?。]?")
SHIPPED = re.compile(r"(?:那(?:么)?\s*[，,]?\s*)?(?:订单)?(?:已经|已)发货(?:了)?[，,\s]*"
                     r"(?:呢|怎么办|怎么处理|如何处理)\s*[？?。]?")
CANCEL = re.compile(r"(?:请问\s*)?订单\s*(?:已经|已)?确认\s*(?:之后|以后|后)\s*取消[，,\s]*"
                    r"(?:需要\s*)?(?:怎么|如何)处理\s*[？?。]?")
UNSAFE_ANTECEDENT = re.compile(r"不要|不查|别查|不是|而是|排除|还是|或者|忽略|改成|假设|如果")


@dataclass(frozen=True)
class QueryPlan:
    kind: Literal["standalone", "entity_followup", "scenario_followup", "clarify"]
    query: str | None
    reason: str
    identifiers: tuple[str, ...] = ()


@dataclass(frozen=True)
class QueryResult:
    plan: QueryPlan
    status: Literal["ok", "no_evidence", "clarify"]
    evidence: dict | None


def _previous_question(history):
    for message in reversed(history):
        if message.get("role") == "user":
            content = message.get("content")
            return content.strip().translate(WIDTH) if isinstance(content, str) else ""
    return ""


def plan_query(question, history=()):
    """Use only the latest prior human question from the current conversation."""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("a nonempty question is required")
    original = question.strip()
    text = original.translate(WIDTH)
    terms = identifier_terms(text)
    referent = REFERENT.match(text)
    if referent:
        field = text[referent.end():]
        if terms or not FIELD_QUESTION.fullmatch(field):
            return QueryPlan("clarify", None, "unsupported_entity_reference")
        previous = _previous_question(history)
        candidates = identifier_terms(previous)
        if len(candidates) > 1:
            return QueryPlan("clarify", None, "multiple_prior_identifiers")
        if not candidates or UNSAFE_ANTECEDENT.search(previous) or UNRESOLVED.search(previous):
            return QueryPlan("clarify", None, "missing_unambiguous_antecedent")
        code, = candidates
        query = f"{code} {field.strip().rstrip('?。')}？"
        return QueryPlan("entity_followup", query, "single_prior_identifier", candidates)
    if SHIPPED.fullmatch(text):
        if CANCEL.fullmatch(_previous_question(history)):
            return QueryPlan("scenario_followup", "订单已经发货后取消，需要怎么处理？", "prior_order_cancellation")
        return QueryPlan("clarify", None, "missing_cancellation_scenario")
    if UNRESOLVED.search(text):
        # A leading discourse marker is harmless when the current question names the subject.
        without_prefix = re.sub(r"^那(?:么)?[，,\s]*", "", text)
        if not terms or UNRESOLVED.search(without_prefix):
            return QueryPlan("clarify", None, "unsupported_context_reference")
    return QueryPlan("standalone", original, "explicit_current_question", terms)


def search_with_history(engine, client, root, profile, user_id, question, history, embed, *,
                        version_ids=None, prior_source_version_id=None, limit=5,
                        parent_budget_bytes=DEFAULT_CONTEXT_BYTES):
    """Keep the caller's scope and optionally narrow to a server-confirmed prior version."""
    plan = plan_query(question, history)
    if plan.query is None:
        return QueryResult(plan, "clarify", None)
    if plan.kind != "standalone" and prior_source_version_id is not None:
        if type(prior_source_version_id) is not int or prior_source_version_id <= 0:
            raise ValueError("invalid prior source version")
        prior = {prior_source_version_id}
        version_ids = prior if version_ids is None else prior.intersection(version_ids)
        if not version_ids:
            return QueryResult(plan, "no_evidence", None)
    evidence = search_parent_child(engine, client, root, profile, user_id, plan.query, embed(plan.query),
                                   version_ids=version_ids, limit=limit, parent_budget_bytes=parent_budget_bytes)
    if plan.kind == "entity_followup":
        versions = {hit["document_version_id"] for hit in evidence["children"]}
        if len(versions) > 1:
            plan = QueryPlan("clarify", None, "identifier_matches_multiple_sources")
            return QueryResult(plan, "clarify", None)
    status = "ok" if evidence["children"] or evidence["structural_evidence"] else "no_evidence"
    return QueryResult(plan, status, evidence)
