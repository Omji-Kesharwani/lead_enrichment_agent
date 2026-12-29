import asyncio
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse
from xml.etree import ElementTree

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from app.cleaner import clean_html

BOT_BLOCK_TITLE_PATTERNS = (
    "just a moment",
    "attention required",
    "access denied",
    "verify you are human",
    "are you a robot",
    "security check",
    "pardon our interruption",
    "ddos-guard",
    "bot verification",
    "challenge validation",
)

BOT_BLOCK_BODY_PATTERNS = (
    "checking your browser before accessing",
    "verify you are human by completing",
    "enable javascript and cookies to continue",
    "please verify you are a human",
    "unusual traffic from your computer network",
    "access to this page has been denied",
    "why have i been blocked",
    "cf-challenge",
    "cf-chl-bypass",
    "captcha-delivery.com",
    "pardon our interruption",
)

TRANSIENT_HTTP_STATUSES = {429, 500, 502, 503, 504}
NOT_FOUND_HTTP_STATUSES = {404, 410}
BLOCKED_HTTP_STATUSES = {403, 406, 451}
FATAL_DNS_ERRORS = ("err_name_not_resolved", "err_address_unreachable")
MAX_PAGE_RETRIES = 1
RETRY_BACKOFF_SECONDS = 1.0

# Keyword buckets ordered from highest company-intelligence value to lowest.
KEYWORD_SCORES: list[tuple[int, tuple[str, ...]]] = [
    (100, ("leadership", "leaders", "executive", "executives", "founders", "founder", "team", "our-team", "founding-team", "management", "board", "people")),
    (85, ("about", "about-us", "company", "our-story", "story", "mission", "who-we-are", "overview")),
    (70, ("contact", "contact-us", "press", "media", "newsroom")),
    (50, ("enterprise", "customers", "customer", "pricing", "solutions", "solution", "platform", "products", "product")),
]

EXACT_SEGMENT_ONLY_KEYWORDS = {
    "team", "management", "people", "board", "leaders", "leadership",
    "executive", "executives", "founder", "founders", "story",
}

EXCLUDED_PATH_SEGMENTS = (
    "/blog/",
    "/blogs/",
    "/docs/",
    "/doc/",
    "/documentation/",
    "/changelog",
    "/release-notes",
    "/legal/",
    "/privacy",
    "/terms",
    "/cookie",
    "/cookies",
    "/gdpr",
    "/ccpa",
    "/login",
    "/signin",
    "/sign-in",
    "/signup",
    "/sign-up",
    "/register",
    "/logout",
    "/oauth",
    "/sso",
    "/cdn-cgi/",
    "/api/",
    "/_next/",
    "/static/",
    "/assets/",
    "/feed",
    "/rss",
    "/tag/",
    "/tags/",
    "/author/",
    "/authors/",
    "/category/",
    "/categories/",
    "/case-studies/",
    "/tutorials/",
    "/guides/",
    "/kb/",
    "/community/",
    "/forum/",
    "/status",
    "/careers/",
    "/jobs/",
    "/custom-agents/",
    "/templates/",
    "/integrations/",
    "/marketplace/",
)

EXCLUDED_EXTENSIONS = (
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
    ".css", ".js", ".mjs", ".map", ".json", ".xml", ".gz", ".zip", ".tar",
    ".mp4", ".mp3", ".webm", ".wav", ".woff", ".woff2", ".ttf", ".eot",
    ".csv", ".txt", ".rss", ".atom",
)

TRACKING_QUERY_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "ref", "source", "fbclid", "gclid", "msclkid", "mc_cid", "mc_eid",
}

EMAIL_PATTERN = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)

INVALID_EMAIL_TLDS = {
    "png", "jpg", "jpeg", "gif", "svg", "webp", "ico", "css", "js", "mjs",
    "ts", "tsx", "jsx", "json", "xml", "woff", "woff2", "ttf", "mp4",
    "mp3", "pdf", "zip", "gz", "local", "internal", "invalid", "test",
}

PLACEHOLDER_EMAIL_DOMAINS = {
    "example.com", "example.org", "example.net", "test.com", "domain.com",
    "company.com", "yourdomain.com", "yoursite.com", "email.com",
    "sentry.io", "wixpress.com", "w3.org", "schema.org", "localhost",
    "acme.com", "foo.com", "bar.com", "sample.com", "demo.com",
    "placeholder.com", "mywebsite.com",
}

PERSONAL_WEBMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk",
    "hotmail.com", "outlook.com", "live.com", "msn.com", "icloud.com",
    "me.com", "aol.com", "proton.me", "protonmail.com", "yandex.com",
    "mail.com", "gmx.com",
}

PLACEHOLDER_LOCAL_PARTS = {
    "noreply", "no-reply", "donotreply", "do-not-reply", "no_reply",
    "user", "username", "yourname", "your-name", "your.name",
    "your.email", "youremail", "name", "email", "test", "example",
    "john", "john.doe", "johndoe", "jane", "jane.doe", "janedoe",
    "firstname", "firstname.lastname", "someone", "you", "me",
    "sample", "demo", "placeholder", "mailer-daemon", "postmaster",
}

CORPORATE_LOCAL_PARTS = {
    "sales", "contact", "info", "hello", "support", "team", "press",
    "media", "legal", "security", "partnerships", "partner", "partners",
    "hi", "help", "billing", "enterprise", "privacy", "founders",
    "founder", "admin", "office", "inquiries", "inquiry", "careers",
    "jobs", "hr", "marketing", "growth", "trust", "abuse", "dmca",
    "compliance", "dpo", "investors", "ir", "pr", "feedback",
}

MAX_SITEMAP_BYTES = 2 * 1024 * 1024
MAX_TOP_LEVEL_SITEMAPS = 6
MAX_CHILD_SITEMAPS = 10


def normalize_hostname(host: str) -> str:
    """Lowercase hostname, strip default ports and leading 'www.' for comparisons."""
    host = (host or "").strip().lower()
    if host.endswith(":80"):
        host = host[:-3]
    elif host.endswith(":443"):
        host = host[:-4]
    if host.startswith("www."):
        host = host[4:]
    return host


def is_same_site(url_host: str, site_host: str) -> bool:
    """Compare two hostnames ignoring case, default ports, and leading 'www.'."""
    return normalize_hostname(url_host) == normalize_hostname(site_host)


def normalize_url(url: str) -> str:
    """Normalize URL by lowercasing scheme/host, stripping fragments, tracking params, and trailing slashes."""
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()

    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]

    path = parsed.path.rstrip("/") or "/"

    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_QUERY_PARAMS
    ]
    query = urlencode(sorted(filtered_query))

    return urlunparse((scheme, netloc, path, "", query, ""))


def canonical_visit_key(url: str) -> str:
    """Deduplication key that treats http/https and www/apex variants as the same page."""
    parsed = urlparse(normalize_url(url))
    return f"{normalize_hostname(parsed.netloc)}{parsed.path}{'?' + parsed.query if parsed.query else ''}"


def is_excluded_url(url: str) -> bool:
    parsed = urlparse(url)
    path_lower = (parsed.path or "/").lower()

    if path_lower.endswith(EXCLUDED_EXTENSIONS):
        return True

    # Ensure trailing slash check works for exact segment matches like /blog or /docs.
    padded_path = path_lower if path_lower.endswith("/") else path_lower + "/"
    return any(segment in padded_path for segment in EXCLUDED_PATH_SEGMENTS)


def score_url(url: str, anchor_text: str = "") -> int:
    """
    Score an internal URL for lead-enrichment value.
    Returns 0 if excluded or not relevant.
    """
    if is_excluded_url(url):
        return 0

    parsed = urlparse(url)
    path = parsed.path.rstrip("/") or "/"
    path_lower = path.lower()
    text_lower = (anchor_text or "").strip().lower()

    # Exact homepage is visited first separately.
    if path_lower == "/":
        return 0

    segments = [seg for seg in path_lower.split("/") if seg]
    segment_set = set(segments)

    best_score = 0
    for score, keywords in KEYWORD_SCORES:
        matched_path = False
        for keyword in keywords:
            if keyword in segment_set:
                matched_path = True
                break
            # Allow hyphenated forms only for non-ambiguous keywords (avoid matching
            # product pages like /features/management-api or /sales-team-agent).
            if keyword not in EXACT_SEGMENT_ONLY_KEYWORDS:
                if re.search(r"(?:^|[^a-z0-9])" + re.escape(keyword) + r"(?:$|[^a-z0-9])", path_lower):
                    matched_path = True
                    break

        if matched_path:
            best_score = max(best_score, score)
            continue

        if text_lower and any(
            re.search(r"(?:^|[^a-z0-9])" + re.escape(keyword) + r"(?:$|[^a-z0-9])", text_lower)
            for keyword in keywords
        ):
            # Only trust anchor text hints for short top-level pages (avoid blog/feature pages).
            if len(segments) <= 2 and not any(suffix in segments[-1] for suffix in ("-api", "-agent", "-sdk")):
                best_score = max(best_score, score - 20)

    if best_score == 0:
        return 0

    # Prefer concise top-level pages (e.g. /about over /resources/company/about-detail).
    depth_penalty = max(0, (len(segments) - 1) * 8)
    query_penalty = 10 if parsed.query else 0

    return max(1, best_score - depth_penalty - query_penalty)


def is_relevant(url: str, anchor_text: str = "") -> bool:
    return score_url(url, anchor_text) > 0


def normalize_linkedin_url(url: str) -> str | None:
    """Validate and canonicalize a LinkedIn /in/ or /company/ URL."""
    if not url:
        return None

    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    if host.endswith(":443"):
        host = host[:-4]
    elif host.endswith(":80"):
        host = host[:-3]

    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return None

    path = parsed.path.rstrip("/")
    path_lower = path.lower()
    if not (path_lower.startswith("/in/") or path_lower.startswith("/company/")):
        return None

    # Ensure there is an actual profile or company slug after the prefix.
    slug = path.split("/", 2)[2] if path.count("/") >= 2 else ""
    if not slug or slug in {"in", "company"}:
        return None

    return f"https://www.linkedin.com{path}"


def is_valid_public_email(
    email: str,
    site_hostname: str,
    *,
    from_mailto: bool = False,
) -> bool:
    """Filter out placeholders, asset strings, and blog-post personal emails."""
    candidate = (email or "").strip().lower()
    if not candidate or not EMAIL_PATTERN.fullmatch(candidate):
        return False

    local, _, domain = candidate.partition("@")
    if not local or not domain or "." not in domain:
        return False

    tld = domain.rsplit(".", 1)[-1]
    if tld in INVALID_EMAIL_TLDS:
        return False

    if domain in PLACEHOLDER_EMAIL_DOMAINS or domain.endswith(".example.com"):
        return False

    if local in PLACEHOLDER_LOCAL_PARTS:
        return False

    # Check if the email belongs to the target company domain (or subdomain).
    normalized_site = normalize_hostname(site_hostname)
    matches_site = domain == normalized_site or domain.endswith("." + normalized_site)

    if from_mailto:
        return True

    # For regex hits from visible body text, reject personal webmail domains
    # and require either matching company domain or a corporate contact alias.
    if domain in PERSONAL_WEBMAIL_DOMAINS:
        return False

    if matches_site:
        return True

    return local in CORPORATE_LOCAL_PARTS


def _sitemap_priority(sitemap_url: str) -> tuple[int, str]:
    lower = sitemap_url.lower()
    if any(bad in lower for bad in ("blog", "post", "docs", "changelog", "tag", "author", "news", "video", "image")):
        return (2, lower)
    if any(good in lower for good in ("page", "main", "company", "marketing", "static", "core", "site")):
        return (0, lower)
    return (1, lower)


def _add_ordered(target: list[str], seen: set[str], value: str) -> None:
    if value and value not in seen:
        seen.add(value)
        target.append(value)


async def discover_sitemap_urls(page, base_url: str, hostname: str) -> dict[str, int]:
    """Discover and score relevant URLs from robots.txt and common sitemap locations."""
    sitemap_urls: list[str] = []
    seen_sitemaps: set[str] = set()

    # Prioritize sitemaps declared in robots.txt first.
    try:
        response = await page.request.get(
            f"{base_url}/robots.txt",
            timeout=10000
        )

        if response.ok:
            robots_text = await response.text()
            for line in robots_text.splitlines():
                if line.lower().startswith("sitemap:"):
                    sitemap_url = line.split(":", 1)[1].strip()
                    if sitemap_url.startswith(("http://", "https://")):
                        _add_ordered(sitemap_urls, seen_sitemaps, sitemap_url)
    except Exception:
        pass

    # Add common fallback sitemap locations after robots.txt entries.
    for path in ("/sitemap.xml", "/sitemap_index.xml", "/sitemap-index.xml"):
        _add_ordered(sitemap_urls, seen_sitemaps, base_url + path)

    discovered: dict[str, int] = {}

    async def read_sitemap(sitemap_url: str) -> list[str]:
        try:
            response = await page.request.get(
                sitemap_url,
                timeout=15000
            )
            if not response.ok:
                return []

            body = await response.body()
            if len(body) > MAX_SITEMAP_BYTES:
                return []

            xml_text = body.decode("utf-8", errors="ignore").lstrip("\ufeff \t\r\n")
            if not xml_text.startswith("<"):
                return []

            root = ElementTree.fromstring(xml_text)
            urls: list[str] = []
            for element in root.iter():
                if element.tag.endswith("loc") and element.text:
                    urls.append(element.text.strip())
            return urls
        except Exception:
            return []

    child_sitemaps: list[str] = []
    seen_children: set[str] = set()

    for sitemap_url in sitemap_urls[:MAX_TOP_LEVEL_SITEMAPS]:
        entries = await read_sitemap(sitemap_url)
        for entry in entries:
            parsed = urlparse(entry)
            if parsed.scheme not in ("http", "https"):
                continue
            if not is_same_site(parsed.netloc, hostname):
                continue

            if parsed.path.lower().endswith(".xml"):
                _add_ordered(child_sitemaps, seen_children, entry)
            else:
                url = normalize_url(entry)
                score = score_url(url)
                if score > discovered.get(url, 0):
                    discovered[url] = score

    # Prioritize core/marketing child sitemaps and cap total fetches.
    for child_sitemap in sorted(child_sitemaps, key=_sitemap_priority)[:MAX_CHILD_SITEMAPS]:
        child_entries = await read_sitemap(child_sitemap)
        for child in child_entries:
            parsed = urlparse(child)
            if parsed.scheme not in ("http", "https"):
                continue
            if not is_same_site(parsed.netloc, hostname):
                continue
            if parsed.path.lower().endswith(".xml"):
                continue

            url = normalize_url(child)
            score = score_url(url)
            if score > discovered.get(url, 0):
                discovered[url] = score

    return discovered


def _clean_input_domain(domain: str) -> tuple[str, str]:
    raw = (domain or "").strip()
    if not raw:
        raise ValueError("Domain cannot be empty.")

    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw

    parsed = urlparse(raw)
    if not parsed.netloc:
        raise ValueError(f"Invalid domain: {domain!r}")

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme for domain: {domain!r}")

    base_url = f"{scheme}://{parsed.netloc.lower()}"
    hostname = normalize_hostname(parsed.netloc)
    return base_url, hostname


def detect_bot_block(status_code: int | None, html: str, text: str) -> str | None:
    """Detect bot-blocker or CAPTCHA challenge pages without attempting to bypass them."""
    lower_html = (html or "").lower()
    lower_text = (text or "").lower()

    title_match = re.search(r"<title[^>]*>(.*?)</title>", lower_html, flags=re.DOTALL)
    title_text = title_match.group(1).strip() if title_match else ""

    for pattern in BOT_BLOCK_TITLE_PATTERNS:
        if pattern in title_text:
            return f"Bot challenge detected in title ('{pattern}')"

    # On blocked/rate-limited HTTP codes or short challenge pages, inspect body markers.
    is_short = len(lower_text) < 2000
    if status_code in BLOCKED_HTTP_STATUSES or status_code in {429, 503} or is_short:
        for pattern in BOT_BLOCK_BODY_PATTERNS:
            if pattern in lower_text or pattern in lower_html:
                return f"Bot challenge detected ('{pattern}')"

    if status_code == 403 and is_short:
        return "HTTP 403 Forbidden (likely bot protection)"

    return None


def _compute_crawl_status(pages: list[dict], diagnostics: dict) -> str:
    has_issues = bool(
        diagnostics["not_found_urls"]
        or diagnostics["bot_blocked_urls"]
        or diagnostics["timed_out_urls"]
        or diagnostics["failed_urls"]
    )
    if pages:
        return "partial" if has_issues else "ok"
    if diagnostics["bot_blocked_urls"]:
        return "blocked"
    return "failed"


def _empty_diagnostics() -> dict:
    return {
        "status": "ok",
        "not_found_urls": [],
        "bot_blocked_urls": [],
        "timed_out_urls": [],
        "failed_urls": [],
        "retries": 0,
    }


def _empty_scrape_result(hostname: str, errors: list[str] | None = None, diagnostics: dict | None = None) -> dict:
    diag = diagnostics or _empty_diagnostics()
    diag["status"] = _compute_crawl_status([], diag)
    return {
        "domain": hostname,
        "pages": [],
        "emails": [],
        "linkedin_urls": [],
        "linkedin_links": [],
        "errors": errors or [],
        "diagnostics": diag,
    }


class CompanyCrawlSession:
    """Reusable resilient Playwright session shared by classic and agentic crawlers."""

    def __init__(self, domain: str, max_pages: int = 7) -> None:
        self.base_url, self.hostname = _clean_input_domain(domain)
        self.max_pages = max(0, max_pages)

        self.visited_keys: set[str] = set()
        self.discovered_links: dict[str, int] = {}
        self.pages: list[dict[str, str]] = []
        self.errors: list[str] = []
        self.emails: set[str] = set()
        self.linkedin_map: dict[str, dict[str, str]] = {}
        self.diagnostics = _empty_diagnostics()
        self.unreachable = False

        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None

    async def __aenter__(self) -> "CompanyCrawlSession":
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=True)
        self._context = await self._browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        )
        self._page = await self._context.new_page()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        for obj, method in (
            (self._context, "close"),
            (self._browser, "close"),
            (self._playwright, "stop"),
        ):
            if obj is not None:
                try:
                    await getattr(obj, method)()
                except Exception:
                    pass

    def _record_unique(self, key: str, url: str) -> None:
        bucket: list[str] = self.diagnostics[key]
        if url not in bucket:
            bucket.append(url)

    async def discover_from_sitemaps(self) -> int:
        if self.unreachable or self._page is None:
            return 0
        sitemap_links = await discover_sitemap_urls(self._page, self.base_url, self.hostname)
        added = 0
        for link, link_score in sitemap_links.items():
            if canonical_visit_key(link) not in self.visited_keys:
                if link_score > self.discovered_links.get(link, 0):
                    self.discovered_links[link] = link_score
                    added += 1
        return added

    def candidate_links(self, limit: int = 15) -> list[dict]:
        """Return top-scored unvisited internal links discovered so far."""
        ranked = sorted(
            (
                (url, score)
                for url, score in self.discovered_links.items()
                if canonical_visit_key(url) not in self.visited_keys
            ),
            key=lambda kv: (-kv[1], len(kv[0]), kv[0]),
        )
        return [{"url": url, "score": score} for url, score in ranked[:limit]]

    def pop_next_candidate(self) -> str | None:
        while self.discovered_links:
            next_url = max(
                self.discovered_links.items(),
                key=lambda kv: (kv[1], -len(kv[0]), kv[0]),
            )[0]
            del self.discovered_links[next_url]
            if canonical_visit_key(next_url) not in self.visited_keys:
                return next_url
        return None

    async def visit_page(self, url: str, *, is_homepage: bool = False) -> dict:
        """Navigate safely to a page with retries, bot-block detection, and safe DOM reads."""
        if self._page is None:
            return {"ok": False, "url": url, "reason": "session_not_started"}

        if self.unreachable:
            return {"ok": False, "url": url, "reason": "domain_unreachable"}

        url = normalize_url(url)
        visit_key = canonical_visit_key(url)

        if visit_key in self.visited_keys:
            return {"ok": False, "url": url, "reason": "already_visited"}
        if len(self.pages) >= self.max_pages:
            return {"ok": False, "url": url, "reason": "max_pages_reached"}

        self.visited_keys.add(visit_key)
        self.discovered_links.pop(url, None)

        for attempt in range(MAX_PAGE_RETRIES + 1):
            try:
                response = await self._page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=25000,
                )
                status_code = response.status if response else None

                if status_code in NOT_FOUND_HTTP_STATUSES:
                    self._record_unique("not_found_urls", url)
                    self.errors.append(f"{url}: HTTP {status_code} (not found)")
                    return {"ok": False, "url": url, "reason": f"http_{status_code}"}

                if status_code in TRANSIENT_HTTP_STATUSES and attempt < MAX_PAGE_RETRIES:
                    self.diagnostics["retries"] += 1
                    await asyncio.sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
                    continue

                if response:
                    content_type = (response.headers.get("content-type") or "").lower()
                    if content_type and "html" not in content_type and "xhtml" not in content_type:
                        return {"ok": False, "url": url, "reason": "non_html"}

                await self._page.wait_for_timeout(1200)

                html = await self._page.content()
                text = clean_html(html)

                block_reason = detect_bot_block(status_code, html, text)
                if block_reason:
                    self._record_unique("bot_blocked_urls", url)
                    self.errors.append(f"{url}: {block_reason}")
                    return {"ok": False, "url": url, "reason": "bot_blocked", "detail": block_reason}

                if status_code is not None and status_code >= 400:
                    self._record_unique("failed_urls", url)
                    self.errors.append(f"{url}: HTTP {status_code}")
                    return {"ok": False, "url": url, "reason": f"http_{status_code}"}

                final_url = normalize_url(self._page.url or url)
                final_parsed = urlparse(final_url)

                if is_homepage and final_parsed.scheme in ("http", "https") and final_parsed.netloc:
                    self.base_url = f"{final_parsed.scheme}://{final_parsed.netloc}"
                    self.hostname = normalize_hostname(final_parsed.netloc)

                final_key = canonical_visit_key(final_url)
                if not is_homepage and final_key != visit_key and final_key in self.visited_keys:
                    return {"ok": False, "url": final_url, "reason": "duplicate_after_redirect"}
                self.visited_keys.add(final_key)

                if text:
                    self.pages.append({
                        "url": final_url,
                        "content": text,
                    })

                new_emails = await self._extract_emails()
                new_linkedin = await self._extract_linkedin(final_url)
                await self._discover_links()

                return {
                    "ok": True,
                    "url": final_url,
                    "content": text,
                    "new_emails": new_emails,
                    "new_linkedin_urls": new_linkedin,
                }

            except PlaywrightTimeoutError:
                if attempt < MAX_PAGE_RETRIES:
                    self.diagnostics["retries"] += 1
                    await asyncio.sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
                    continue
                self._record_unique("timed_out_urls", url)
                self.errors.append(f"{url}: Page loading timed out")
                return {"ok": False, "url": url, "reason": "timeout"}

            except Exception as exc:
                err_msg = str(exc)
                err_lower = err_msg.lower()
                if any(marker in err_lower for marker in FATAL_DNS_ERRORS):
                    self.unreachable = True
                    self._record_unique("failed_urls", url)
                    self.errors.append(f"{url}: {err_msg[:200]}")
                    return {"ok": False, "url": url, "reason": "dns_error"}

                if attempt < MAX_PAGE_RETRIES and any(
                    transient in err_lower
                    for transient in ("net::err_connection_reset", "net::err_timed_out", "net::err_network_changed")
                ):
                    self.diagnostics["retries"] += 1
                    await asyncio.sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
                    continue

                self._record_unique("failed_urls", url)
                self.errors.append(f"{url}: {err_msg[:200]}")
                return {"ok": False, "url": url, "reason": "error", "detail": err_msg[:200]}

        return {"ok": False, "url": url, "reason": "retries_exhausted"}

    async def _extract_emails(self) -> list[str]:
        found_now: list[str] = []
        if self._page is None:
            return found_now

        try:
            mail_links = await self._page.locator('a[href^="mailto:"]').evaluate_all(
                "(elements) => elements.map(e => e.getAttribute('href') || '')"
            )
            for link in mail_links:
                raw_addr = unquote(link[7:]).split("?", 1)[0]
                for part in re.split(r"[,;]", raw_addr):
                    email = part.strip().lower()
                    if is_valid_public_email(email, self.hostname, from_mailto=True):
                        if email not in self.emails:
                            self.emails.add(email)
                            found_now.append(email)
        except Exception:
            pass

        try:
            visible_text = await self._page.locator("body").inner_text(timeout=5000)
            for email in EMAIL_PATTERN.findall(visible_text):
                lowered = email.lower()
                if is_valid_public_email(lowered, self.hostname, from_mailto=False):
                    if lowered not in self.emails:
                        self.emails.add(lowered)
                        found_now.append(lowered)
        except Exception:
            pass

        return found_now

    async def _extract_linkedin(self, final_url: str) -> list[str]:
        found_now: list[str] = []
        if self._page is None:
            return found_now

        try:
            social_links = await self._page.locator('a[href*="linkedin.com/"]').evaluate_all(
                """elements => elements.map(e => ({
                    href: e.href || "",
                    text: (e.innerText || e.getAttribute("aria-label") || "").trim()
                }))"""
            )
            for item in social_links:
                normalized_li = normalize_linkedin_url(item.get("href", ""))
                if not normalized_li:
                    continue
                label = " ".join(str(item.get("text", "")).split())[:120]
                existing = self.linkedin_map.get(normalized_li)
                if not existing or (not existing["text"] and label):
                    self.linkedin_map[normalized_li] = {
                        "url": normalized_li,
                        "text": label,
                        "source_url": final_url,
                    }
                if not existing:
                    found_now.append(normalized_li)
        except Exception:
            pass

        return found_now

    async def _discover_links(self) -> None:
        if self._page is None:
            return

        try:
            links = await self._page.locator("a[href]").evaluate_all(
                """elements => elements.map(e => ({
                    href: e.href || "",
                    text: (e.innerText || "").trim()
                }))"""
            )
            for item in links:
                href = item.get("href", "")
                if not href:
                    continue
                parsed_link = urlparse(href)
                if parsed_link.scheme not in ("http", "https"):
                    continue
                if not is_same_site(parsed_link.netloc, self.hostname):
                    continue

                norm_link = normalize_url(href)
                if canonical_visit_key(norm_link) in self.visited_keys:
                    continue

                link_score = score_url(norm_link, item.get("text", ""))
                if link_score > self.discovered_links.get(norm_link, 0):
                    self.discovered_links[norm_link] = link_score
        except Exception:
            pass

    def to_result(self) -> dict:
        self.diagnostics["status"] = _compute_crawl_status(self.pages, self.diagnostics)
        sorted_linkedin_urls = sorted(self.linkedin_map.keys())
        sorted_linkedin_links = [self.linkedin_map[u] for u in sorted_linkedin_urls]
        return {
            "domain": self.hostname,
            "pages": self.pages,
            "emails": sorted(self.emails),
            "linkedin_urls": sorted_linkedin_urls,
            "linkedin_links": sorted_linkedin_links,
            "errors": self.errors,
            "diagnostics": dict(self.diagnostics),
        }


async def scrape_company(domain: str, max_pages: int = 7) -> dict:
    _, hostname = _clean_input_domain(domain)

    if max_pages <= 0:
        return _empty_scrape_result(hostname)

    try:
        async with CompanyCrawlSession(domain, max_pages=max_pages) as session:
            # 1. Scrape homepage first (also captures canonical www/https redirect).
            await session.visit_page(session.base_url, is_homepage=True)

            # 2. Discover relevant pages using robots.txt & sitemap XML.
            if not session.unreachable:
                await session.discover_from_sitemaps()

            # 3. Always visit the highest-scoring unvisited internal pages next.
            while not session.unreachable and len(session.pages) < session.max_pages:
                next_url = session.pop_next_candidate()
                if not next_url:
                    break
                await session.visit_page(next_url)

            return session.to_result()
    except Exception as exc:
        diag = _empty_diagnostics()
        diag["failed_urls"].append(f"https://{hostname}/")
        return _empty_scrape_result(
            hostname,
            errors=[f"{hostname}: Browser crawl failed ({str(exc)[:200]})"],
            diagnostics=diag,
        )
