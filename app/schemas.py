from typing import Optional

from pydantic import BaseModel, Field, field_validator


def _strip_or_none(value: object) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    cleaned = str(value).strip()
    return cleaned or None


def _dedupe_preserve_order(items: list[str], *, lower: bool = False) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        cleaned = item.strip()
        if not cleaned:
            continue
        if lower:
            cleaned = cleaned.lower()
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
    return result


class TeamMember(BaseModel):
    name: str = Field(description="Full name of the leader or team member.")
    role: Optional[str] = Field(
        default=None,
        description="Job title or role supported by website evidence."
    )
    linkedin_url: Optional[str] = Field(
        default=None,
        description="Verified LinkedIn profile URL from discovered links, or null."
    )

    @field_validator("name", mode="before")
    @classmethod
    def clean_name(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("Team member name must be a string.")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Team member name cannot be empty.")
        return cleaned

    @field_validator("role", "linkedin_url", mode="before")
    @classmethod
    def clean_optional_text(cls, value: object) -> Optional[str]:
        return _strip_or_none(value)


class UsageSummary(BaseModel):
    model: Optional[str] = None
    api_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0


class ExtractedCompanyData(BaseModel):
    """Schema requested directly from the LLM (domain/sources/confidence are set in code)."""

    company_overview: str = Field(
        description="Exactly two concise sentences describing the company."
    )
    target_audience: list[str] = Field(
        default_factory=list,
        description="Actual customer segments and ideal users supported by evidence."
    )
    contact_points: list[str] = Field(
        default_factory=list,
        description="Verified public company email addresses only."
    )
    leadership_team: list[TeamMember] = Field(
        default_factory=list,
        description="Publicly documented founders, executives, and key leaders."
    )


class CompanyIntelligence(BaseModel):
    domain: str = Field(description="Normalized company domain.")

    company_overview: str = Field(
        description="A concise two-sentence company description."
    )

    target_audience: list[str] = Field(
        default_factory=list,
        description="Ideal customers and users."
    )

    contact_points: list[str] = Field(
        default_factory=list,
        description="Public company email addresses."
    )

    leadership_team: list[TeamMember] = Field(
        default_factory=list,
        description="Verified leaders and team members."
    )

    confidence_score: float = Field(
        ge=0.0,
        le=1.0,
        description="Evidence-coverage confidence score between 0.0 and 1.0."
    )

    sources: list[str] = Field(
        default_factory=list,
        description="Scraped URLs used as evidence."
    )

    @field_validator("domain", "company_overview", mode="before")
    @classmethod
    def clean_required_text(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @field_validator("target_audience", "contact_points", "sources", mode="before")
    @classmethod
    def convert_to_list(cls, value: object) -> list[str]:
        if value is None:
            return []

        if isinstance(value, str):
            return [
                item.strip()
                for item in value.replace(";", ",").split(",")
                if item.strip()
            ]

        if isinstance(value, (list, tuple, set)):
            return [
                str(item).strip()
                for item in value
                if item is not None and str(item).strip()
            ]

        return value  # type: ignore[return-value]

    @field_validator("target_audience", mode="after")
    @classmethod
    def dedupe_audience(cls, value: list[str]) -> list[str]:
        return _dedupe_preserve_order(value)

    @field_validator("contact_points", mode="after")
    @classmethod
    def normalize_contacts(cls, value: list[str]) -> list[str]:
        return sorted(_dedupe_preserve_order(value, lower=True))

    @field_validator("sources", mode="after")
    @classmethod
    def dedupe_sources(cls, value: list[str]) -> list[str]:
        return _dedupe_preserve_order(value)
