import argparse
import asyncio
import json
import os
from pathlib import Path

from dotenv import load_dotenv

from app.agent import DEFAULT_MAX_STEPS, run_agentic_crawl
from app.cost import UsageTracker
from app.extractor import extract_company_intelligence
from app.scraper import scrape_company
from app.search import get_search_provider

load_dotenv()

DEFAULT_COMPANIES = [
    "postman.com",
    "supabase.com",
    "vapi.ai",
]
DEFAULT_MAX_PAGES = 7
DEFAULT_OUTPUT_PATH = Path("output/output.json")


async def process_company(
    domain: str,
    max_pages: int = DEFAULT_MAX_PAGES,
    *,
    use_agent: bool = False,
    max_steps: int = DEFAULT_MAX_STEPS,
    enable_search: bool = True,
) -> tuple[dict, UsageTracker]:
    tracker = UsageTracker()
    mode_label = "agent" if use_agent else "crawler"
    print(f"\n[START] Processing {domain} (mode={mode_label})")

    try:
        # Step 1: Scrape website (classic prioritized crawler or dynamic tool-calling agent).
        if use_agent:
            scraped_data = await run_agentic_crawl(
                domain,
                max_pages=max_pages,
                max_steps=max_steps,
                enable_search=enable_search,
                tracker=tracker,
            )
        else:
            scraped_data = await scrape_company(domain, max_pages=max_pages)

        diagnostics = scraped_data.get("diagnostics", {})
        status = diagnostics.get("status", "ok")

        print(
            f"[SCRAPED] {scraped_data['domain']}: "
            f"{len(scraped_data['pages'])} pages, "
            f"{len(scraped_data['emails'])} emails, "
            f"{len(scraped_data['linkedin_urls'])} LinkedIn links, "
            f"status={status}"
        )

        if scraped_data.get("agent_steps"):
            print(f"[AGENT] {' -> '.join(scraped_data['agent_steps'])}")

        for error in scraped_data["errors"]:
            print(f"[WARNING] {error}")

        # Step 2: Extract company intelligence (with optional search enrichment & token tracking).
        result = extract_company_intelligence(
            domain=scraped_data["domain"],
            pages=scraped_data["pages"],
            emails=scraped_data["emails"],
            linkedin_urls=scraped_data["linkedin_urls"],
            linkedin_links=scraped_data.get("linkedin_links"),
            tracker=tracker,
            enable_search=enable_search,
            external_findings=scraped_data.get("external_findings"),
        )

        print(
            f"[SUCCESS] {scraped_data['domain']} completed "
            f"(confidence={result.confidence_score}, "
            f"leaders={len(result.leadership_team)}, "
            f"contacts={len(result.contact_points)})"
        )
        print(f"[USAGE] {scraped_data['domain']}: {tracker.format_line()}")

        payload = result.model_dump()
        payload["diagnostics"] = diagnostics
        payload["usage"] = tracker.to_dict()
        return payload, tracker

    except Exception as exc:
        print(f"[ERROR] {domain}: {exc}")
        if tracker.api_calls:
            print(f"[USAGE] {domain}: {tracker.format_line()}")

        # A failure for one company must never stop the remaining batch.
        return {
            "domain": domain,
            "company_overview": "Extraction failed.",
            "target_audience": [],
            "contact_points": [],
            "leadership_team": [],
            "confidence_score": 0.0,
            "sources": [],
            "diagnostics": {
                "status": "failed",
                "not_found_urls": [],
                "bot_blocked_urls": [],
                "timed_out_urls": [],
                "failed_urls": [domain],
                "retries": 0,
            },
            "usage": tracker.to_dict(),
            "error": str(exc),
        }, tracker


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape company websites and extract structured lead intelligence using Groq."
    )
    parser.add_argument(
        "domains",
        nargs="*",
        default=DEFAULT_COMPANIES,
        help="Domains to enrich (defaults to postman.com, supabase.com, vapi.ai).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=DEFAULT_MAX_PAGES,
        help=f"Maximum pages to scrape per domain (default: {DEFAULT_MAX_PAGES}).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help=f"Output JSON path (default: {DEFAULT_OUTPUT_PATH}).",
    )
    parser.add_argument(
        "--agent",
        action="store_true",
        help="Use the multi-step Groq tool-calling agent loop for dynamic navigation.",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=DEFAULT_MAX_STEPS,
        help=f"Maximum tool-calling steps per domain in --agent mode (default: {DEFAULT_MAX_STEPS}).",
    )
    parser.add_argument(
        "--no-search",
        action="store_true",
        help="Disable external Tavily/SerpAPI LinkedIn lookup even if API keys are configured.",
    )
    return parser.parse_args()


async def main() -> None:
    args = parse_args()

    if not os.getenv("GROQ_API_KEY"):
        raise ValueError("GROQ_API_KEY is missing in .env")

    enable_search = not args.no_search
    provider = get_search_provider() if enable_search else None
    if provider:
        print(f"[SEARCH] External search enabled via {provider}")
    elif enable_search:
        print("[SEARCH] External search skipped (set TAVILY_API_KEY or SERPAPI_API_KEY to enable)")

    results: list[dict] = []
    batch_tracker = UsageTracker()

    for domain in args.domains:
        result, tracker = await process_company(
            domain,
            max_pages=args.max_pages,
            use_agent=args.agent,
            max_steps=args.max_steps,
            enable_search=enable_search,
        )
        results.append(result)
        batch_tracker.merge(tracker)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(results, indent=4, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    print("\n================================")
    print("ALL COMPANIES PROCESSED")
    print(f"Total Usage: {batch_tracker.format_line()}")
    print(f"Output saved to {args.output}")
    print("================================")


if __name__ == "__main__":
    asyncio.run(main())
