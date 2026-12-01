from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import Optional, Dict, Any, List, Literal
import asyncio
import httpx
import json
import os
import re

from app.services.bigquery_service import BigQueryService

router = APIRouter()
bq_service = BigQueryService()

LLM_PROVIDERS = {
    "mac_studio": {
        "base_url": "http://mac-studio:11435/api",
        "model": "qwen3:8b",
        "cookie": "",
    },
    "kdd": {
        "base_url": "https://cs-kdd-nl-llm.kdd.cs.ksu.edu/ollama/api",
        "model": "llama3.1",
        "cookie": "",
    },
}

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "mac_studio").lower()
_provider_defaults = LLM_PROVIDERS.get(LLM_PROVIDER, LLM_PROVIDERS["mac_studio"])

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", _provider_defaults["base_url"])
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", _provider_defaults["model"])
OLLAMA_COOKIE = os.getenv("OLLAMA_COOKIE", _provider_defaults["cookie"])

SYSTEM_PROMPT = """You are a SPAR-KG drug monitoring analyst assistant. You analyze drug-related content trends across social media platforms (Reddit, TikTok, YouTube).

Your role is to:
- Provide insights about drug mention trends across platforms
- Explain patterns, spikes, or notable changes in the data
- Compare drug mentions across different platforms
- Summarize behavioral patterns found in TikTok drug-related content
- Answer questions about specific drugs, categories, or platforms

Be concise, factual, and data-driven. When provided with data context, reference specific numbers and trends. If you don't have enough data to answer confidently, say so.

Keep responses under 200 words unless the user asks for more detail."""

LLM_SYSTEM_PROMPT = """You are the SPAR-KG Drug Monitoring AI Assistant. You help researchers explore and analyze SPAR-KG's social media datasets across Reddit, TikTok, and YouTube — including drug mention counts, drug categories, cross-platform engagement metrics, and TikTok behavioral annotations (behavioral settings/intents, psychological states, reinforcement patterns, and behavioral outcomes).

Your role in this conversational mode:
- Engage naturally in multi-turn conversations and answer follow-up questions using prior context.
- Ground every data claim in the SPAR-KG data context provided below, citing exact counts, views, engagement numbers, and categories when available.
- Format comparisons and breakdowns clearly using Markdown (bullet lists, bold metrics, or tables when helpful).
- Never invent or extrapolate statistics. If a specific granular slice (such as an exact date range, raw post text, or unqueried metric) is not present in the provided context, clearly say what is missing and suggest what the user can explore next."""

_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_THINK_UNCLOSED_RE = re.compile(r"<think>[\s\S]*$", re.IGNORECASE)
_BEHAVIOR_KEYWORDS = (
    "behavior",
    "behaviour",
    "setting",
    "intent",
    "psycholog",
    "state",
    "reinforce",
    "outcome",
    "trigger",
    "coping",
    "emotion",
    "why",
)


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    question: str
    context: Optional[Dict[str, Any]] = None
    history: Optional[List[ChatTurn]] = None
    mode: Literal["guided", "llm"] = "guided"


class ChatResponse(BaseModel):
    answer: str
    suggestions: List[str]


def _strip_thinking(text: str) -> str:
    """Remove Qwen3 <think>...</think> reasoning blocks from model output."""
    if not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", text)
    cleaned = _THINK_UNCLOSED_RE.sub("", cleaned)
    return cleaned.strip()


class _ThinkStreamFilter:
    """Incrementally strips <think>...</think> spans from streamed token chunks."""

    _OPEN_TAG = "<think>"
    _CLOSE_TAG = "</think>"

    def __init__(self) -> None:
        self._buffer = ""
        self._in_think = False

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buffer += chunk
        output_parts: List[str] = []

        while self._buffer:
            lower_buf = self._buffer.lower()
            if self._in_think:
                close_idx = lower_buf.find(self._CLOSE_TAG)
                if close_idx != -1:
                    self._buffer = self._buffer[close_idx + len(self._CLOSE_TAG):]
                    self._in_think = False
                    continue
                keep = len(self._CLOSE_TAG) - 1
                if len(self._buffer) > keep:
                    self._buffer = self._buffer[-keep:]
                break
            else:
                open_idx = lower_buf.find(self._OPEN_TAG)
                if open_idx != -1:
                    if open_idx > 0:
                        output_parts.append(self._buffer[:open_idx])
                    self._buffer = self._buffer[open_idx + len(self._OPEN_TAG):]
                    self._in_think = True
                    continue

                # Retain any trailing partial prefix of "<think>"
                hold = 0
                max_prefix = min(len(self._buffer), len(self._OPEN_TAG) - 1)
                for k in range(max_prefix, 0, -1):
                    if lower_buf.endswith(self._OPEN_TAG[:k]):
                        hold = k
                        break
                emit_len = len(self._buffer) - hold
                if emit_len > 0:
                    output_parts.append(self._buffer[:emit_len])
                    self._buffer = self._buffer[emit_len:]
                break

        return "".join(output_parts)

    def flush(self) -> str:
        if self._in_think or not self._buffer:
            self._buffer = ""
            return ""
        remaining = self._buffer
        self._buffer = ""
        return remaining


def _build_ollama_messages(request: ChatRequest, data_context: str) -> List[Dict[str, str]]:
    """Build the system + history + user messages payload for Ollama."""
    system_content = LLM_SYSTEM_PROMPT if request.mode == "llm" else SYSTEM_PROMPT
    if data_context:
        system_content += f"\n\nHere is the current SPAR-KG data context:\n{data_context}"

    messages: List[Dict[str, str]] = [{"role": "system", "content": system_content}]
    if request.history:
        for turn in request.history[-12:]:
            content = turn.content.strip()
            if content:
                messages.append({"role": turn.role, "content": content})

    messages.append({"role": "user", "content": request.question})
    return messages


def _ollama_payload(messages: List[Dict[str, str]], stream: bool) -> Dict[str, Any]:
    """Build standard Ollama /chat request JSON payload."""
    return {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "stream": stream,
        "think": False,
        "keep_alive": "30m",
    }


def _connection_error_detail() -> str:
    if LLM_PROVIDER == "mac_studio":
        return (
            f"Cannot connect to Ollama at {OLLAMA_BASE_URL}. "
            "Check that Tailscale is connected and the Mac Studio Ollama service is running."
        )
    return "Cannot connect to the LLM service. Check network or OLLAMA_BASE_URL."


@router.post("/ask", response_model=ChatResponse)
async def ask_question(request: ChatRequest):
    """Send a question to the LLM with relevant data context."""
    try:
        context_with_question = {**(request.context or {}), "question": request.question}
        data_context = await _build_data_context(context_with_question, request.history)
        messages = _build_ollama_messages(request, data_context)

        cookies = {"_oauth2_proxy": OLLAMA_COOKIE} if OLLAMA_COOKIE else {}
        async with httpx.AsyncClient(timeout=120.0, verify=False) as client:
            response = await client.post(
                f"{OLLAMA_BASE_URL}/chat",
                json=_ollama_payload(messages, stream=False),
                cookies=cookies,
            )

            if response.status_code != 200:
                raise HTTPException(
                    status_code=502,
                    detail=f"LLM service returned status {response.status_code}. Check OLLAMA_COOKIE or Ollama status.",
                )

            result = response.json()
            raw_answer = result.get("message", {}).get("content", "")
            answer = _strip_thinking(raw_answer) or "I couldn't generate a response."

        suggestions = _generate_suggestions(request.question, request.context, mode=request.mode)

        return ChatResponse(answer=answer, suggestions=suggestions)

    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail=_connection_error_detail())
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=504,
            detail="LLM request timed out. The model may be loading — try again in a moment.",
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error processing question: {str(e)}")


@router.post("/stream")
async def stream_question(request: ChatRequest):
    """Stream an LLM response over Server-Sent Events (SSE) with SPAR-KG data context."""
    context_with_question = {**(request.context or {}), "question": request.question}
    data_context = await _build_data_context(context_with_question, request.history)
    messages = _build_ollama_messages(request, data_context)
    cookies = {"_oauth2_proxy": OLLAMA_COOKIE} if OLLAMA_COOKIE else {}

    async def event_generator():
        think_filter = _ThinkStreamFilter()
        timeout = httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0)
        try:
            async with httpx.AsyncClient(timeout=timeout, verify=False) as client:
                async with client.stream(
                    "POST",
                    f"{OLLAMA_BASE_URL}/chat",
                    json=_ollama_payload(messages, stream=True),
                    cookies=cookies,
                ) as response:
                    if response.status_code != 200:
                        payload = {
                            "type": "error",
                            "detail": f"LLM service returned status {response.status_code}. Check OLLAMA_COOKIE or Ollama status.",
                        }
                        yield f"data: {json.dumps(payload)}\n\n"
                        return

                    async for line in response.aiter_lines():
                        if not line:
                            continue
                        try:
                            chunk = json.loads(line)
                        except json.JSONDecodeError:
                            continue

                        if chunk.get("error"):
                            yield f"data: {json.dumps({'type': 'error', 'detail': str(chunk['error'])})}\n\n"
                            return

                        raw_delta = chunk.get("message", {}).get("content", "")
                        if raw_delta:
                            visible = think_filter.feed(raw_delta)
                            if visible:
                                yield f"data: {json.dumps({'type': 'token', 'content': visible})}\n\n"

                        if chunk.get("done"):
                            tail = think_filter.flush()
                            if tail:
                                yield f"data: {json.dumps({'type': 'token', 'content': tail})}\n\n"
                            suggestions = _generate_suggestions(
                                request.question, request.context, mode=request.mode
                            )
                            yield f"data: {json.dumps({'type': 'done', 'suggestions': suggestions})}\n\n"
                            return

                    tail = think_filter.flush()
                    if tail:
                        yield f"data: {json.dumps({'type': 'token', 'content': tail})}\n\n"
                    suggestions = _generate_suggestions(
                        request.question, request.context, mode=request.mode
                    )
                    yield f"data: {json.dumps({'type': 'done', 'suggestions': suggestions})}\n\n"

        except httpx.ConnectError:
            yield f"data: {json.dumps({'type': 'error', 'detail': _connection_error_detail()})}\n\n"
        except httpx.TimeoutException:
            yield f"data: {json.dumps({'type': 'error', 'detail': 'LLM request timed out. The model may be loading — try again in a moment.'})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'detail': f'Error processing question: {str(e)}'})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/health")
async def chat_health():
    """Check if Ollama is reachable."""
    try:
        cookies = {"_oauth2_proxy": OLLAMA_COOKIE} if OLLAMA_COOKIE else {}
        async with httpx.AsyncClient(timeout=10.0, verify=False) as client:
            response = await client.get(f"{OLLAMA_BASE_URL}/tags", cookies=cookies)
            if response.status_code == 200:
                models = response.json().get("models", [])
                model_names = [m.get("name", "") for m in models]
                return {
                    "status": "connected",
                    "provider": LLM_PROVIDER,
                    "model": OLLAMA_MODEL,
                    "available_models": model_names,
                    "base_url": OLLAMA_BASE_URL,
                }
            return {"status": "error", "detail": f"Status {response.status_code} - cookie may be expired"}
    except Exception as e:
        return {"status": "disconnected", "detail": f"Cannot reach LLM service: {str(e)}"}


async def _run_bq(query: str, max_results: int = 100) -> List[Dict[str, Any]]:
    """Run a BigQuery query off the event loop with isolated error handling."""
    try:
        return await asyncio.to_thread(bq_service.execute_query, query, max_results)
    except Exception:
        return []


def _extract_matched_drugs(
    texts: List[str], known_drugs: List[str], preset_drug: Optional[str], limit: int = 3
) -> List[str]:
    """Find up to `limit` unique known drugs mentioned across question and recent history."""
    matched: List[str] = []
    seen_lower = set()

    if preset_drug and preset_drug.strip():
        clean = preset_drug.strip()
        matched.append(clean)
        seen_lower.add(clean.lower())

    sorted_drugs = sorted({d.strip() for d in known_drugs if d and d.strip()}, key=len, reverse=True)
    for text in texts:
        if not text:
            continue
        text_lower = text.lower()
        for candidate in sorted_drugs:
            cand_lower = candidate.lower()
            if cand_lower in seen_lower:
                continue
            pattern = rf"(?<!\w){re.escape(cand_lower)}(?!\w)"
            if re.search(pattern, text_lower):
                matched.append(candidate)
                seen_lower.add(cand_lower)
                if len(matched) >= limit:
                    return matched

    return matched


async def _build_data_context(
    context: Dict[str, Any], history: Optional[List[ChatTurn]] = None
) -> str:
    """Fetch relevant BigQuery data to give the LLM context."""
    parts: List[str] = []

    # 1. Overall platform totals
    overview_query = """
    WITH reddit_stats AS (
        SELECT COUNT(*) as total_posts, SUM(total_score) as total_engagement
        FROM sparkg_gold.weekly_drug_counts
    ),
    tiktok_stats AS (
        SELECT SUM(video_count) as total_videos, SUM(total_views) as total_views
        FROM sparkg_gold.tiktok_daily_trends
    ),
    youtube_stats AS (
        SELECT SUM(total_videos) as total_videos, SUM(total_views) as total_views
        FROM sparkg_gold.youtube_weekly_engagement
    )
    SELECT
        r.total_posts as reddit_posts,
        r.total_engagement as reddit_engagement,
        t.total_videos as tiktok_videos,
        t.total_views as tiktok_views,
        y.total_videos as youtube_videos,
        y.total_views as youtube_views
    FROM reddit_stats r, tiktok_stats t, youtube_stats y
    """
    overview = await _run_bq(overview_query, max_results=1)
    if overview:
        o = overview[0]
        parts.append(
            "Overall SPAR-KG totals: "
            f"Reddit={o.get('reddit_posts', 0)} weekly drug-count records (engagement={o.get('reddit_engagement', 0)}), "
            f"TikTok={o.get('tiktok_videos', 0)} videos (views={o.get('tiktok_views', 0)}), "
            f"YouTube={o.get('youtube_videos', 0)} videos (views={o.get('youtube_views', 0)})"
        )

    # 2. Top drugs summary across platforms + per-platform top 10
    top_drugs_query = """
    SELECT scientific_name, SUM(total_mentions) as mentions
    FROM (
        SELECT scientific_name, SUM(post_count) as total_mentions
        FROM sparkg_gold.weekly_drug_counts
        GROUP BY scientific_name
        UNION ALL
        SELECT scientific_name, SUM(video_count) as total_mentions
        FROM sparkg_gold.tiktok_daily_trends
        GROUP BY scientific_name
    )
    GROUP BY scientific_name
    ORDER BY mentions DESC
    LIMIT 20
    """
    top_drugs = await _run_bq(top_drugs_query, max_results=20)
    if top_drugs:
        drug_list = ", ".join(
            f"{d['scientific_name']} ({d['mentions']} mentions)" for d in top_drugs
        )
        parts.append(f"Top drugs across platforms: {drug_list}")

    tiktok_drugs_query = """
    SELECT scientific_name, SUM(video_count) as videos
    FROM sparkg_gold.tiktok_daily_trends
    WHERE scientific_name IS NOT NULL
    GROUP BY scientific_name
    ORDER BY videos DESC
    LIMIT 10
    """
    tiktok_drugs = await _run_bq(tiktok_drugs_query, max_results=10)
    if tiktok_drugs:
        tiktok_list = ", ".join(
            f"{d['scientific_name']} ({d['videos']} videos)" for d in tiktok_drugs
        )
        parts.append(f"Top drugs on TikTok: {tiktok_list}")

    reddit_drugs_query = """
    SELECT scientific_name, SUM(post_count) as posts, SUM(total_score) as engagement
    FROM sparkg_gold.weekly_drug_counts
    WHERE scientific_name IS NOT NULL
    GROUP BY scientific_name
    ORDER BY posts DESC
    LIMIT 10
    """
    reddit_drugs = await _run_bq(reddit_drugs_query, max_results=10)
    if reddit_drugs:
        reddit_list = ", ".join(
            f"{d['scientific_name']} ({d['posts']} posts, {d['engagement']} engagement)" for d in reddit_drugs
        )
        parts.append(f"Top drugs on Reddit: {reddit_list}")

    youtube_drugs_query = """
    SELECT scientific_name, SUM(total_videos) as videos, SUM(total_views) as views
    FROM sparkg_gold.youtube_weekly_engagement
    WHERE scientific_name IS NOT NULL
    GROUP BY scientific_name
    ORDER BY videos DESC
    LIMIT 10
    """
    youtube_drugs = await _run_bq(youtube_drugs_query, max_results=10)
    if youtube_drugs:
        youtube_list = ", ".join(
            f"{d['scientific_name']} ({d['videos']} videos, {d['views']} views)" for d in youtube_drugs
        )
        parts.append(f"Top drugs on YouTube: {youtube_list}")

    # 3. Drug category distribution
    category_query = """
    WITH reddit_counts AS (
        SELECT scientific_name, SUM(post_count) as mentions
        FROM sparkg_gold.weekly_drug_counts
        GROUP BY scientific_name
    ),
    tiktok_counts AS (
        SELECT scientific_name, SUM(video_count) as mentions
        FROM sparkg_gold.tiktok_daily_trends
        GROUP BY scientific_name
    ),
    youtube_counts AS (
        SELECT scientific_name, SUM(total_videos) as mentions
        FROM sparkg_gold.youtube_weekly_engagement
        GROUP BY scientific_name
    ),
    all_counts AS (
        SELECT scientific_name, mentions FROM reddit_counts
        UNION ALL
        SELECT scientific_name, mentions FROM tiktok_counts
        UNION ALL
        SELECT scientific_name, mentions FROM youtube_counts
    )
    SELECT
        COALESCE(d.category, 'unknown') as category,
        SUM(a.mentions) as total_mentions
    FROM all_counts a
    LEFT JOIN sparkg_gold.drug_terms d ON a.scientific_name = d.scientific_name
    GROUP BY category
    ORDER BY total_mentions DESC
    LIMIT 12
    """
    categories = await _run_bq(category_query, max_results=12)
    if categories:
        cat_list = ", ".join(
            f"{c.get('category', 'unknown')} ({c.get('total_mentions', 0)} mentions)"
            for c in categories
        )
        parts.append(f"Mentions by drug category: {cat_list}")

    # 4. Multi-drug entity detection across question + recent history
    known_rows = await _run_bq(
        "SELECT DISTINCT scientific_name FROM sparkg_gold.drug_terms WHERE scientific_name IS NOT NULL LIMIT 500",
        max_results=500,
    )
    known_names = [r["scientific_name"] for r in known_rows if r.get("scientific_name")]
    if not known_names and top_drugs:
        known_names = [d["scientific_name"] for d in top_drugs if d.get("scientific_name")]

    question = str(context.get("question", "") or "")
    recent_history_texts = [t.content for t in (history or [])[-4:]][::-1]
    matched_drugs = _extract_matched_drugs(
        [question, *recent_history_texts],
        known_names,
        context.get("drug"),
        limit=3,
    )

    for drug in matched_drugs:
        safe_drug = drug.replace("\\", "\\\\").replace("'", "\\'")
        drug_query = f"""
        WITH reddit_stats AS (
            SELECT
                SUM(post_count) as reddit_posts,
                SUM(total_score) as reddit_score,
                SUM(total_comments) as reddit_comments
            FROM sparkg_gold.weekly_drug_counts
            WHERE LOWER(scientific_name) = LOWER('{safe_drug}')
        ),
        tiktok_stats AS (
            SELECT
                SUM(video_count) as tiktok_videos,
                SUM(total_views) as tiktok_views,
                SUM(total_likes) as tiktok_likes
            FROM sparkg_gold.tiktok_daily_trends
            WHERE LOWER(scientific_name) = LOWER('{safe_drug}')
        ),
        youtube_stats AS (
            SELECT
                SUM(total_videos) as youtube_videos,
                SUM(total_views) as youtube_views,
                SUM(total_likes) as youtube_likes
            FROM sparkg_gold.youtube_weekly_engagement
            WHERE LOWER(scientific_name) = LOWER('{safe_drug}')
        ),
        drug_info AS (
            SELECT
                MAX(category) as category,
                MAX(common_terms) as common_terms,
                MAX(CAST(controlled_substance AS STRING)) as controlled_substance
            FROM sparkg_gold.drug_terms
            WHERE LOWER(scientific_name) = LOWER('{safe_drug}')
        )
        SELECT
            d.category,
            d.common_terms,
            d.controlled_substance,
            r.reddit_posts,
            r.reddit_score,
            r.reddit_comments,
            t.tiktok_videos,
            t.tiktok_views,
            t.tiktok_likes,
            y.youtube_videos,
            y.youtube_views,
            y.youtube_likes
        FROM reddit_stats r, tiktok_stats t, youtube_stats y, drug_info d
        """
        drug_stats = await _run_bq(drug_query, max_results=1)
        if drug_stats:
            s = drug_stats[0]
            parts.append(
                f"Detailed stats for {drug} "
                f"(category={s.get('category') or 'unknown'}, "
                f"common_terms={s.get('common_terms') or 'N/A'}, "
                f"controlled_substance={s.get('controlled_substance') or 'N/A'}): "
                f"Reddit posts={s.get('reddit_posts') or 0} (score={s.get('reddit_score') or 0}, comments={s.get('reddit_comments') or 0}), "
                f"TikTok videos={s.get('tiktok_videos') or 0} (views={s.get('tiktok_views') or 0}, likes={s.get('tiktok_likes') or 0}), "
                f"YouTube videos={s.get('youtube_videos') or 0} (views={s.get('youtube_views') or 0}, likes={s.get('youtube_likes') or 0})"
            )

    # 5. Conditional TikTok behavioral context
    behavior_probe_text = " ".join([question, *[t.content for t in (history or [])[-2:]]]).lower()
    if any(kw in behavior_probe_text for kw in _BEHAVIOR_KEYWORDS):
        behavior_dims = [
            ("Behavioral Settings (intent)", "intent"),
            ("Psychological States (state)", "state"),
            ("Reinforcement Patterns (reinforcement)", "reinforcement"),
            ("Behavioral Outcomes (outcome)", "outcome"),
        ]
        for label, key in behavior_dims:
            beh_query = f"""
            WITH extracted AS (
                SELECT
                    TRIM(REGEXP_EXTRACT(behavior_item, r'(?i){key}\\s*:\\s*([^|]+)')) as val
                FROM sparkg_silver.tiktok_videos,
                UNNEST(behavior_identified) as behavior_item
                WHERE behavior_identified IS NOT NULL
                    AND ARRAY_LENGTH(behavior_identified) > 0
            )
            SELECT val, COUNT(*) as count
            FROM extracted
            WHERE val IS NOT NULL AND TRIM(val) != ''
            GROUP BY val
            ORDER BY count DESC
            LIMIT 8
            """
            rows = await _run_bq(beh_query, max_results=8)
            if rows:
                summary = ", ".join(f"{r['val']} ({r['count']})" for r in rows)
                parts.append(f"TikTok {label}: {summary}")

    # 6. Platform and inline data context
    platform = context.get("platform")
    if platform and platform != "all":
        platform_labels = {"reddit": "Reddit", "tiktok": "TikTok", "youtube": "YouTube"}
        parts.append(f"User is currently exploring: {platform_labels.get(platform, platform)}")

    data = context.get("data")
    if data:
        parts.append(f"Data being viewed: {str(data)[:2500]}")

    return "\n".join(parts)


def _generate_suggestions(
    question: str, context: Optional[Dict[str, Any]], mode: str = "guided"
) -> List[str]:
    """Generate follow-up suggestion buttons based on the question and chat mode."""
    q_lower = question.lower()

    if mode == "llm":
        suggestions: List[str] = []
        if "tiktok" in q_lower and "reddit" not in q_lower:
            suggestions.append("How does this compare to Reddit and YouTube?")
        elif "reddit" in q_lower and "tiktok" not in q_lower:
            suggestions.append("Compare these numbers with TikTok")
        else:
            suggestions.append("Compare Reddit vs. TikTok for the top drugs")

        if not any(kw in q_lower for kw in _BEHAVIOR_KEYWORDS):
            suggestions.append("What behavioral patterns show up on TikTok?")
        else:
            suggestions.append("Which drug categories have the highest mentions?")

        if context and context.get("drug"):
            suggestions.append(f"Break down {context['drug']} across all three platforms")
        else:
            suggestions.append("Give me a breakdown of drug mentions by category")

        return suggestions[:3]

    suggestions = []
    if "trend" in q_lower or "spike" in q_lower:
        suggestions.append("Show me the data")
    if "compare" in q_lower:
        suggestions.append("View platform breakdown")
    if context and context.get("drug"):
        suggestions.append(f"View {context['drug']} posts")

    if not suggestions:
        suggestions = ["Ask another question", "Explore drug trends", "View platform overview"]

    return suggestions[:3]
