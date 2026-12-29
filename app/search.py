import os
import re
from urllib.parse import urlparse

import httpx

from app.schemas import TeamMember
from app.scraper import normalize_linkedin_url

TAVILY_ENDPOINT = "https://api.tavily.com/search"
SERPAPI_ENDPOINT = "https://serpapi.com/search.json"
DEFAULT_SEARCH_TIMEOUT = 15.0


def get_search_providers(query: str = "") -> list[str]:
    """Return configured external search providers in preferred order.

    Prefers SerpAPI for LinkedIn profile (`site:linkedin.com/in`) queries when
    both keys are set, with Tavily as fallback; otherwise prefers Tavily first.
    """
    providers: list[str] = []
    if os.getenv("TAVILY_API_KEY"):
        providers.append("tavily")
    if os.getenv("SERPAPI_API_KEY"):
        providers.append("serpapi")

    if "site:linkedin.com/in" in query.lower() and "serpapi" in providers:
        providers.remove("serpapi")
        providers.insert(0, "serpapi")

    return providers


def get_search_provider() -> str | None:
    """Return the primary configured external search provider, or None if unconfigured."""
    providers = get_search_providers()
    return providers[0] if providers else None


def _search_tavily(query: str, max_results: int) -> list[dict]:
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        return []

    response = httpx.post(
        TAVILY_ENDPOINT,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        json={
            "query": query,
            "search_depth": "basic",
            "max_results": max_results,
        },
        timeout=DEFAULT_SEARCH_TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()

    results: list[dict] = []
    for item in payload.get("results") or []:
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        results.append({
            "title": str(item.get("title") or "").strip(),
            "url": url,
            "snippet": str(item.get("content") or "").strip()[:400],
        })
    return results


def _search_serpapi(query: str, max_results: int) -> list[dict]:
    api_key = os.getenv("SERPAPI_API_KEY")
    if not api_key:
        return []

    response = httpx.get(
        SERPAPI_ENDPOINT,
        params={
            "engine": "google",
            "q": query,
            "num": max_results,
            "api_key": api_key,
        },
        timeout=DEFAULT_SEARCH_TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()

    results: list[dict] = []
    for item in payload.get("organic_results") or []:
        url = str(item.get("link") or "").strip()
        if not url:
            continue
        results.append({
            "title": str(item.get("title") or "").strip(),
            "url": url,
            "snippet": str(item.get("snippet") or "").strip()[:400],
        })
    return results[:max_results]


def search_web_results(query: str, max_results: int = 5) -> list[dict]:
    """Run an external web search with automatic fallback across configured providers."""
    if not query.strip():
        return []

    providers = get_search_providers(query)
    if not providers:
        return []

    for provider in providers:
        try:
            if provider == "tavily":
                results = _search_tavily(query, max_results=max_results)
            elif provider == "serpapi":
                results = _search_serpapi(query, max_results=max_results)
            else:
                continue
        except Exception:
            continue

        if results:
            return results

    return []


def _name_matches_result(name: str, url: str, title: str) -> bool:
    """Require plausible name token overlap before accepting an external LinkedIn profile."""
    tokens = [t for t in re.findall(r"[a-z]+", name.lower()) if len(t) >= 2]
    if not tokens:
        return False

    slug = urlparse(url).path.lower()
    haystack = f"{slug} {title.lower()}"

    matched = sum(1 for token in tokens if token in haystack)
    if len(tokens) == 1:
        return matched == 1
    # Require at least first and last (or 2 tokens) to avoid wrong-person matches.
    return matched >= min(2, len(tokens))


def search_founder_linkedin(name: str, role: str | None, domain: str) -> str | None:
    """Look up a founder/leader's LinkedIn /in/ profile URL via configured search API."""
    if not get_search_provider() or not name.strip():
        return None

    company_hint = domain.lower().removeprefix("www.").split(".")[0]
    role_hint = f' "{role}"' if role else ""
    query = f'"{name}" {company_hint}{role_hint} site:linkedin.com/in'

    for result in search_web_results(query, max_results=5):
        normalized = normalize_linkedin_url(result.get("url", ""))
        if not normalized or "/in/" not in normalized.lower():
            continue
        if _name_matches_result(name, normalized, result.get("title", "")):
            return normalized

    return None


def search_company_leadership(domain: str, max_results: int = 5) -> list[dict]:
    """Search external sources for publicly listed founders/executives of a domain."""
    if not get_search_provider():
        return []

    clean_domain = domain.lower().removeprefix("www.")
    company_name = clean_domain.split(".")[0]
    query = f'"{company_name}" OR "{clean_domain}" (founder OR CEO OR leadership OR co-founder) site:linkedin.com/in'

    found: list[dict] = []
    seen_urls: set[str] = set()

    for result in search_web_results(query, max_results=max_results):
        normalized = normalize_linkedin_url(result.get("url", ""))
        if not normalized or "/in/" not in normalized.lower() or normalized in seen_urls:
            continue
        seen_urls.add(normalized)
        found.append({
            "title": result.get("title", ""),
            "url": normalized,
            "snippet": result.get("snippet", ""),
        })

    return found


def enrich_missing_linkedin_urls(
    members: list[TeamMember],
    domain: str,
) -> tuple[list[TeamMember], int]:
    """Fill missing LinkedIn profile URLs on leadership members using external search."""
    if not get_search_provider() or not members:
        return members, 0

    enriched_count = 0
    updated: list[TeamMember] = []

    for member in members:
        if member.linkedin_url:
            updated.append(member)
            continue

        found_url = search_founder_linkedin(member.name, member.role, domain)
        if found_url:
            enriched_count += 1
            updated.append(member.model_copy(update={"linkedin_url": found_url}))
        else:
            updated.append(member)

    return updated, enriched_count
