"""Expose the lesson helpers under the module name used by the probe.

Keep the original exercise file intact, including the learner's existing work.
"""

from app.observablility import observe_operation, sanitize_trace_event

__all__ = ["sanitize_trace_event", "observe_operation"]
