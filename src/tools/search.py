"""web_search:SearXNG 元搜索透传,附答案框直通与相关性过滤。

answers/infoboxes/suggestions/corrections 是 SearXNG JSON API 原生返回,
直接透传给 LLM 可省去后续 fetch 轮次。
"""

import asyncio
import json
import logging
import os
import time

import httpx

from .cache import TTLCache

SEARCH_TTL = 3600  # 1h;search 结果时效性比 fetch 敏感
# 冷却 1.5s 而非 1.0s:brave 免费层标称 1 qps,但 1.0s 贴线满速实测仍会
# 周期性 429(2026-09-24 生产实测,3h 内 3 次,两次发生在无并发背景时段)。
# 1.5s 留出抖动余量;braveapi 配额 2000 次/月,降到 0.67 qps 无感知
COOLING_INTERVAL = 1.5  # 强制冷却间隔(秒)
_cache: TTLCache = TTLCache(maxsize=256, ttl=SEARCH_TTL)
_last_search_time: float = 0.0
_search_lock: asyncio.Lock | None = None
logger = logging.getLogger(__name__)


def _get_search_lock() -> asyncio.Lock:
    global _search_lock
    if _search_lock is None:
        _search_lock = asyncio.Lock()
    return _search_lock


async def _throttle_wait(interval: float = COOLING_INTERVAL) -> float:
    """强制 1 QPS 冷却: 距离上次实际发出的搜索在 interval 秒以内则 sleep 等待。返回实际 sleep 秒数。"""
    global _last_search_time
    lock = _get_search_lock()
    async with lock:
        now = time.monotonic()
        elapsed = now - _last_search_time
        waited = 0.0
        if elapsed < interval:
            waited = interval - elapsed
            logger.info("搜索触发 1 QPS 冷却, 等待 %.3fs", waited)
            await asyncio.sleep(waited)
        _last_search_time = time.monotonic()
        return waited


def _searxng_url() -> str:
    return os.environ.get("SEARXNG_URL", "http://searxng:8080")


async def _search_with_client(
    client: httpx.AsyncClient,
    query: str,
    category: str = "general",
    language: str = "en",
    pageno: int = 1,
    time_range: str = "",
    min_score: float = 0.0,
) -> dict:
    cache_key = repr((query, category, language, pageno, time_range, min_score))
    cached = _cache.get(cache_key)
    if cached is not None:
        return {**cached, "cached": True}

    await _throttle_wait()

    params = {
        "q": query,
        "format": "json",
        "categories": category,
        "language": language,
        "pageno": str(pageno),
    }
    if time_range:
        params["time_range"] = time_range

    try:
        resp = await client.get(f"{_searxng_url()}/search", params=params)
        resp.raise_for_status()
        data = resp.json()
    except httpx.TimeoutException:
        return {"error": f"SearXNG 请求超时({_searxng_url()}),可稍后重试"}
    except httpx.HTTPStatusError as e:
        return {"error": f"SearXNG 返回 HTTP {e.response.status_code},检查实例状态"}
    except httpx.HTTPError as e:
        return {"error": f"SearXNG 请求失败: {type(e).__name__}: {e}"}
    except ValueError:  # JSONDecodeError 与非 UTF 字节导致的 UnicodeDecodeError
        return {"error": "SearXNG 返回非 JSON 响应,检查实例是否启用 json format"}
    if not isinstance(data, dict):
        return {"error": "SearXNG 返回了非预期的 JSON 结构"}

    results = []
    for r in (data.get("results") or []):
        score = r.get("score")
        if isinstance(score, (int, float)):
            if score < min_score:
                continue
        else:
            score = 0.0  # score 缺失/无效:不做过滤,保留该条
        results.append({
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "content": r.get("content", ""),
            "engine": r.get("engine", ""),
            "score": score,
        })

    # 引擎限流状态转可读字符串;数据中心 IP 上游会间歇性 CAPTCHA(震荡恢复)
    unresponsive = [
        f"{e[0]}: {e[1]}" if isinstance(e, list) and len(e) >= 2 else str(e)
        for e in (data.get("unresponsive_engines") or [])
    ]

    result = {
        "query": data.get("query", query),
        "count": len(results),
        "results": results,
        "answers": data.get("answers") or [],
        "suggestions": data.get("suggestions") or [],
        "corrections": data.get("corrections") or [],
        "infoboxes": data.get("infoboxes") or [],
    }
    if unresponsive:
        result["unresponsive_engines"] = unresponsive
    if not results and unresponsive:
        result["hint"] = (
            "0 条结果可能因上游引擎限流(见 unresponsive_engines),"
            "限流通常在数分钟内自行恢复,可稍后重试或换查询词"
        )
    _cache.set(cache_key, dict(result))
    return result


async def web_search(
    query: str,
    category: str = "general",
    language: str = "en",
    pageno: int = 1,
    time_range: str = "",
    min_score: float = 0.0,
) -> dict:
    """Search the web using SearXNG metasearch engine.

    Returns results plus SearXNG native answers, infoboxes, suggestions
    and spelling corrections when available — often enough without fetching.

    Args:
        query: Search query string
        category: general, images, news, science, it, videos, map, music, files, social_media
        language: Language code like en, zh-CN, ja; empty for all languages
        pageno: Page number starting from 1
        time_range: day, week, month, year, or empty for no filter
        min_score: Drop results with relevance score below this (0 = keep all);
            results without a score are always kept (score reported as 0)
    """
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            return await _search_with_client(
                client, query, category, language, pageno, time_range, min_score
            )
    except Exception as e:  # 兜底:任何未预期异常都以可读错误返回
        logger.exception("web_search 内部错误: %s", query)
        return {"error": f"搜索内部错误: {type(e).__name__}: {e}"}
