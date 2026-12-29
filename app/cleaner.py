from bs4 import BeautifulSoup, Comment

UNWANTED_TAGS = [
    "script",
    "style",
    "svg",
    "noscript",
    "iframe",
    "template",
    "canvas",
    "video",
    "audio",
    "nav",
]

MAX_CLEAN_HTML_CHARS = 15000


def clean_html(html: str, max_chars: int = MAX_CLEAN_HTML_CHARS) -> str:
    """Extract concise, readable text and metadata from raw HTML."""
    if not html or not html.strip():
        return ""

    soup = BeautifulSoup(html, "html.parser")

    # Capture concise page metadata before removing tags.
    metadata_lines: list[str] = []
    if soup.title and soup.title.string:
        title = " ".join(soup.title.string.split())
        if title:
            metadata_lines.append(f"Title: {title}")

    description = ""
    for attrs in (
        {"name": "description"},
        {"property": "og:description"},
        {"name": "twitter:description"},
    ):
        meta = soup.find("meta", attrs=attrs)
        if meta and meta.get("content"):
            description = " ".join(str(meta["content"]).split())
            if description:
                metadata_lines.append(f"Description: {description}")
                break

    # Remove HTML comments.
    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()

    # Remove non-content elements safely (skip nodes already removed with a parent).
    for tag in soup.find_all(UNWANTED_TAGS):
        if not tag.decomposed:
            tag.decompose()

    # Prefer body text so head elements are not duplicated.
    root = soup.body if soup.body else soup
    text = root.get_text(separator="\n")

    lines: list[str] = []
    seen_short_lines: set[str] = set()

    for raw_line in text.splitlines():
        line = " ".join(raw_line.split())
        if not line:
            continue

        # Collapse repeated short UI boilerplate lines (e.g. "Copy", "Learn more").
        if len(line) <= 40:
            lowered = line.lower()
            if lowered in seen_short_lines:
                continue
            seen_short_lines.add(lowered)

        # Avoid repeating the exact consecutive line.
        if lines and lines[-1] == line:
            continue

        lines.append(line)

    combined_lines = metadata_lines + lines
    cleaned_text = "\n".join(combined_lines)

    return cleaned_text[:max_chars]
