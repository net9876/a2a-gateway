"""A2A Gateway: governed entry point between A2A callers and agents."""

import os

# The a2a-sdk's own (legacy) tracing wraps SDK internals and is read at import time. The
# gateway makes its own spans, which never carry message data (OBS-001, ADR 0005); turn the
# SDK's off unless the operator set the variable.
os.environ.setdefault("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED", "false")

__version__ = "0.1.0"
