"""封装 Tavily 搜索与网页提取，维护请求内的来源编号、引用和工具预算。"""

import ipaddress
import json
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from urllib.parse import urlsplit, urlunsplit

import httpx
from langchain_core.tools import tool

from backend.core.config import get_settings
from backend.rag.context import emit_rag_step


@dataclass
class WebContext:
    enabled: bool
    # 本次请求的来源编号到网页元数据映射。
    sources: dict = field(default_factory=dict)
    # 已领取的联网工具调用次数。
    calls: int = 0
    fetch_bytes: int = 0
    # 回答结束后关闭工具上下文，拒绝迟到调用。
    closed: bool = False
    lock: Lock = field(default_factory=Lock)


_context: ContextVar[WebContext | None] = ContextVar("web_research_context", default=None)


# 为当前请求建立独立的联网状态，并记录是否允许使用联网工具。
def begin(enabled: bool = False) -> WebContext:
    state = WebContext(enabled)
    _context.set(state)
    return state


# 取得当前请求的联网状态，尚未初始化时创建默认状态。
def current() -> WebContext | None:
    return _context.get()


# 判断联网配置与服务密钥是否齐备。
def enabled() -> bool:
    s = get_settings()
    return s.web_research_enabled and bool(s.tavily_api_key.get_secret_value())


# 在线程锁保护下占用一次联网工具调用预算。
def claim() -> WebContext:
    state = current()
    if state is None or not state.enabled or state.closed:
        raise ValueError("WEB_RESEARCH_NOT_ENABLED")
    if not enabled():
        raise ValueError("WEB_RESEARCH_NOT_CONFIGURED")
    with state.lock:
        if state.calls >= get_settings().web_max_calls:
            raise ValueError("WEB_CALL_BUDGET_EXHAUSTED")
        state.calls += 1
    return state


# 调用指定 Tavily 接口，并将网络或响应错误转换为稳定错误。
def call(endpoint: str, payload: dict) -> dict:
    settings = get_settings()
    try:
        with httpx.Client(timeout=settings.web_timeout_seconds) as client:
            with client.stream(
                "POST",
                "https://api.tavily.com/" + endpoint,
                headers={"Authorization": "Bearer " + settings.tavily_api_key.get_secret_value()},
                json=payload,
            ) as response:
                response.raise_for_status()
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > 1024 * 1024:
                        raise ValueError("WEB_RESPONSE_TOO_LARGE")
        result = json.loads(data)
        if not isinstance(result, dict):
            raise ValueError("WEB_INVALID_RESPONSE")
        return result
    except (httpx.HTTPError, UnicodeError, json.JSONDecodeError):
        raise ValueError("WEB_" + endpoint.upper() + "_UNAVAILABLE") from None


# 规范化公开网页地址并拒绝不适合作为公开来源的地址。
def canonical_url(raw) -> str | None:
    try:
        if not isinstance(raw, str) or re.search(r"[\x00-\x20<>\\]", raw):
            return None
        url = urlsplit(raw)
        if (
            url.scheme not in {"https", "http"}
            or not url.hostname
            or url.username
            or url.password
            or url.hostname.lower() in {"localhost", "localhost.localdomain"}
        ):
            return None
        try:
            if not ipaddress.ip_address(url.hostname).is_global:
                return None
        except ValueError:
            pass
        return urlunsplit((url.scheme, url.netloc, url.path, url.query, ""))
    except (ValueError, TypeError):
        return None


# 检索公开网页、规范化并去重来源，为本请求登记短来源编号。
def search(query: str, max_results: int = 3) -> dict:
    state = claim()
    if (
        not query.strip()
        or len(query) > 1000
        or re.search(r"(?:sk-|tvly-)[A-Za-z0-9_-]{12,}", query)
    ):
        raise ValueError("WEB_QUERY_INVALID")
    count = min(max(int(max_results), 1), get_settings().web_max_results)
    emit_rag_step("🌐", "正在联网搜索")
    response = call(
        "search",
        {
            "query": query,
            "max_results": count,
            "search_depth": "basic",
            "include_answer": False,
            "include_raw_content": False,
        },
    )
    results = response.get("results")
    if not isinstance(results, list):
        raise ValueError("WEB_INVALID_RESPONSE")
    output = []
    seen = set()
    with state.lock:
        if state.closed:
            raise ValueError("WEB_REQUEST_CLOSED")
        for item in results:
            if len(output) >= count:
                break
            if not isinstance(item, dict):
                continue
            url = canonical_url(item.get("url"))
            if url is None or url in seen:
                continue
            seen.add(url)
            known = next((key for key, row in state.sources.items() if row["url"] == url), None)
            key = known or "S" + str(len(state.sources) + 1)
            if not known:
                state.sources[key] = {
                    "url": url,
                    "title": str(item.get("title") or urlsplit(url).hostname)[:200],
                    "query": query,
                }
            output.append(
                {
                    "source_id": key,
                    "title": state.sources[key]["title"],
                    "source": urlsplit(url).hostname,
                    "snippet": str(item.get("content") or "")[:400],
                }
            )
    return {"sources": output}


# 只接受本请求登记的来源编号，提取并裁剪相关网页片段。
def fetch(source_id: str, query: str | None = None) -> dict:
    state = claim()
    with state.lock:
        row = state.sources.get(source_id)
    if row is None:
        raise ValueError("WEB_SOURCE_NOT_FOUND")
    if query is not None and len(query) > 1000:
        raise ValueError("WEB_QUERY_INVALID")
    emit_rag_step("📖", "正在读取网页来源 " + source_id)
    response = call(
        "extract",
        {
            "urls": row["url"],
            "query": query or row["query"],
            "chunks_per_source": 3,
            "extract_depth": "basic",
        },
    )
    results = response.get("results")
    if not isinstance(results, list) or not results:
        raise ValueError("WEB_EXTRACT_UNAVAILABLE")
    if not isinstance(results[0], dict):
        raise ValueError("WEB_INVALID_RESPONSE")
    raw = results[0].get("raw_content", "")
    if isinstance(raw, str):
        content = raw[:1500]
    elif isinstance(raw, list) and all(isinstance(chunk, str) for chunk in raw):
        content = "\n\n".join(chunk[:500] for chunk in raw[:3])
    else:
        raise ValueError("WEB_INVALID_RESPONSE")
    if not content.strip():
        raise ValueError("WEB_EXTRACT_UNAVAILABLE")
    with state.lock:
        budget = 12288 - state.fetch_bytes
        if budget <= 0:
            raise ValueError("WEB_FETCH_BUDGET_EXHAUSTED")
        encoded = content.encode()[: min(budget, 6144)]
        content = encoded.decode(errors="ignore")
        state.fetch_bytes += len(content.encode())
    return {"source_id": source_id, "title": row["title"], "content": content}


# 校验回答中的来源编号，并将合法编号转换为真实来源链接。
def finalize(text: str, state: WebContext) -> str:
    # 查找引用编号对应的已登记来源，拒绝未知引用。
    def replace(match):
        key = match.group(1)
        source = state.sources.get(key)
        if source is None:
            raise ValueError("WEB_UNKNOWN_CITATION")
        return f"[{key}](<{source['url']}>)"

    return re.sub(r"\[(S[0-9]+)\](?:\([^\n)]*\))?", replace, text)


# 导出可向前端公开的来源编号、标题与地址。
def public_sources(state: WebContext) -> list[dict[str, str]]:
    return [
        {"source_id": key, "title": row["title"], "url": row["url"]}
        for key, row in state.sources.items()
    ]


# 向模型提供搜索工具，将搜索结果或稳定错误序列化返回。
@tool
def web_search(query: str, max_results: int = 3) -> str:
    """Search public web information. Use only public queries derived from the user's request; cite [S1] sources."""
    try:
        return json.dumps(search(query, max_results), ensure_ascii=False)
    except ValueError as exc:
        return json.dumps(
            {"error": str(exc) if str(exc).startswith("WEB_") else "WEB_SEARCH_UNAVAILABLE"}
        )


# 向模型提供来源提取工具，只读取本请求搜索得到的来源。
@tool
def web_fetch(source_id: str, query: str | None = None) -> str:
    """Read up to three relevant chunks from a source returned by web_search in this request. Accept source IDs, never URLs."""
    try:
        return json.dumps(fetch(source_id, query), ensure_ascii=False)
    except ValueError as exc:
        return json.dumps(
            {"error": str(exc) if str(exc).startswith("WEB_") else "WEB_FETCH_UNAVAILABLE"}
        )
