"""Compatibility entry point for the radio dispatch bulletin.

The implementation lives in :mod:`service.domain.dispatch`; this module only
re-exports its public surface so callers that name the subsystem after the
radio (电台) can import it as ``service.domain.radio``.
"""
from .dispatch import (
    DDL,
    CALL_STATUSES,
    CONSEQUENCE_RANK,
    CONSEQUENCE_LABEL,
    STATE_VERDICT,
    STATE_LABEL,
    CounterSpec,
    Demand,
    board,
    dispatch_board,
    dispatch_call,
    dispatch_plan,
    dispatch_point,
    dispatch_promote,
    dispatch_reply,
    normalize_consequence,
    normalize_state,
    parse_counters,
    parse_demand,
    place_call,
    plan,
    point,
    promote,
    record_reply,
    resolve_answer,
)

__all__ = [
    "DDL", "CALL_STATUSES", "CONSEQUENCE_RANK", "CONSEQUENCE_LABEL",
    "STATE_VERDICT", "STATE_LABEL", "CounterSpec", "Demand",
    "board", "dispatch_board", "dispatch_call", "dispatch_plan",
    "dispatch_point", "dispatch_promote", "dispatch_reply",
    "normalize_consequence", "normalize_state", "parse_counters",
    "parse_demand", "place_call", "plan", "point", "promote",
    "record_reply", "resolve_answer",
]
