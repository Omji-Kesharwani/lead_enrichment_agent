# 🔎 Lead Enrichment Agent

> Turn a list of company domains into structured, source-grounded lead intelligence — complete with overviews, target audiences, verified public emails, leadership LinkedIn profiles, diagnostics, and per-domain token costs.

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Playwright](https://img.shields.io/badge/Playwright-Chromium-2EAD33?logo=playwright&logoColor=white)
![Groq](https://img.shields.io/badge/LLM-Groq-F55036)
![Pydantic](https://img.shields.io/badge/Schema-Pydantic%20v2-E92063?logo=pydantic&logoColor=white)
![Search](https://img.shields.io/badge/Search-SerpAPI%20%7C%20Tavily-0A66C2)

---

## ✨ What It Does

- **Scrapes smartly, not blindly** — Prioritizes high-signal pages (`leadership`, `about`, `team`, `contact`, `pricing`, `customers`) via internal links and XML sitemaps using Playwright.
- **Adapts with an optional AI agent** — Run with `--agent` to let a Groq tool-calling loop decide which pages to inspect next and when to search externally for missing leaders.
- **Grounds every fact** — Filters placeholder emails, canonicalizes LinkedIn URLs, rejects ungrounded URLs, and computes an evidence-based `confidence_score`.
- **Handles messy real-world sites** — Detects bot-block pages, retries transient errors (`429`, `500`, `502`, `503`, `504`), tracks `404`s, shrinks prompts automatically on HTTP `413` TPM limits, and isolates per-domain failures so one bad site never breaks the batch.
- **Enriches missing LinkedIn profiles** — Optionally queries **SerpAPI** and **Tavily** with automatic fallback and name-token verification.
- **Tracks spend transparently** — Reports API calls, input/output tokens, and estimated USD cost per domain and for the whole batch.

---

## 🏗️ Program Architecture

```mermaid
flowchart TD
    CLI["app/main.py<br/>CLI & Batch Orchestrator"] --> MODE{"--agent flag?"}

    MODE -- "No (default)" --> CRAWL["app/scraper.py<br/>scrape_company()<br/>Deterministic Priority Crawler"]
    MODE -- "Yes" --> AGENT["app/agent.py<br/>run_agentic_crawl()<br/>Groq Tool-Calling Loop"]

    AGENT <--> TOOLS["Agent Tools:<br/>list_candidate_links<br/>fetch_page<br/>search_external_leadership"]
    TOOLS --> SESSION["CompanyCrawlSession<br/>(Playwright + Sitemaps)"]
    CRAWL --> SESSION
    TOOLS -. "External Web Search" .-> SEARCH["app/search.py<br/>SerpAPI / Tavily<br/>with Auto-Fallback"]

    SESSION --> CLEAN["app/cleaner.py<br/>HTML Cleaning &<br/>Boilerplate Deduplication"]
    CLEAN --> EXTRACT["app/extractor.py<br/>Groq Structured Output<br/>+ 413 Shrink/Retry"]

    EXTRACT --> GROUND["Evidence Grounding<br/>Emails & LinkedIn URLs"]
    GROUND --> ENRICH["Missing Leader Lookup<br/>(enrich_missing_linkedin_urls)"]
    ENRICH --> SEARCH

    GROUND --> SCHEMA["app/schemas.py<br/>Pydantic v2 Validation<br/>& Normalization"]
    EXTRACT --> COST["app/cost.py<br/>UsageTracker<br/>Tokens & Est. USD"]
    AGENT --> COST

    SCHEMA --> OUT["output/output.json<br/>Structured Report +<br/>diagnostics + usage"]
    COST --> OUT
```

### End-to-End Pipeline Flow
1. **Orchestration (`main.py`)** — Loads `.env`, parses CLI flags, checks configured search providers, and processes each domain independently.
2. **Collection (`scraper.py` or `agent.py`)** — Opens a `CompanyCrawlSession` in Playwright, loads the homepage, discovers XML sitemaps, and gathers up to `--max-pages` relevant pages along with candidate emails and LinkedIn links.
3. **Cleaning (`cleaner.py`)** — Strips scripts, styles, nav bars, comments, and repeated UI boilerplate while preserving page title and meta description.
4. **Extraction (`extractor.py`)** — Budgets page text (`MAX_CONTEXT_CHARS` / `MAX_PAGE_CHARS`), calls Groq with strict JSON Schema structured outputs (falling back to JSON mode if unsupported), and auto-shrinks context on HTTP `413` responses.
5. **Grounding & Enrichment (`extractor.py` + `search.py`)** — Keeps only validated public emails and discovered LinkedIn URLs. If search keys are set, fills missing leader LinkedIn URLs (or searches externally if zero leaders were found on-site).
6. **Validation & Accounting (`schemas.py` + `cost.py`)** — Normalizes fields through Pydantic v2 models, computes `confidence_score`, attaches crawl `diagnostics` and token `usage`, and writes `output/output.json`.

---

## 🗂️ What Each File Does

```text
lead-enrichment-agent/
├── app/
│   ├── main.py         # CLI entry point & batch runner
│   ├── scraper.py      # Resilient Playwright crawler & URL/email/LinkedIn utils
│   ├── agent.py        # Multi-step Groq tool-calling research loop
│   ├── cleaner.py      # HTML → concise, deduplicated text extractor
│   ├── extractor.py    # Groq LLM extraction, 413 retry, grounding & scoring
│   ├── search.py       # SerpAPI & Tavily integration with smart fallback
│   ├── schemas.py      # Pydantic v2 data models & validators
│   └── cost.py         # Token counter & USD cost estimator
├── output/
│   └── output.json     # Generated enrichment report
├── .env.example        # Environment variable template
├── requirements.txt    # Python dependencies
└── README.md           # You are here
```

| File | Role | Key Highlights |
|---|---|---|
| [`app/main.py`](app/main.py) | **Conductor** | Parses CLI flags (`--agent`, `--max-pages`, `--max-steps`, `--no-search`, `--output`), runs domains sequentially with failure isolation, prints live progress and batch cost totals, and saves JSON output. |
| [`app/scraper.py`](app/scraper.py) | **Web Collector** | Defines `CompanyCrawlSession` and `scrape_company()`. Handles `www.` redirects, XML sitemap discovery, keyword URL scoring (`100` leadership → `50` product/pricing), path/extension exclusions, bot-block detection (`403`/`406`/`451` + challenge patterns), transient retries (`429`/`5xx`), `404`/`410` tracking, public email filtering, and LinkedIn canonicalization. |
| [`app/agent.py`](app/agent.py) | **Autonomous Navigator** | Implements `run_agentic_crawl()` — a Groq tool-calling loop with 3 tools (`list_candidate_links`, `fetch_page`, `search_external_leadership`). Reads excerpts, decides which pages to visit next, triggers external leadership searches mid-crawl, and falls back to the deterministic crawler if it stops early or encounters an error. |
| [`app/cleaner.py`](app/cleaner.py) | **Text Refiner** | Uses BeautifulSoup to keep `<title>` and meta descriptions, drop non-content tags (`script`, `style`, `svg`, `nav`, `iframe`, etc.) and comments, collapse repeated short UI labels (≤ 40 chars), and cap output at `15,000` chars per page. |
| [`app/extractor.py`](app/extractor.py) | **Intelligence Engine** | Lazily initializes the Groq client, prioritizes high-value pages in the prompt budget, requests strict JSON Schema output (`ExtractedCompanyData`) with JSON-mode fallback, halves context budget up to 2× on HTTP `413` errors, grounds emails/LinkedIn links against actual evidence, triggers search enrichment, and calculates `confidence_score`. |
| [`app/search.py`](app/search.py) | **External Lookup** | Wraps **SerpAPI** and **Tavily**. Prefers SerpAPI for `site:linkedin.com/in` queries (and Tavily otherwise), falls back automatically across configured providers on errors or empty results, and checks name-token overlap (`_name_matches_result`) before accepting a LinkedIn profile. |
| [`app/schemas.py`](app/schemas.py) | **Data Contract** | Pydantic v2 models (`TeamMember`, `UsageSummary`, `ExtractedCompanyData`, `CompanyIntelligence`) that strip whitespace, normalize optional fields to `None`, deduplicate audiences/sources, and lowercase-sort contact emails. |
| [`app/cost.py`](app/cost.py) | **Cost Meter** | `UsageTracker` accumulates `api_calls`, `prompt_tokens`, `completion_tokens`, `total_tokens`, and estimated USD cost across single domains and full batches using built-in Groq pricing (overridable via `.env`). |

---

## ⚔️ Two Modes: `crawler` vs `--agent`

| Aspect | `mode=crawler` (default) | `mode=agent` (`--agent`) |
|---|---|---|
| **Navigation** | Fixed priority rules over links & sitemaps | LLM reads page excerpts and picks URLs dynamically |
| **External search timing** | Only *after* extraction to fill missing LinkedIn URLs | Actively *during* crawling when leadership is missing |
| **Fallback safety** | Built-in retry & error diagnostics | Auto-fills remaining pages with the deterministic crawler |
| **Sample benchmark (3 domains)** | `5` calls · `19,949` tokens · `~$0.007` | `16` calls · `29,655` tokens · `~$0.011` |
| **Best for** | Fast, low-cost runs on well-structured sites | Sparse sites where founders/executives aren't listed prominently |

> **Tip:** Both modes share the same `CompanyCrawlSession`, cleaner, extractor, search fallback, and Pydantic schemas. Only the page-discovery loop changes!

---

## 🧭 External Search Routing & Fallback

You can configure `TAVILY_API_KEY`, `SERPAPI_API_KEY`, or **both**:

| Query Type | Primary Provider | Fallback Provider |
|---|---|---|
| `site:linkedin.com/in` lookups | **SerpAPI** *(if set)* | **Tavily** |
| General web searches | **Tavily** *(if set)* | **SerpAPI** |

If the primary provider throws an error or returns zero results, `search_web_results()` seamlessly retries with the fallback provider. If only one key is set, that provider handles all queries.

---

## 📊 Confidence Score Breakdown

`calculate_confidence()` in [`app/extractor.py`](app/extractor.py) scores each domain from `0.0` to `1.0` purely on evidence coverage:

| Signal | Points |
|---|---:|
| `company_overview` present | `+0.30` |
| `target_audience` non-empty | `+0.20` |
| `leadership_team` non-empty | `+0.20` |
| `contact_points` non-empty | `+0.10` |
| Pages scraped (`1` / `2` / `3–4` / `5+`) | `+0.05` / `+0.10` / `+0.15` / `+0.20` |

---

## 🚀 Quick Start

### 1. Create a virtual environment (Python 3.11+ recommended)

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

### 2. Install dependencies & Playwright Chromium

```powershell
pip install -r requirements.txt
playwright install chromium
```

### 3. Configure `.env`

```powershell
Copy-Item .env.example .env
```

| Variable | Required | Default | Purpose |
|---|---:|---|---|
| `GROQ_API_KEY` | Yes | — | Groq API key for extraction and `--agent` tool calling |
| `GROQ_MODEL` | No | `openai/gpt-oss-120b` | Model used for extraction and agent decisions |
| `TAVILY_API_KEY` | No | — | External search via Tavily |
| `SERPAPI_API_KEY` | No | — | External search via SerpAPI (preferred for LinkedIn lookups) |
| `MAX_CONTEXT_CHARS` | No | `12000` | Total website character budget sent to the LLM |
| `MAX_PAGE_CHARS` | No | `2500` | Per-page cap so later pages aren't starved |
| `GROQ_INPUT_COST_PER_1M` | No | model table | Override USD input cost per 1M tokens |
| `GROQ_OUTPUT_COST_PER_1M` | No | model table | Override USD output cost per 1M tokens |

---

## 🧪 Usage Examples

```powershell
# Default crawler mode across postman.com, supabase.com, vapi.ai
python -m app.main

# Agent mode (dynamic navigation + mid-crawl LinkedIn search)
python -m app.main --agent --max-steps 5

# Custom domains, page budget, and output file
python -m app.main postman.com supabase.com --agent --max-pages 7 --output output/output.json

# Disable external search even if API keys are set
python -m app.main acme.com --no-search
```

---

## 📦 Sample Output (`output/output.json`)

```json
{
    "domain": "postman.com",
    "company_overview": "Postman provides an API platform that streamlines the entire API lifecycle, enabling developers and organizations to design, test, secure, and manage APIs efficiently. It serves software developers, engineering teams, and enterprises that need robust API governance and collaboration tools.",
    "target_audience": [
        "Software developers and engineering teams",
        "Enterprise IT and product organizations",
        "API-first companies seeking governance and security"
    ],
    "contact_points": [
        "help@postman.com",
        "info-jp@postman.com",
        "info@postman.com"
    ],
    "leadership_team": [
        {
            "name": "Abhinav Asthana",
            "role": "CEO",
            "linkedin_url": "https://www.linkedin.com/in/abhinavasthana"
        }
    ],
    "confidence_score": 1.0,
    "sources": [
        "https://www.postman.com/",
        "https://www.postman.com/company/about-postman"
    ],
    "diagnostics": {
        "status": "ok",
        "not_found_urls": [],
        "bot_blocked_urls": [],
        "timed_out_urls": [],
        "failed_urls": [],
        "retries": 0
    },
    "usage": {
        "model": "openai/gpt-oss-120b",
        "api_calls": 4,
        "prompt_tokens": 7153,
        "completion_tokens": 497,
        "total_tokens": 7650,
        "estimated_cost_usd": 0.002713
    }
}
```
