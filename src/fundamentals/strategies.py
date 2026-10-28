"""Server-owned experiment catalogue; variants never grant capabilities."""

from typing import Literal

Strategy = Literal["baseline", "evidence_first"]
STRATEGY_VERSION = "paired-v1"
STRATEGIES = ("baseline", "evidence_first")
