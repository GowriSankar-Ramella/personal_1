"""M7 multi-step runs (LangGraph): meetings, presentations, emails. Importing this package
registers the three kinds of run and their jobs."""
from assistant.runs import email, meeting, presentation  # noqa: F401  (each calls define(...))
from assistant.runs.engine import DEFINITIONS, RunService

__all__ = ["DEFINITIONS", "RunService"]
