"""Provider usage reconciliation — compare Loom-tracked usage against
provider-reported usage (Anthropic, OpenAI) to surface shadow traffic.

Part of AIProjects-8rl7. Each ingestion adapter fetches usage from a
provider's admin/usage API and normalizes it into `ProviderUsageRecord`;
`comparison` diffs those against Loom's own metrics (AIProjects-srdn).
"""

from .comparison import UsageComparison, UsageDiscrepancy, compare_usage, get_loom_usage_by_window
from .models import ProviderUsageRecord

__all__ = [
    "ProviderUsageRecord",
    "UsageComparison",
    "UsageDiscrepancy",
    "compare_usage",
    "get_loom_usage_by_window",
]
