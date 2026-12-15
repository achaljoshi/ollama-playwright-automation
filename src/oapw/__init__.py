"""oapw — Ollama + Playwright AI Automation Framework."""

import logging as _logging
import os as _os

# Local-first: never let the vector store phone home, whatever its client settings say.
_os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
# With telemetry off, chromadb 0.5 still calls posthog.capture() with an old signature that newer posthog
# rejects before sending anything; the resulting "Failed to send telemetry" lines are noise, not traffic.
_logging.getLogger("chromadb.telemetry.product.posthog").setLevel(_logging.CRITICAL)

__version__ = "0.1.0"
