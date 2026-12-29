import json
import os
from urllib.parse import urlparse

from app.cost import UsageTracker
from app.extractor import DEFAULT_MODEL, get_client
from app.scraper import (
    CompanyCrawlSession,
    _clean_input_domain,
    _empty_diagnostics,
    _empty_scrape_result,
    is_same_site,
    normalize_linkedin_url,
)
from app.search import get_search_provider, search_web_results

DEFAULT_MAX_STEPS = 5
AGENT_PAGE_EXCERPT_CHARS = 1000
AGENT_MAX_COMPLETION_TOKENS = 600

AGENT_TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "list_candidate_links",
            "description": "List top-scored unvisited internal links discovered on the company website.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of links to return (1-15).",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_page",
            "description": "Navigate to a same-site URL to extract company overview, audience, contacts, or leadership.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Full same-site URL to visit.",
                    }
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_external_leadership",
            "description": "Search the external web (Tavily/SerpAPI) for founder or executive LinkedIn URLs when missing on the site.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query such as '\"Company\" founder CEO site:linkedin.com/in'.",
                    }
                },
                "required": ["query"],
            },
        },
    },
]


def _safe_parse_args(raw_args: str | None) -> dict:
    if not raw_args:
        return {}
    try:
        parsed = json.loads(raw_args)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


async def run_agentic_crawl(
    domain: str,
    max_pages: int = 7,
    max_steps: int = DEFAULT_MAX_STEPS,
    *,
    enable_search: bool = True,
    tracker: UsageTracker | None = None,
) -> dict:
    """
    Custom multi-step Groq tool-calling loop that dynamically chooses which pages
    to navigate and optionally queries external search for missing founder LinkedIn URLs.
    Falls back cleanly to deterministic prioritized crawling if any step fails.
    """
    _, hostname = _clean_input_domain(domain)

    if max_pages <= 0:
        return _empty_scrape_result(hostname)

    model = os.getenv("GROQ_MODEL", DEFAULT_MODEL)
    usage_tracker = tracker or UsageTracker()
    search_provider = get_search_provider() if enable_search else None
    external_findings: list[dict] = []
    agent_steps: list[str] = []

    try:
        async with CompanyCrawlSession(domain, max_pages=max_pages) as session:
            # Always start by visiting the homepage and discovering sitemap candidates.
            home_result = await session.visit_page(session.base_url, is_homepage=True)
            if not session.unreachable:
                await session.discover_from_sitemaps()

            if not session.unreachable and len(session.pages) < session.max_pages and max_steps > 0:
                home_excerpt = (home_result.get("content") or "")[:AGENT_PAGE_EXCERPT_CHARS]
                initial_candidates = session.candidate_links(limit=12)

                system_prompt = (
                    "You are an autonomous web research agent collecting company intelligence. "
                    "Choose the highest-value unvisited pages to inspect (prioritize leadership, team, "
                    "founders, about, company, contact, pricing, customers). Use fetch_page to visit "
                    "pages, list_candidate_links if you need more options, and search_external_leadership "
                    "only when search is configured and leadership info is missing. When you have "
                    "gathered enough evidence, stop calling tools and respond briefly with 'DONE'."
                )

                user_prompt = json.dumps(
                    {
                        "domain": session.hostname,
                        "max_pages": session.max_pages,
                        "pages_collected": len(session.pages),
                        "emails_found": sorted(session.emails),
                        "linkedin_found": sorted(session.linkedin_map.keys()),
                        "external_search_available": bool(search_provider),
                        "homepage_excerpt": home_excerpt,
                        "candidate_links": initial_candidates,
                    },
                    ensure_ascii=False,
                )

                messages: list[dict] = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ]

                client = get_client()

                for step in range(max_steps):
                    if session.unreachable or len(session.pages) >= session.max_pages:
                        break

                    req_kwargs: dict = {
                        "model": model,
                        "messages": messages,
                        "tools": AGENT_TOOLS,
                        "tool_choice": "auto",
                        "temperature": 0.1,
                        "max_completion_tokens": AGENT_MAX_COMPLETION_TOKENS,
                    }
                    if model.startswith("openai/gpt-oss-"):
                        req_kwargs["reasoning_effort"] = "low"

                    try:
                        response = client.chat.completions.create(**req_kwargs)
                        usage_tracker.record(getattr(response, "usage", None), model)
                    except Exception as exc:
                        session.errors.append(f"{session.hostname}: Agent step {step + 1} fallback ({str(exc)[:160]})")
                        break

                    message = response.choices[0].message
                    tool_calls = getattr(message, "tool_calls", None) or []

                    if not tool_calls:
                        agent_steps.append(f"step_{step + 1}: finish")
                        break

                    messages.append({
                        "role": "assistant",
                        "content": message.content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments or "{}",
                                },
                            }
                            for tc in tool_calls
                        ],
                    })

                    for tc in tool_calls:
                        fn_name = tc.function.name
                        args = _safe_parse_args(tc.function.arguments)

                        if fn_name == "list_candidate_links":
                            limit = max(1, min(15, int(args.get("limit") or 10)))
                            output = {"links": session.candidate_links(limit=limit)}
                            agent_steps.append(f"step_{step + 1}: list_candidate_links({len(output['links'])})")

                        elif fn_name == "fetch_page":
                            target_url = str(args.get("url") or "").strip()
                            parsed = urlparse(target_url)
                            if not target_url or parsed.scheme not in ("http", "https") or not is_same_site(parsed.netloc, session.hostname):
                                output = {"ok": False, "reason": "invalid_or_external_url"}
                            else:
                                fetch_res = await session.visit_page(target_url)
                                output = {
                                    "ok": fetch_res.get("ok", False),
                                    "url": fetch_res.get("url", target_url),
                                    "reason": fetch_res.get("reason"),
                                    "pages_collected": len(session.pages),
                                    "new_emails": fetch_res.get("new_emails", []),
                                    "new_linkedin_urls": fetch_res.get("new_linkedin_urls", []),
                                    "excerpt": (fetch_res.get("content") or "")[:AGENT_PAGE_EXCERPT_CHARS],
                                }
                            agent_steps.append(f"step_{step + 1}: fetch_page({target_url}, ok={output['ok']})")

                        elif fn_name == "search_external_leadership":
                            if not search_provider:
                                output = {
                                    "ok": False,
                                    "reason": "no_search_provider_configured",
                                }
                                agent_steps.append(f"step_{step + 1}: search_external_leadership(skipped)")
                            else:
                                query = str(args.get("query") or "").strip()
                                raw_results = search_web_results(query, max_results=5)
                                cleaned_results = []
                                for item in raw_results:
                                    norm_li = normalize_linkedin_url(item.get("url", ""))
                                    entry = {
                                        "title": item.get("title", ""),
                                        "url": norm_li or item.get("url", ""),
                                        "snippet": item.get("snippet", "")[:240],
                                    }
                                    cleaned_results.append(entry)
                                    external_findings.append(entry)
                                    if norm_li and "/in/" in norm_li.lower():
                                        session.linkedin_map.setdefault(norm_li, {
                                            "url": norm_li,
                                            "text": entry["title"][:120],
                                            "source_url": f"search:{search_provider}",
                                        })
                                output = {"ok": True, "provider": search_provider, "results": cleaned_results}
                                agent_steps.append(f"step_{step + 1}: search_external_leadership({len(cleaned_results)} hits)")

                        else:
                            output = {"ok": False, "reason": f"unknown_tool:{fn_name}"}

                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(output, ensure_ascii=False),
                        })

            # Fallback fill: if agent stopped before max_pages and candidates remain, grab top pages.
            while not session.unreachable and len(session.pages) < session.max_pages:
                next_url = session.pop_next_candidate()
                if not next_url:
                    break
                await session.visit_page(next_url)

            result = session.to_result()
            result["agent_steps"] = agent_steps
            if external_findings:
                result["external_findings"] = external_findings
            return result

    except Exception as exc:
        diag = _empty_diagnostics()
        diag["failed_urls"].append(f"https://{hostname}/")
        return _empty_scrape_result(
            hostname,
            errors=[f"{hostname}: Agentic crawl failed ({str(exc)[:200]})"],
            diagnostics=diag,
        )
