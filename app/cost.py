import os
from dataclasses import dataclass, field

# Approximate Groq pricing in USD per 1M tokens (override with env vars if needed).
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "openai/gpt-oss-120b": (0.33, 0.71),
    "openai/gpt-oss-20b": (0.10, 0.50),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "llama-3.1-8b-instant": (0.05, 0.08),
    "qwen/qwen3-32b": (0.29, 0.59),
}
DEFAULT_PRICING_PER_1M = (0.33, 0.71)


def _env_float(name: str) -> float | None:
    raw = os.getenv(name)
    if not raw:
        return None
    try:
        value = float(raw)
        return value if value >= 0 else None
    except ValueError:
        return None


def get_model_pricing(model: str) -> tuple[float, float]:
    """Return (input_cost_per_1m, output_cost_per_1m) in USD."""
    default_in, default_out = MODEL_PRICING_PER_1M.get(model, DEFAULT_PRICING_PER_1M)
    env_in = _env_float("GROQ_INPUT_COST_PER_1M")
    env_out = _env_float("GROQ_OUTPUT_COST_PER_1M")
    return (
        env_in if env_in is not None else default_in,
        env_out if env_out is not None else default_out,
    )


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_price, out_price = get_model_pricing(model)
    cost = (prompt_tokens * in_price + completion_tokens * out_price) / 1_000_000.0
    return round(cost, 8)


@dataclass
class UsageTracker:
    """Tracks token consumption and estimated API cost across LLM calls."""

    model: str = ""
    api_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    models_used: list[str] = field(default_factory=list)

    def record(self, usage: object, model: str) -> None:
        if not usage:
            return

        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        total = int(getattr(usage, "total_tokens", 0) or (prompt + completion))

        self.api_calls += 1
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.total_tokens += total
        self.estimated_cost_usd = round(
            self.estimated_cost_usd + estimate_cost_usd(model, prompt, completion),
            8,
        )

        if not self.model:
            self.model = model
        if model and model not in self.models_used:
            self.models_used.append(model)

    def merge(self, other: "UsageTracker") -> None:
        self.api_calls += other.api_calls
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.total_tokens += other.total_tokens
        self.estimated_cost_usd = round(
            self.estimated_cost_usd + other.estimated_cost_usd,
            8,
        )
        if not self.model and other.model:
            self.model = other.model
        for model in other.models_used:
            if model not in self.models_used:
                self.models_used.append(model)

    def to_dict(self) -> dict:
        return {
            "model": self.model or None,
            "api_calls": self.api_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
        }

    def format_line(self) -> str:
        return (
            f"calls={self.api_calls}, "
            f"tokens={self.total_tokens} "
            f"(in={self.prompt_tokens}, out={self.completion_tokens}), "
            f"est_cost=${self.estimated_cost_usd:.6f}"
        )
