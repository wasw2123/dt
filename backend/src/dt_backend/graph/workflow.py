"""Compile the LangGraph StateGraph for adaptive 2-stage drilldown sessions."""

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from dt_backend.graph.nodes import (
    DocFetcherFn,
    build_graph_nodes,
    route_after_finalize,
    route_after_grade,
    route_after_user_input,
    route_entry_mode,
)
from dt_backend.graph.state import StudyState
from dt_backend.services.llm_client import LLMClient


def compile_study_graph(
    *,
    llm: LLMClient,
    doc_fetcher: DocFetcherFn,
    checkpointer: BaseCheckpointSaver[str],
) -> CompiledStateGraph[StudyState, None, StudyState, StudyState]:
    nodes = build_graph_nodes(llm=llm, doc_fetcher=doc_fetcher)
    builder: StateGraph[StudyState, None, StudyState, StudyState] = StateGraph(StudyState)

    for name, fn in nodes.items():
        builder.add_node(name, fn)

    builder.add_edge(START, "load_concept_and_rag")
    builder.add_conditional_edges(
        "load_concept_and_rag",
        route_entry_mode,
        {
            "brief_explain": "brief_explain",
            "generate_question": "generate_question",
        },
    )
    builder.add_edge("brief_explain", "generate_question")
    builder.add_edge("generate_question", "wait_user_input")
    builder.add_conditional_edges(
        "wait_user_input",
        route_after_user_input,
        {
            "deep_explain_code": "deep_explain_code",
            "deep_explain_fundamental": "deep_explain_fundamental",
            "finalize_concept": "finalize_concept",
            "grade_answer": "grade_answer",
        },
    )
    builder.add_conditional_edges(
        "grade_answer",
        route_after_grade,
        {
            "finalize_concept": "finalize_concept",
            "deep_explain_code": "deep_explain_code",
            "deep_explain_fundamental": "deep_explain_fundamental",
        },
    )
    builder.add_edge("deep_explain_code", "generate_question")
    builder.add_edge("deep_explain_fundamental", "generate_question")
    builder.add_conditional_edges(
        "finalize_concept",
        route_after_finalize,
        {
            "load_concept_and_rag": "load_concept_and_rag",
            "mark_completed": "mark_completed",
        },
    )
    builder.add_edge("mark_completed", END)

    return builder.compile(checkpointer=checkpointer)
