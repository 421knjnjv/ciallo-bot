"""emotion-core v1.0 public interface."""

from .config import VERSION, RULE_VERSION
from .engine import Engine
from .schemas import Event, Observation, Plan, Record, Result

__all__ = [
    "Engine",
    "Event",
    "Observation",
    "Plan",
    "Record",
    "Result",
    "VERSION",
    "RULE_VERSION",
]

