"""What an eval run's model usage costs, from the rates on Groq's own invoice (October 2026 invoice, checked
2026-11-28). The admin console's rate card (`admin_monitor_service.ACCOUNTS`) still carries an old $0.75 output price
and no cached-input price, so this file is the one the cost-cutting work is measured against.

USD per million tokens: (input, cached input, output). A model that is not listed falls back to the 120b rate, which
overstates a cheaper model rather than hiding its cost.
"""

USD_TO_INR = 88.0

GROQ_RATES_USD_PER_MILLION: dict[str, tuple[float, float, float]] = {
    "openai/gpt-oss-120b": (0.15, 0.075, 0.60),
    "openai/gpt-oss-20b": (0.075, 0.0375, 0.30),
}
_FALLBACK = GROQ_RATES_USD_PER_MILLION["openai/gpt-oss-120b"]


def llm_cost_inr(model: str | None, prompt_tokens: int, cached_tokens: int, completion_tokens: int) -> float:
    """Rupees for one model's usage. `prompt_tokens` is the TOTAL input (cached included); the cached part is billed at
    the cached rate and only the rest at the full input rate."""
    rate_in, rate_cached, rate_out = GROQ_RATES_USD_PER_MILLION.get(model or "", _FALLBACK)
    cached = min(max(cached_tokens, 0), max(prompt_tokens, 0))
    fresh = max(prompt_tokens, 0) - cached
    usd = (fresh * rate_in + cached * rate_cached + max(completion_tokens, 0) * rate_out) / 1_000_000
    return usd * USD_TO_INR
