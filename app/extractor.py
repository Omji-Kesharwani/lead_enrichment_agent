import json
import os
import re

from dotenv import load_dotenv
from groq import APIStatusError, BadRequestError, Groq

from app.cost import UsageTracker
from app.schemas import CompanyIntelligence, ExtractedCompanyData, TeamMember
from app.scraper import is_valid_public_email, normalize_linkedin_url
from app.search import enrich_missing_linkedin_urls, search_company_leadership

load_dotenv()

DEFAULT_MODEL = "openai/gpt-oss-120b"
DEFAULT_MAX_CONTEXT_CHARS = 12000
DEFAULT_MAX_PAGE_CHARS = 2500
DEFAULT_MAX_COMPLETION_TOKENS = 2048

_client: Groq | None = None
_client_api_key: str | None = None

CONTEXT_PRIORITY_RULES: list[tuple[int, tuple[str, ...]]] = [
    (100, ("leadership", "leaders", "executive", "founder", "team", "management", "board", "people")),
    (80, ("about", "company", "story", "mission", "who-we-are")),
    (65, ("contact", "press", "media")),
    (45, ("enterprise", "customer", "pricing", "solution", "platform", "product")),
]


def get_client() -> Groq:
    """Lazily initialize the Groq client so importing this module never fails without an API key."""
    global _client, _client_api_key

    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise ValueError("GROQ_API_KEY is missing in environment / .env")

    if _client is None or _client_api_key != api_key:
        _client = Groq(api_key=api_key)
        _client_api_key = api_key

    return _client


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def _page_priority(page: dict) -> tuple[int, int]:
    url_lower = page.get("url", "").lower()
    for score, keywords in CONTEXT_PRIORITY_RULES:
        if any(keyword in url_lower for keyword in keywords):
            return (-score, len(url_lower))
    return (0, len(url_lower))


def prepare_website_context(
    pages: list[dict],
    max_context_chars: int | None = None,
    max_page_chars: int | None = None,
) -> str:
    """Prioritize high-value company pages and cap each page so later pages are not starved."""
    total_budget = max_context_chars or _env_int("MAX_CONTEXT_CHARS", DEFAULT_MAX_CONTEXT_CHARS)
    per_page_limit = max_page_chars or _env_int("MAX_PAGE_CHARS", DEFAULT_MAX_PAGE_CHARS)

    sorted_pages = sorted(pages, key=_page_priority)

    context_parts: list[str] = []
    remaining = total_budget

    for page in sorted_pages:
        if remaining <= 0:
            break

        content = (page.get("content") or "").strip()
        if not content:
            continue

        header = f"\nURL: {page['url']}\n"
        available = min(remaining - len(header), per_page_limit)
        if available <= 0:
            break

        snippet = content[:available]
        context_parts.append(header + snippet)
        remaining -= len(header) + len(snippet)

    return "\n\n".join(context_parts)


def calculate_confidence(data: dict, pages: list) -> float:
    """Calculate confidence using evidence coverage."""
    score = 0.0

    if data.get("company_overview"):
        score += 0.30

    if data.get("target_audience"):
        score += 0.20

    if data.get("contact_points"):
        score += 0.10

    if data.get("leadership_team"):
        score += 0.20

    page_count = len(pages)
    if page_count >= 5:
        score += 0.20
    elif page_count >= 3:
        score += 0.15
    elif page_count >= 2:
        score += 0.10
    elif page_count == 1:
        score += 0.05

    return round(min(score, 1.0), 2)


def _make_strict_json_schema(schema: dict) -> dict:
    """Ensure all object schemas satisfy Groq strict JSON Schema requirements."""
    if not isinstance(schema, dict):
        return schema

    # Strict structured outputs disallow default keywords on required properties.
    schema.pop("default", None)

    if schema.get("type") == "object" and "properties" in schema:
        schema["additionalProperties"] = False
        schema["required"] = list(schema["properties"].keys())
        for prop_schema in schema["properties"].values():
            _make_strict_json_schema(prop_schema)

    if schema.get("type") == "array" and isinstance(schema.get("items"), dict):
        _make_strict_json_schema(schema["items"])

    for key in ("anyOf", "oneOf", "allOf"):
        if isinstance(schema.get(key), list):
            for branch in schema[key]:
                _make_strict_json_schema(branch)

    for def_schema in schema.get("$defs", {}).values():
        _make_strict_json_schema(def_schema)

    return schema


def _parse_json_content(raw_content: str, domain: str) -> dict:
    text = raw_content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Groq returned invalid JSON for {domain}: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError(f"Groq returned non-object JSON for {domain}")

    return parsed


def _build_completion_kwargs(model: str, messages: list[dict], *, use_json_schema: bool) -> dict:
    kwargs: dict = {
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "max_completion_tokens": DEFAULT_MAX_COMPLETION_TOKENS,
    }

    if model.startswith("openai/gpt-oss-"):
        kwargs["reasoning_effort"] = "low"

    if use_json_schema:
        strict_schema = _make_strict_json_schema(ExtractedCompanyData.model_json_schema())
        kwargs["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "CompanyExtraction",
                "strict": True,
                "schema": strict_schema,
            },
        }
    else:
        kwargs["response_format"] = {"type": "json_object"}

    return kwargs


def _call_groq(model: str, messages: list[dict], tracker: UsageTracker | None = None) -> str:
    client = get_client()

    # Prefer strict Structured Outputs; fall back to JSON mode if model rejects json_schema.
    try:
        response = client.chat.completions.create(
            **_build_completion_kwargs(model, messages, use_json_schema=True)
        )
    except BadRequestError as exc:
        err_text = str(exc).lower()
        if "json_schema" in err_text or "response_format" in err_text or "strict" in err_text:
            response = client.chat.completions.create(
                **_build_completion_kwargs(model, messages, use_json_schema=False)
            )
        else:
            raise

    if tracker is not None:
        tracker.record(getattr(response, "usage", None), model)

    choice = response.choices[0]
    content = choice.message.content

    if not content:
        finish_reason = getattr(choice, "finish_reason", "unknown")
        raise ValueError(
            f"Groq returned an empty response (finish_reason={finish_reason}). "
            "Try increasing max_completion_tokens or changing GROQ_MODEL."
        )

    return content


def _ground_contact_points(
    llm_contacts: object,
    scraped_emails: list[str],
    domain: str,
) -> list[str]:
    """Keep only validated public emails grounded in the scraped email list."""
    valid_scraped = {
        email.strip().lower()
        for email in scraped_emails
        if is_valid_public_email(email, domain, from_mailto=True)
    }

    grounded: set[str] = set()
    if isinstance(llm_contacts, list):
        for item in llm_contacts:
            if not isinstance(item, str):
                continue
            email = item.strip().lower()
            if email in valid_scraped:
                grounded.add(email)

    # Also retain clearly valid scraped company emails if the LLM omitted them.
    normalized_domain = domain.lower().removeprefix("www.")
    for email in valid_scraped:
        _, _, email_domain = email.partition("@")
        if email_domain == normalized_domain or email_domain.endswith("." + normalized_domain):
            grounded.add(email)

    return sorted(grounded)


def _ground_leadership(
    raw_leadership: object,
    allowed_linkedin_urls: set[str],
) -> list[dict]:
    """Validate team members and ensure LinkedIn URLs are actually discovered on the site."""
    if not isinstance(raw_leadership, list):
        return []

    members: list[dict] = []
    seen_names: set[str] = set()

    for entry in raw_leadership:
        if not isinstance(entry, dict):
            continue

        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue

        name = raw_name.strip()
        name_key = name.lower()
        if name_key in seen_names:
            continue

        role = entry.get("role")
        cleaned_role = role.strip() if isinstance(role, str) and role.strip() else None

        linkedin = normalize_linkedin_url(str(entry.get("linkedin_url") or ""))
        if linkedin and linkedin not in allowed_linkedin_urls:
            linkedin = None

        try:
            validated = TeamMember(name=name, role=cleaned_role, linkedin_url=linkedin)
        except Exception:
            continue

        seen_names.add(name_key)
        members.append(validated.model_dump())

    return members


def _build_messages(
    domain: str,
    website_content: str,
    clean_emails: list[str],
    linkedin_context: str,
    external_context: str = "",
) -> list[dict]:
    external_block = f"\nEXTERNAL SEARCH FINDINGS:\n{external_context}\n" if external_context else ""

    prompt = f"""
Analyze the following public website information for lead enrichment.

DOMAIN:
{domain}

WEBSITE CONTENT:
{website_content}

DISCOVERED PUBLIC EMAILS:
{json.dumps(clean_emails, ensure_ascii=False)}

DISCOVERED LINKEDIN LINKS:
{linkedin_context}
{external_block}
Extract:
1. company_overview: Exactly two concise sentences describing what the company does and whom it serves.
2. target_audience: A JSON array of actual customer segments and ideal users supported by the content.
3. contact_points: Public company email addresses chosen strictly from DISCOVERED PUBLIC EMAILS. Omit personal, blog-example, or placeholder addresses.
4. leadership_team: Publicly documented founders, executives, and key leaders who work AT {domain} (do NOT include quoted customers, testimonial authors, or case-study speakers). Each item must have name, role (or null), and linkedin_url (only from DISCOVERED LINKEDIN LINKS when evidence links it to that person, else null).

STRICT RULES:
- Never fabricate names, roles, emails, or URLs.
- Use empty arrays when information is unavailable.
- Use null for unknown optional fields.
- Return only valid JSON matching the requested schema.
""".strip()

    return [
        {
            "role": "system",
            "content": (
                "You are a factual company intelligence extractor. "
                "Never fabricate names, roles, emails, or URLs."
            ),
        },
        {
            "role": "user",
            "content": prompt,
        },
    ]


def _call_groq_with_shrink(
    *,
    model: str,
    domain: str,
    pages: list[dict],
    clean_emails: list[str],
    linkedin_context: str,
    external_context: str = "",
    tracker: UsageTracker | None = None,
) -> str:
    """Call Groq, shrinking the context budget if a request exceeds provider TPM/size limits (413)."""
    context_chars = _env_int("MAX_CONTEXT_CHARS", DEFAULT_MAX_CONTEXT_CHARS)
    page_chars = _env_int("MAX_PAGE_CHARS", DEFAULT_MAX_PAGE_CHARS)

    for attempt in range(3):
        website_content = prepare_website_context(
            pages,
            max_context_chars=context_chars,
            max_page_chars=page_chars,
        )
        messages = _build_messages(
            domain,
            website_content,
            clean_emails,
            linkedin_context,
            external_context=external_context,
        )
        try:
            return _call_groq(model, messages, tracker=tracker)
        except APIStatusError as exc:
            if exc.status_code != 413 or attempt == 2:
                raise
            context_chars = max(3000, context_chars // 2)
            page_chars = max(800, page_chars // 2)

    raise RuntimeError(f"Failed to extract company intelligence for {domain}")


def extract_company_intelligence(
    domain: str,
    pages: list[dict],
    emails: list[str],
    linkedin_urls: list[str],
    linkedin_links: list[dict] | None = None,
    *,
    tracker: UsageTracker | None = None,
    enable_search: bool = False,
    external_findings: list[dict] | None = None,
) -> CompanyIntelligence:
    website_content = prepare_website_context(pages)

    clean_emails = sorted({
        email.strip().lower()
        for email in (emails or [])
        if is_valid_public_email(email, domain, from_mailto=True)
    })

    if not website_content.strip():
        return CompanyIntelligence(
            domain=domain,
            company_overview="Insufficient website information available.",
            target_audience=[],
            contact_points=clean_emails,
            leadership_team=[],
            confidence_score=0.0,
            sources=[],
        )

    normalized_linkedin_urls = sorted({
        norm for u in (linkedin_urls or []) if (norm := normalize_linkedin_url(u))
    })

    if linkedin_links:
        linkedin_context = json.dumps(linkedin_links, ensure_ascii=False)
    else:
        linkedin_context = json.dumps(normalized_linkedin_urls, ensure_ascii=False)

    external_context = ""
    if external_findings:
        external_context = json.dumps(external_findings[:5], ensure_ascii=False)

    model = os.getenv("GROQ_MODEL", DEFAULT_MODEL)

    result = _call_groq_with_shrink(
        model=model,
        domain=domain,
        pages=pages,
        clean_emails=clean_emails,
        linkedin_context=linkedin_context,
        external_context=external_context,
        tracker=tracker,
    )
    raw_data = _parse_json_content(result, domain)

    contact_points = _ground_contact_points(
        raw_data.get("contact_points"),
        clean_emails,
        domain,
    )
    leadership_team = _ground_leadership(
        raw_data.get("leadership_team"),
        set(normalized_linkedin_urls),
    )

    # Optionally enrich missing founder/leader LinkedIn URLs via external search API.
    if enable_search and leadership_team:
        member_models = [TeamMember.model_validate(m) for m in leadership_team]
        enriched_members, _ = enrich_missing_linkedin_urls(member_models, domain)
        leadership_team = [m.model_dump() for m in enriched_members]
    elif enable_search and not leadership_team and not external_findings:
        # Optional external leadership fallback when direct site scraping found zero leaders.
        external_leaders = search_company_leadership(domain, max_results=3)
        if external_leaders:
            ext_linkedin_urls = set(normalized_linkedin_urls) | {
                entry["url"] for entry in external_leaders if entry.get("url")
            }
            retry_raw = _parse_json_content(
                _call_groq_with_shrink(
                    model=model,
                    domain=domain,
                    pages=pages,
                    clean_emails=clean_emails,
                    linkedin_context=json.dumps(sorted(ext_linkedin_urls), ensure_ascii=False),
                    external_context=json.dumps(external_leaders, ensure_ascii=False),
                    tracker=tracker,
                ),
                domain,
            )
            leadership_team = _ground_leadership(
                retry_raw.get("leadership_team"),
                ext_linkedin_urls,
            )

    final_data = {
        "domain": domain,
        "company_overview": raw_data.get("company_overview") or "",
        "target_audience": raw_data.get("target_audience") or [],
        "contact_points": contact_points,
        "leadership_team": leadership_team,
        "sources": [page["url"] for page in pages if page.get("url")],
    }

    final_data["confidence_score"] = calculate_confidence(final_data, pages)

    return CompanyIntelligence.model_validate(final_data)
