"""Pure-logic accumulator for the Claude panel title-bar cockpit.

Holds the running per-session cost, token totals, and latest context-window
usage, and formats them into a compact title-bar string. No Qt here so it is
unit-testable in isolation: the panel owns one instance, feeds it agent-signal
payloads, and pushes ``format()`` into the title-bar label.
"""
from __future__ import annotations

from dataclasses import dataclass

_SEP = "  ·  "  # middle dot with padding


#: Context use (percent) from which the meter turns amber, then red.
CONTEXT_WARN_PCT = 70.0
CONTEXT_HIGH_PCT = 85.0


def tokens_text(tokens: int) -> str:
    """``124000`` -> ``"124k"``; ``1000000`` -> ``"1M"``."""
    return f"{tokens / 1000:.0f}k" if tokens < 1_000_000 else f"{tokens / 1_000_000:.2g}M"


@dataclass(frozen=True)
class ContextReading:
    """One context-window usage reading, ready for the panel's meter."""

    pct: float  # 0..100
    total: int | None = None  # tokens in the window now
    limit: int | None = None  # the window they are measured against
    auto_compact: bool = False

    @classmethod
    def from_usage(cls, info: dict) -> ContextReading | None:
        """``None`` when the payload carries no usable figure."""
        total, limit = info.get("totalTokens"), info.get("maxTokens")
        auto = bool(info.get("isAutoCompactEnabled", False))
        try:
            if total is not None and limit:
                return cls(max(0.0, 100.0 * float(total) / float(limit)), int(total),
                           int(limit), auto)
            pct = info.get("percentage")
            if pct is None:
                return None
            pct = float(pct)
            # Without token counts the scale is a guess: 0..1 or 0..100.
            return cls(pct * 100.0 if pct <= 1.0 else pct, auto_compact=auto)
        except (TypeError, ValueError):
            return None

    @property
    def level(self) -> str:
        """"ok", "warn" or "high"."""
        if self.pct >= CONTEXT_HIGH_PCT:
            return "high"
        return "warn" if self.pct >= CONTEXT_WARN_PCT else "ok"

    def label(self) -> str:
        text = f"Context {self.pct:.0f}%"
        if self.total is not None and self.limit:
            text += f" · {tokens_text(self.total)} of {tokens_text(self.limit)}"
        return text

    def tooltip(self) -> str:
        lines = ["How much of the conversation the assistant can still hold."]
        if self.total is not None and self.limit:
            lines.append(f"{self.total:,} of {self.limit:,} tokens used.")
        lines.append(
            "When it fills up, the earlier conversation is summarized automatically."
            if self.auto_compact else
            "When it fills up, the assistant cannot continue this conversation."
        )
        return "\n".join(lines)

    def warning(self) -> str:
        """What to tell the user when use first reaches the high mark."""
        tail = ("so it is not summarized partway through." if self.auto_compact
                else "so it does not run out partway through.")
        return (f"This conversation has used {self.pct:.0f}% of the assistant's context. "
                f"Compact it before starting long work, {tail}")


@dataclass
class CockpitState:
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    context_pct: float | None = None  # 0..100; None until the first reading
    auto_compact: bool = False
    show_cost: bool = True  # False for backends without real cost (agy); kept across reset()

    def add_result(self, info: dict) -> None:
        """Accumulate one per-turn ResultMessage payload (cost is per-turn; None = unknown)."""
        cost = info.get("total_cost_usd")
        if cost is not None:
            self.cost_usd += float(cost)
        self.input_tokens += int(info.get("input_tokens") or 0)
        self.output_tokens += int(info.get("output_tokens") or 0)

    def set_context(self, info: dict) -> None:
        """Record the latest context-window usage reading."""
        reading = ContextReading.from_usage(info)
        if reading is not None:
            self.context_pct = reading.pct
        self.auto_compact = bool(info.get("isAutoCompactEnabled", False))

    def reset(self) -> None:
        self.cost_usd = 0.0
        self.input_tokens = 0
        self.output_tokens = 0
        self.context_pct = None
        self.auto_compact = False

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def format(self) -> str:
        """Compact title-bar string; omits segments without data."""
        segments = [f"${self.cost_usd:.4f}"] if self.show_cost else []
        if self.context_pct is not None:
            segments.append(f"{self.context_pct:.0f}% ctx")
        if self.total_tokens:
            segments.append(f"{self.total_tokens / 1000:.1f}k tok")
        return _SEP.join(segments)

    def tooltip(self) -> str:
        lines = [f"Session cost: ${self.cost_usd:.4f}"] if self.show_cost else []
        lines.append(f"Tokens: {self.input_tokens:,} in / {self.output_tokens:,} out")
        if self.context_pct is not None:
            lines.append(f"Context window: {self.context_pct:.1f}% used")
            lines.append(f"Auto-compact: {'on' if self.auto_compact else 'off'}")
        return "\n".join(lines)
