# 文件用途：构建 LangGraph 检索图，串联初检、相关性判断、问题改写和扩展检索。

from typing import Literal, TypedDict

from langgraph.graph import END, StateGraph
from pydantic import BaseModel, Field

from backend.core.config import get_settings
from backend.core.logging import get_logger
from backend.infra.llm import get_chat_model
from backend.rag.context import emit_rag_step
from backend.rag.retriever import (
    generate_hypothetical_document,
    retrieve_documents,
    step_back_expand,
)

logger = get_logger(__name__)


# 在评分模型配置完整时获取相关性评分器，否则返回空值。
def _get_grader_model():
    settings = get_settings()
    if not settings.ark_api_key.get_secret_value() or not settings.grade_model:
        return None
    return get_chat_model("grader")


# 在配置可用时获取查询改写策略选择模型。
def _get_router_model():
    settings = get_settings()
    if not settings.ark_api_key.get_secret_value() or not settings.model:
        return None
    return get_chat_model("router")


# 大模型输出回答之前，判断检索出来的资料与用户问题的相关性
GRADE_PROMPT = (
    "You are a grader assessing relevance of a retrieved document to a user question. \n "
    "Here is the retrieved document: \n\n {context} \n\n"
    "Here is the user question: {question} \n"
    "If the document contains keyword(s) or semantic meaning related to the user question, grade it as relevant. \n"
    "Give a binary score 'yes' or 'no' score to indicate whether the document is relevant to the question."
)


# 数据验证模型 pydantic
# 相关性评分的结构化输出，采用二元评分。
class GradeDocuments(BaseModel):
    """Grade documents using a binary score for relevance check."""

    binary_score: str = Field(
        description="Relevance score: 'yes' if relevant, or 'no' if not relevant"
    )


# 查询扩展策略的结构化选择结果。
class RewriteStrategy(BaseModel):
    """Choose a query expansion strategy."""

    # 用来限制大模型只能输出三种策略之一
    strategy: Literal["step_back", "hyde", "complex"]


class RAGState(TypedDict):
    """定义状态结构----表示整个图上的节点共享这些状态"""

    # 用户的原始问题，整个检索流程保持可追溯。
    question: str
    # 当前检索查询，初始时与原问题相同。
    query: str
    # 格式化后的证据文本，供相关性判断与回答生成使用。
    context: str
    # 当前选中的文档分块及其排名和来源元数据。
    docs: list[dict]
    # 相关性评分决定的后续节点。
    route: str | None
    # 选中的退步、假设文档或组合扩展策略。
    expansion_type: str | None
    expanded_query: str | None
    step_back_question: str | None
    step_back_answer: str | None
    hypothetical_doc: str | None
    # 贯穿初检与扩展阶段的诊断信息。
    rag_trace: dict | None


# 将分块整理为带文件名、页码和编号的模型上下文文本。
def _format_docs(docs: list[dict]) -> str:
    if not docs:
        return ""
    chunks = []
    for i, doc in enumerate(docs, 1):
        source = doc.get("filename", "Unknown")
        page = doc.get("page_number", "N/A")
        text = doc.get("text", "")
        chunks.append(f"[{i}] {source} (Page {page}):\n{text}")
    return "\n\n---\n\n".join(chunks)


# 执行原问题初检，输出进度并初始化本轮检索追踪。
def retrieve_initial(state: RAGState) -> RAGState:
    query = state["question"]
    emit_rag_step("🔍", "正在检索知识库...", f"查询: {query[:50]}")
    # 1. 使用原问题召回候选，并获取重排和合并元数据。
    retrieved = retrieve_documents(query, top_k=5)
    results = retrieved.get("docs", [])
    retrieve_meta = retrieved.get("meta", {})
    context = _format_docs(results)
    emit_rag_step(
        "🧱",
        "三级分块检索",
        (
            f"叶子层 L{retrieve_meta.get('leaf_retrieve_level', 3)} 召回，"
            f"候选 {retrieve_meta.get('candidate_k', 0)}"
        ),
    )
    emit_rag_step(
        "🧩",
        "Auto-merging 合并",
        (
            f"启用: {bool(retrieve_meta.get('auto_merge_enabled'))}，"
            f"应用: {bool(retrieve_meta.get('auto_merge_applied'))}，"
            f"替换片段: {retrieve_meta.get('auto_merge_replaced_chunks', 0)}"
        ),
    )
    emit_rag_step(
        "✅",
        f"检索完成，找到 {len(results)} 个片段",
        f"模式: {retrieve_meta.get('retrieval_mode', 'hybrid')}",
    )
    # 2. 保存初检证据与各处理阶段的状态，后续节点在此基础上补充。
    rag_trace = {
        "tool_used": True,
        "tool_name": "search_knowledge_base",
        "query": query,
        "expanded_query": query,
        "retrieved_chunks": results,
        "initial_retrieved_chunks": results,
        "retrieval_stage": "initial",
        "rerank_enabled": retrieve_meta.get("rerank_enabled"),
        "rerank_applied": retrieve_meta.get("rerank_applied"),
        "rerank_model": retrieve_meta.get("rerank_model"),
        "rerank_endpoint": retrieve_meta.get("rerank_endpoint"),
        "rerank_error": retrieve_meta.get("rerank_error"),
        "retrieval_mode": retrieve_meta.get("retrieval_mode"),
        "retrieval_error": retrieve_meta.get("retrieval_error"),
        "auto_merge_error": retrieve_meta.get("auto_merge_error"),
        "candidate_k": retrieve_meta.get("candidate_k"),
        "leaf_retrieve_level": retrieve_meta.get("leaf_retrieve_level"),
        "auto_merge_enabled": retrieve_meta.get("auto_merge_enabled"),
        "auto_merge_applied": retrieve_meta.get("auto_merge_applied"),
        "auto_merge_threshold": retrieve_meta.get("auto_merge_threshold"),
        "auto_merge_replaced_chunks": retrieve_meta.get("auto_merge_replaced_chunks"),
        "auto_merge_steps": retrieve_meta.get("auto_merge_steps"),
    }
    return {
        "query": query,
        "docs": results,
        "context": context,
        "rag_trace": rag_trace,
    }


# 判断检索上下文是否相关，决定结束检索或进入问题改写。
def grade_documents_node(state: RAGState) -> RAGState:
    rag_trace = state.get("rag_trace", {}) or {}
    score = "unknown"
    skip_grading = not state.get("docs") and bool(rag_trace.get("retrieval_error"))
    if not skip_grading:
        try:
            grader = _get_grader_model()
            if grader is not None:
                emit_rag_step("📊", "正在评估文档相关性...")
                prompt = GRADE_PROMPT.format(
                    question=state["question"], context=state.get("context", "")
                )
                response = grader.with_structured_output(GradeDocuments).invoke(
                    [{"role": "user", "content": prompt}]
                )
                value = getattr(response, "binary_score", None)
                if isinstance(value, str) and value.strip().lower() in {"yes", "no"}:
                    score = value.strip().lower()
        except Exception:
            logger.exception("相关性评分失败，保留已有检索结果")
    # 只有明确判定不相关时才扩展查询；可选评分器缺失或故障时沿用证据。
    route = "rewrite_question" if score == "no" else "generate_answer"
    if score == "yes":
        emit_rag_step("✅", "文档相关性评估通过", f"评分: {score}")
    elif score == "no":
        emit_rag_step("⚠️", "文档相关性不足，将重写查询", f"评分: {score}")
    else:
        emit_rag_step("⚠️", "跳过相关性评分，沿用检索结果")
    grade_update = {
        "grade_score": score,
        "grade_route": route,
        "rewrite_needed": route == "rewrite_question",
    }
    rag_trace.update(grade_update)
    return {"route": route, "rag_trace": rag_trace}


# 选择退步、假设文档或组合策略，生成扩展检索所需输入。
def rewrite_question_node(state: RAGState) -> RAGState:
    question = state["question"]
    emit_rag_step("✏️", "正在重写查询...")
    router = _get_router_model()
    strategy = "step_back"
    if router:
        prompt = (
            "请根据用户问题选择最合适的查询扩展策略，仅输出策略名。\n"
            "- step_back：包含具体名称、日期、代码等细节，需要先理解通用概念的问题。\n"
            "- hyde：模糊、概念性、需要解释或定义的问题。\n"
            "- complex：多步骤、需要分解或综合多种信息的复杂问题。\n"
            f"用户问题：{question}"
        )
        try:
            decision = router.with_structured_output(RewriteStrategy).invoke(
                [{"role": "user", "content": prompt}]
            )
            strategy = decision.strategy
        except Exception:
            strategy = "step_back"

    expanded_query = question
    step_back_question = ""
    step_back_answer = ""
    hypothetical_doc = ""

    if strategy in ("step_back", "complex"):
        emit_rag_step("🧠", f"使用策略: {strategy}", "生成退步问题")
        step_back = step_back_expand(question)
        step_back_question = step_back.get("step_back_question", "")
        step_back_answer = step_back.get("step_back_answer", "")
        expanded_query = step_back.get("expanded_query", question)

    if strategy in ("hyde", "complex"):
        emit_rag_step("📝", "HyDE 假设性文档生成中...")
        hypothetical_doc = generate_hypothetical_document(question)

    rag_trace = state.get("rag_trace", {}) or {}
    rag_trace.update(
        {
            "rewrite_strategy": strategy,
            "rewrite_query": expanded_query,
        }
    )

    return {
        "expansion_type": strategy,
        "expanded_query": expanded_query,
        "step_back_question": step_back_question,
        "step_back_answer": step_back_answer,
        "hypothetical_doc": hypothetical_doc,
        "rag_trace": rag_trace,
    }


# 汇总各扩展策略的检索结果，去重并合并错误与追踪统计。
def retrieve_expanded(state: RAGState) -> RAGState:
    strategy = state.get("expansion_type") or "step_back"
    emit_rag_step("🔄", "使用扩展查询重新检索...", f"策略: {strategy}")
    # 1. 暂存假设文档与退步查询两路召回，稍后统一去重。
    results: list[dict] = []
    rerank_applied_any = False
    rerank_enabled_any = False
    rerank_model = None
    rerank_endpoint = None
    # 分别记录各路重排错误，避免成功路径覆盖失败信息。
    rerank_errors = []
    retrieval_errors = []
    merge_errors = []
    retrieval_mode = None
    candidate_k = None
    leaf_retrieve_level = None
    auto_merge_enabled = None
    auto_merge_applied = False
    auto_merge_threshold = None
    auto_merge_replaced_chunks = 0
    auto_merge_steps = 0

    branches: list[tuple[str, str, str]] = []
    if strategy in ("hyde", "complex"):
        hypothetical_doc = state.get("hypothetical_doc") or generate_hypothetical_document(
            state["question"]
        )
        branches.append(("hyde", "HyDE 三级检索", hypothetical_doc))
    if strategy in ("step_back", "complex"):
        expanded_query = state.get("expanded_query") or state["question"]
        branches.append(("step_back", "Step-back 三级检索", expanded_query))

    for branch_name, step_label, branch_query in branches:
        retrieved = retrieve_documents(branch_query, top_k=5)
        results.extend(retrieved.get("docs", []))
        meta = retrieved.get("meta", {})
        if meta.get("retrieval_error"):
            retrieval_errors.append(f"{branch_name}:{meta['retrieval_error']}")
        if meta.get("auto_merge_error"):
            merge_errors.append(f"{branch_name}:{meta['auto_merge_error']}")
        if meta.get("rerank_error"):
            rerank_errors.append(f"{branch_name}:{meta['rerank_error']}")
        emit_rag_step(
            "🧱",
            step_label,
            (
                f"L{meta.get('leaf_retrieve_level', 3)} 召回，"
                f"候选 {meta.get('candidate_k', 0)}，"
                f"合并替换 {meta.get('auto_merge_replaced_chunks', 0)}"
            ),
        )
        rerank_applied_any = rerank_applied_any or bool(meta.get("rerank_applied"))
        rerank_enabled_any = rerank_enabled_any or bool(meta.get("rerank_enabled"))
        rerank_model = rerank_model or meta.get("rerank_model")
        rerank_endpoint = rerank_endpoint or meta.get("rerank_endpoint")
        retrieval_mode = retrieval_mode or meta.get("retrieval_mode")
        candidate_k = candidate_k or meta.get("candidate_k")
        leaf_retrieve_level = leaf_retrieve_level or meta.get("leaf_retrieve_level")
        if auto_merge_enabled is None:
            auto_merge_enabled = meta.get("auto_merge_enabled")
        auto_merge_applied = auto_merge_applied or bool(meta.get("auto_merge_applied"))
        auto_merge_threshold = auto_merge_threshold or meta.get("auto_merge_threshold")
        auto_merge_replaced_chunks += int(meta.get("auto_merge_replaced_chunks") or 0)
        auto_merge_steps += int(meta.get("auto_merge_steps") or 0)

    deduped = []
    # 2. 按文件、页码和正文联合去重，保留各路结果首次出现的顺序。
    seen = set()
    for item in results:
        key = (item.get("filename"), item.get("page_number"), item.get("text"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)

    # 扩展阶段可能合并了多路召回（如 hyde + step_back），
    # 这里统一重排展示名次，避免出现 1,2,3,4,5,4,5 这类重复名次。
    for idx, item in enumerate(deduped, 1):
        item["rrf_rank"] = idx

    # 3. 用去重后的证据重新构造上下文，并汇总完整追踪。
    context = _format_docs(deduped)
    emit_rag_step("✅", f"扩展检索完成，共 {len(deduped)} 个片段")
    rag_trace = state.get("rag_trace", {}) or {}
    rag_trace.update(
        {
            "expanded_query": state.get("expanded_query") or state["question"],
            "step_back_question": state.get("step_back_question", ""),
            "step_back_answer": state.get("step_back_answer", ""),
            "hypothetical_doc": state.get("hypothetical_doc", ""),
            "expansion_type": strategy,
            "retrieved_chunks": deduped,
            "expanded_retrieved_chunks": deduped,
            "retrieval_stage": "expanded",
            "rerank_enabled": rerank_enabled_any,
            "rerank_applied": rerank_applied_any,
            "rerank_model": rerank_model,
            "rerank_endpoint": rerank_endpoint,
            "rerank_error": "; ".join(rerank_errors) if rerank_errors else None,
            "retrieval_mode": retrieval_mode,
            "retrieval_error": "; ".join(retrieval_errors) or None,
            "auto_merge_error": "; ".join(merge_errors) or None,
            "candidate_k": candidate_k,
            "leaf_retrieve_level": leaf_retrieve_level,
            "auto_merge_enabled": auto_merge_enabled,
            "auto_merge_applied": auto_merge_applied,
            "auto_merge_threshold": auto_merge_threshold,
            "auto_merge_replaced_chunks": auto_merge_replaced_chunks,
            "auto_merge_steps": auto_merge_steps,
        }
    )
    return {"docs": deduped, "context": context, "rag_trace": rag_trace}


# 声明检索节点、条件路由与结束边，编译可执行的检索图。
def build_rag_graph():
    graph = StateGraph(RAGState)
    graph.add_node("retrieve_initial", retrieve_initial)
    graph.add_node("grade_documents", grade_documents_node)
    graph.add_node("rewrite_question", rewrite_question_node)
    graph.add_node("retrieve_expanded", retrieve_expanded)

    graph.set_entry_point("retrieve_initial")
    graph.add_edge("retrieve_initial", "grade_documents")
    graph.add_conditional_edges(
        "grade_documents",
        lambda state: state.get("route"),
        {
            "generate_answer": END,
            "rewrite_question": "rewrite_question",
        },
    )
    graph.add_edge("rewrite_question", "retrieve_expanded")
    graph.add_edge("retrieve_expanded", END)
    return graph.compile()


rag_graph = build_rag_graph()


# 初始化单次问题的图状态，并同步运行检索流水线。
def run_rag_graph(question: str) -> dict:
    return rag_graph.invoke(
        {
            "question": question,
            "query": question,
            "context": "",
            "docs": [],
            "route": None,
            "expansion_type": None,
            "expanded_query": None,
            "step_back_question": None,
            "step_back_answer": None,
            "hypothetical_doc": None,
            "rag_trace": None,
        }
    )
