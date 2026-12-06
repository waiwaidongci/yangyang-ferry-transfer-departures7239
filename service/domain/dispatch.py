"""Radio dispatch bulletin for the last ferry window.

Two ticket counters wait on answers about itineraries that depend on boats
whose reports have gone stale.  Before the last departure the radio can carry
only one query per time slot, so the bulletin:

1. takes the itineraries the two counters are waiting on and intersects them
   with the boats whose boat reports are expired (``stale`` notices);
2. for every candidate runs the connection ranking twice -- once with the
   boat assumed still sailing (开船) and once with it assumed suspended
   (停航) -- and compares the counter's first choice in the two trials;
3. exempts a boat from the radio call when the first choice is identical in
   both worlds (首选都一样的免问);
4. orders the remaining boats by the harm a suspension would cause.  Two
   passengers stranded with no boat tonight outrank ten passengers moved onto
   a slower boat, so severity of consequence beats headcount;
5. records radio calls against a single-slot gate (同一时段只能叫出一艘) and
   correlates every reply with the original call, including late replies;
6. answers a counter from the newest authoritative boat report when one has
   already arrived, instead of trusting the late reply payload.
"""
from dataclasses import dataclass
import uuid

from . import journeys, notices, timetable
from .timetable import minute, name

# ---------------------------------------------------------------------------
# Constants and persistence
# ---------------------------------------------------------------------------

STATE_RUNNING = "running"
STATE_CANCELLED = "cancelled"
STATE_RESTORED = "restored"
REPLY_STATES = (STATE_RUNNING, STATE_CANCELLED, STATE_RESTORED)

# Consequence ordering: smaller rank is the more severe suspension outcome.
CONSEQUENCE_RANK = {
    "no_service": 0,      # 今晚无船 / stranded
    "slow_boat": 1,       # 换坐慢船 (still gets a boat, but slower)
    "reroute": 2,         # another ordinary sailing absorbs the passengers
    "unknown": 3,
}
CONSEQUENCE_LABEL = {
    "no_service": "今晚无船",
    "slow_boat": "改乘慢船",
    "reroute": "改乘其他船",
    "unknown": "影响待核",
}
STATE_VERDICT = {
    STATE_RUNNING: "sailing",
    STATE_RESTORED: "restored",
    STATE_CANCELLED: "suspended",
}
STATE_LABEL = {
    STATE_RUNNING: "开船",
    STATE_RESTORED: "复航",
    STATE_CANCELLED: "停航",
}

_CONSEQUENCE_ALIASES = {
    "no_service": "no_service", "noservice": "no_service", "no_boat": "no_service",
    "stranded": "no_service", "stranding": "no_service", "none": "no_service",
    "无船": "no_service", "今晚无船": "no_service", "滞留": "no_service",
    "slow_boat": "slow_boat", "slowboat": "slow_boat", "slow": "slow_boat",
    "slow_replacement": "slow_boat", "slow alternative": "slow_boat",
    "慢船": "slow_boat", "乘慢船": "slow_boat", "换坐慢船": "slow_boat",
    "坐慢船": "slow_boat",
    "reroute": "reroute", "rerouted": "reroute", "alternative": "reroute",
    "replacement": "reroute", "transfer": "reroute",
    "改乘": "reroute", "换乘": "reroute", "改船": "reroute", "换船": "reroute",
    "unknown": "unknown", "unclear": "unknown", "待核": "unknown",
}
_STATE_ALIASES = {
    "running": STATE_RUNNING, "sailing": STATE_RUNNING, "open": STATE_RUNNING,
    "on": STATE_RUNNING, "运行": STATE_RUNNING, "开船": STATE_RUNNING,
    "正常": STATE_RUNNING, "在航": STATE_RUNNING,
    "cancelled": STATE_CANCELLED, "canceled": STATE_CANCELLED,
    "suspended": STATE_CANCELLED, "closed": STATE_CANCELLED, "stop": STATE_CANCELLED,
    "stopped": STATE_CANCELLED, "停航": STATE_CANCELLED, "取消": STATE_CANCELLED,
    "撤班": STATE_CANCELLED, "停开": STATE_CANCELLED,
    "restored": STATE_RESTORED, "resumed": STATE_RESTORED, "reopened": STATE_RESTORED,
    "复航": STATE_RESTORED, "恢复": STATE_RESTORED, "恢复航行": STATE_RESTORED,
}

CALL_STATUSES = ("queued", "calling", "answered", "closed")
# A slot stays owned once a transmission went out; queued calls wait for a
# later slot and are promoted explicitly.
SLOT_OWNING_STATUSES = ("calling", "answered")

DDL = (
    """CREATE TABLE IF NOT EXISTS dispatch_call (
        call_id TEXT PRIMARY KEY,
        slot INTEGER NOT NULL CHECK (slot BETWEEN 0 AND 2879),
        boat TEXT NOT NULL,
        counter TEXT NOT NULL DEFAULT '',
        consequence TEXT NOT NULL DEFAULT 'unknown',
        severity INTEGER NOT NULL DEFAULT 3 CHECK (severity BETWEEN 0 AND 3),
        passengers INTEGER NOT NULL DEFAULT 0 CHECK (passengers >= 0),
        plan_order INTEGER,
        status TEXT NOT NULL CHECK (status IN ('queued','calling','answered','closed')),
        created_at INTEGER NOT NULL,
        created_via TEXT NOT NULL DEFAULT 'dispatch-call'
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS dispatch_slot_one_call
       ON dispatch_call(slot) WHERE status IN ('calling','answered')""",
    """CREATE TABLE IF NOT EXISTS dispatch_reply (
        reply_id TEXT PRIMARY KEY,
        call_id TEXT NOT NULL REFERENCES dispatch_call(call_id),
        boat TEXT NOT NULL,
        state TEXT NOT NULL,
        sequence INTEGER,
        received INTEGER,
        arrived_at INTEGER,
        late INTEGER NOT NULL DEFAULT 0 CHECK (late IN (0,1)),
        superseded INTEGER NOT NULL DEFAULT 0 CHECK (superseded IN (0,1)),
        answer_source TEXT NOT NULL DEFAULT 'reply',
        created_at INTEGER NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS dispatch_reply_call ON dispatch_reply(call_id)""",
)


# ---------------------------------------------------------------------------
# Request parsing
# ---------------------------------------------------------------------------

def _opt_name(value):
    if value is None:
        return None
    return name(value)


def _count(value, default=1, maximum=100000):
    if value is None:
        return default
    if type(value) is not int or value < 0 or value > maximum:
        raise ValueError(f"Expected a passenger count between 0 and {maximum}")
    return value


def _optional_minute(value):
    if value is None:
        return None
    return minute(value)


def normalize_consequence(value):
    if value is None:
        return "unknown"
    if not isinstance(value, str):
        raise ValueError("Consequence must be a string")
    key = value.strip().lower().replace("_", " ").replace("-", " ")
    key = " ".join(key.split())
    if key in _CONSEQUENCE_ALIASES:
        return _CONSEQUENCE_ALIASES[key]
    compact = value.strip()
    if compact in _CONSEQUENCE_ALIASES:
        return _CONSEQUENCE_ALIASES[compact]
    # Chinese phrases are matched on their raw text as well.
    for alias, canonical in _CONSEQUENCE_ALIASES.items():
        if alias in compact:
            return canonical
    return "unknown"


def normalize_state(value):
    if value is None:
        raise ValueError("A reply needs the boat state")
    if not isinstance(value, str):
        raise ValueError("Boat state must be a string")
    key = value.strip().lower()
    if key in _STATE_ALIASES:
        return _STATE_ALIASES[key]
    for alias, canonical in _STATE_ALIASES.items():
        if alias in value:
            return canonical
    raise ValueError(f"Unknown boat state {value!r}")


def _alternative(value):
    if value is None:
        return None
    if isinstance(value, str):
        return _opt_name(value)
    if isinstance(value, dict):
        return _opt_name(value.get("boat", value.get("id", value.get("name"))))
    raise ValueError("Alternative boat must be an identifier or object")


def _boat_entries(value):
    """Normalize a boat reference list (strings or {boat: ...} objects)."""
    if value is None:
        return []
    if isinstance(value, (str, dict)):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("Boat references must be a string or list")
    boats, seen = [], set()
    for item in value:
        if isinstance(item, dict):
            boat = _opt_name(item.get("boat", item.get("id", item.get("name"))))
        else:
            boat = _opt_name(item)
        if boat and boat not in seen:
            seen.add(boat)
            boats.append(boat)
    return boats


@dataclass(frozen=True)
class Demand:
    counter: str
    key: str | None
    boats: tuple[str, ...]
    origin: str | None
    destination: str | None
    accessible: bool
    passengers: int
    consequence: str
    target: str | None
    alternative: str | None


@dataclass(frozen=True)
class CounterSpec:
    counter: str
    origin: str | None
    destination: str | None
    accessible: bool
    demands: tuple[Demand, ...]


def _bool_option(value, default=False):
    if value is None:
        return default
    if type(value) is not bool:
        raise ValueError("Accessible option must be a boolean")
    return value


def _first_present(row, keys):
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return None


def parse_demand(row, counter, default_origin=None, default_destination=None,
                 default_accessible=False):
    if isinstance(row, str):
        row = {"boat": row}
    if not isinstance(row, dict):
        raise ValueError("Waiting itinerary must be an object or boat identifier")
    key = _opt_name(_first_present(row, ("key", "itinerary", "route", "trip")))

    boats = _boat_entries(_first_present(row, ("boats", "sailings", "sailing", "boat")))
    if not boats:
        legs = row.get("legs")
        if isinstance(legs, list):
            leg_refs = [
                (leg.get("sailing", leg.get("boat")) if isinstance(leg, dict) else leg)
                for leg in legs
            ]
            boats = _boat_entries(leg_refs)
    if not boats and key and ("/" in key or "＋" in key or "+" in key):
        separator = "＋" if "＋" in key else ("+" if "+" in key else "/")
        boats = tuple(b for b in (_opt_name(part) for part in key.split(separator)) if b)

    impact = row.get("impact", row.get("effect"))
    impact_consequence = None
    impact_boat = None
    impact_alternative = None
    impact_passengers = None
    if isinstance(impact, str):
        impact_consequence = impact
    elif isinstance(impact, dict):
        impact_consequence = _first_present(
            impact, ("consequence", "type", "kind", "outcome", "effect"))
        impact_boat = _opt_name(_first_present(impact, ("boat", "target", "sailing")))
        impact_alternative = _alternative(_first_present(
            impact, ("alternative", "replacement", "slow_boat", "backup")))
        impact_passengers = _first_present(impact, ("passengers", "people", "headcount", "pax"))

    raw_consequence = _first_present(
        row, ("consequence", "outcome", "if_cancelled", "cancellation", "impact"))
    if isinstance(raw_consequence, dict):
        raw_consequence = raw_consequence.get("consequence") or raw_consequence.get("type")
    consequence = normalize_consequence(impact_consequence or raw_consequence)

    alternative = _alternative(_first_present(
        row, ("alternative", "replacement", "slow_boat", "backup", "reroute_boat"))) \
        or impact_alternative
    target = _opt_name(_first_present(row, ("target", "affected_boat"))) or impact_boat \
        or (boats[0] if boats else None)

    explicit_pax = _first_present(row, ("passengers", "people", "headcount", "pax", "count"))
    if explicit_pax is None and impact_passengers is not None:
        explicit_pax = impact_passengers
    passengers = _count(explicit_pax, default=1)

    origin = _opt_name(_first_present(row, ("origin", "from", "departure_port", "departure"))) \
        or default_origin
    destination = _opt_name(
        _first_present(row, ("destination", "to", "arrival_port", "arrival"))) \
        or default_destination
    accessible = _bool_option(row.get("accessible"), default_accessible)

    if not boats and not target and not key:
        raise ValueError("A waiting itinerary needs a boat or itinerary key")
    return Demand(counter=counter, key=key, boats=tuple(boats) or ((target,) if target else ()),
                  origin=origin, destination=destination, accessible=accessible,
                  passengers=passengers, consequence=consequence, target=target,
                  alternative=alternative)


def parse_counters(data):
    if not isinstance(data, dict):
        raise ValueError("Dispatch request must be an object")
    raw = data.get("counters")
    if raw is None:
        waiting = data.get("waiting", data.get("requests",
                          data.get("itineraries", data.get("journeys"))))
        if waiting is None:
            raise ValueError("dispatch-plan needs the two counters' waiting itineraries")
        raw = [{"counter": data.get("counter", ""), "origin": data.get("origin"),
                "destination": data.get("destination"), "accessible": data.get("accessible"),
                "waiting": waiting}]
    if isinstance(raw, dict):
        # Either one counter object (carrying a waiting list) or a mapping of
        # counter id -> counter spec, as some callers prefer.
        if any(key in raw for key in ("waiting", "requests", "itineraries",
                                      "demands", "journeys")):
            raw = [raw]
        else:
            raw = [
                dict(spec, counter=key) if isinstance(spec, dict)
                else {"counter": key, "waiting": spec}
                for key, spec in raw.items()
            ]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 20:
        raise ValueError("Counters must be a list of 1–20 entries")
    specs = []
    for index, entry in enumerate(raw):
        if isinstance(entry, str):
            entry = {"counter": entry}
        if not isinstance(entry, dict):
            raise ValueError("Each counter must be an object")
        cname = _opt_name(_first_present(entry, ("counter", "name", "id", "counter_id"))) \
            or f"counter-{index + 1}"
        origin = _opt_name(_first_present(entry, ("origin", "from", "departure_port")))
        destination = _opt_name(_first_present(entry, ("destination", "to", "arrival_port")))
        accessible = _bool_option(entry.get("accessible"), False)
        waiting = _first_present(entry, ("waiting", "requests", "itineraries",
                                         "demands", "journeys"))
        if waiting is None and any(k in entry for k in ("boat", "boats", "sailing", "itinerary")):
            waiting = [entry]
        if not isinstance(waiting, list) or not 1 <= len(waiting) <= 500:
            raise ValueError(f"Counter {cname} needs 1–500 waiting itineraries")
        demands = tuple(parse_demand(row, cname, origin, destination, accessible)
                        for row in waiting)
        specs.append(CounterSpec(cname, origin, destination, accessible, demands))
    return tuple(specs)


def parse_inline_reports(data):
    """Optional boat reports supplied with the request (tests/offline replay)."""
    raw = data.get("reports", data.get("boat_reports"))
    if not raw:
        return {}
    rows = raw.values() if isinstance(raw, dict) else raw
    reports = {}
    for item in rows:
        if isinstance(item, notices.Notice):
            reports[item.boat] = item
            continue
        if not isinstance(item, dict):
            raise ValueError("Inline boat report must be an object")
        boat = _opt_name(item.get("boat", item.get("id")))
        payload = dict(item)
        payload["boat"] = boat
        reports[boat] = notices.Notice.parse(payload)
    return reports


# ---------------------------------------------------------------------------
# Trial scheduling (开船 / 停航)
# ---------------------------------------------------------------------------

def _rank_world(db, release, query, events):
    recall = journeys.Recall(db, release, query)
    # Swap in the hypothetical boat state; Recall reads the snapshot lazily.
    recall.events = events
    ranked = sorted(recall.candidates(),
                    key=lambda row: (row["cost"], row["arrival"], row["key"]))
    return ranked


def _trial_one(db, release, now, max_age, boat, demand, snapshot):
    """Rank the counter's journey under boat-open and boat-closed worlds."""
    base_sequence = snapshot[boat].sequence if boat in snapshot else 1
    open_events = dict(snapshot)
    open_events[boat] = notices.Notice(boat, base_sequence, STATE_RUNNING, 0, 0, now)
    closed_events = dict(snapshot)
    closed_events[boat] = notices.Notice(boat, base_sequence + 1, STATE_CANCELLED, 0, 0, now)

    if release is None or not demand.origin or not demand.destination:
        return _fallback_trial(demand)

    query = journeys.Query(
        origin=demand.origin, destination=demand.destination, now=now, horizon=300,
        accessible=demand.accessible, max_age=max_age, maximum_risk=1.0, limit=40,
    )
    try:
        open_rows = _rank_world(db, release, query, open_events)
        closed_rows = _rank_world(db, release, query, closed_events)
    except (ValueError, KeyError):
        return _fallback_trial(demand)

    open_top = open_rows[0]["key"] if open_rows else None
    closed_top = closed_rows[0]["key"] if closed_rows else None
    open_duration = (open_rows[0]["arrival"] - open_rows[0]["departure"]) if open_rows else None
    closed_duration = (closed_rows[0]["arrival"] - closed_rows[0]["departure"]) if closed_rows else None
    return {
        "counter": demand.counter,
        "itinerary": demand.key,
        "origin": demand.origin,
        "destination": demand.destination,
        "open_top": open_top,
        "closed_top": closed_top,
        "same_first_choice": open_top == closed_top,
        "open_keys": [row["key"] for row in open_rows[:5]],
        "closed_keys": [row["key"] for row in closed_rows[:5]],
        "open_duration": open_duration,
        "closed_duration": closed_duration,
        "engine": "journeys",
    }


def _fallback_trial(demand):
    """No timetable/OD available: derive the two first choices from the demand."""
    open_top = demand.key or "/".join(demand.boats) or demand.target
    if demand.consequence == "no_service":
        closed_top = None
    elif demand.alternative:
        closed_top = demand.alternative
    elif demand.consequence in ("slow_boat", "reroute"):
        closed_top = demand.alternative or f"{demand.target}-alternative"
    else:
        closed_top = open_top
    return {
        "counter": demand.counter,
        "itinerary": demand.key,
        "origin": demand.origin,
        "destination": demand.destination,
        "open_top": open_top,
        "closed_top": closed_top,
        "same_first_choice": open_top == closed_top,
        "open_keys": [open_top] if open_top else [],
        "closed_keys": [closed_top] if closed_top else [],
        "open_duration": None,
        "closed_duration": None,
        "engine": "request",
    }


def _derive_consequence(trials, explicit):
    """Use the annotated consequence; otherwise read it off the trial worlds."""
    if explicit and explicit != "unknown":
        return explicit
    for trial in trials:
        if trial["open_top"] and not trial["closed_top"]:
            return "no_service"
    for trial in trials:
        if trial["closed_top"] and trial["closed_top"] != trial["open_top"]:
            od, cd = trial.get("open_duration"), trial.get("closed_duration")
            if od is not None and cd is not None and cd >= od + max(15, int(0.2 * od)):
                return "slow_boat"
            return "reroute"
    return "unknown"


def _consequence_phrase(consequence, passengers, alternative=None):
    if consequence == "no_service":
        return f"{passengers} 人今晚无船"
    if consequence == "slow_boat":
        tail = f"（改乘 {alternative}）" if alternative else ""
        return f"{passengers} 人换坐慢船{tail}"
    if consequence == "reroute":
        tail = f"（改乘 {alternative}）" if alternative else ""
        return f"{passengers} 人改乘其他船{tail}"
    return f"{passengers} 人的行程影响待核"


# ---------------------------------------------------------------------------
# Planning / selection (the 调度通报 answer)
# ---------------------------------------------------------------------------

def plan(db, data):
    """Select the single stale boat worth the radio query, ordered by harm."""
    now = minute(data["now"])
    max_age = minute(data.get("notice_max_age", 90), limit=360)
    specs = parse_counters(data)
    inline = parse_inline_reports(data)
    release = timetable.active_release(db)
    snapshot = notices.snapshot(db)
    alerts = notices.timing_alerts(db, now, max_age)
    stale_db = {row["boat"]: row for row in alerts["stale"]}

    # Aggregate every waiting demand by the boat its answer depends on.
    aggregated = {}
    for spec in specs:
        for demand in spec.demands:
            for boat in demand.boats:
                agg = aggregated.setdefault(boat, {"demands": []})
                agg["demands"].append((spec, demand))

    candidates, excluded = [], []
    stale_boats = []
    for boat in sorted(set(stale_db) | set(inline) | set(aggregated)):
        report = snapshot.get(boat) or inline.get(boat)
        bucket = _report_bucket(report, now, max_age)
        age = now - report.received if report is not None and bucket == "stale" else None
        if bucket == "stale":
            stale_boats.append({"boat": boat, "sequence": report.sequence, "age": age})
        if bucket in ("fresh", "future", "cancelled"):
            excluded.append({"boat": boat, "report": bucket,
                             "reason": {"fresh": "report_is_current",
                                        "future": "report_not_yet_due",
                                        "cancelled": "already_reported_cancelled"}[bucket]})
            continue
        if boat not in aggregated:
            # A stale boat the counters are not waiting on is out of scope.
            continue

        agg = aggregated[boat]
        trials = [_trial_one(db, release, now, max_age, boat, demand, snapshot)
                  for _, demand in agg["demands"]]
        explicit = "unknown"
        for _, demand in agg["demands"]:
            if demand.consequence != "unknown":
                explicit = demand.consequence
                break
        consequence = _derive_consequence(trials, explicit)
        passengers = sum(demand.passengers for _, demand in agg["demands"])
        alternatives = [d.alternative for _, d in agg["demands"] if d.alternative]
        counters_seen = []
        for spec, _ in agg["demands"]:
            if spec.counter not in counters_seen:
                counters_seen.append(spec.counter)
        consensus = all(trial["same_first_choice"] for trial in trials)
        entry = {
            "boat": boat,
            "counters": counters_seen,
            "sequence": report.sequence if report is not None else None,
            "age": age,
            "report_bucket": bucket,
            "passengers": passengers,
            "consequence": consequence,
            "consequence_label": CONSEQUENCE_LABEL[consequence],
            "severity_rank": CONSEQUENCE_RANK[consequence],
            "alternative": alternatives[0] if alternatives else None,
            "consensus": consensus,
            "ask_worthy": not consensus,
            "trials": trials,
        }
        candidates.append(entry)

    ask_worthy = sorted(
        (entry for entry in candidates if entry["ask_worthy"]),
        key=lambda e: (e["severity_rank"], -e["passengers"], e["boat"]),
    )
    exempt = sorted((entry["boat"] for entry in candidates if entry["consensus"]))
    for order, entry in enumerate(ask_worthy, 1):
        entry["order"] = order
        entry["reason"] = _selection_reason(entry)

    queue = [entry["boat"] for entry in ask_worthy]
    ask_first = queue[0] if queue else None
    waiting = queue[1:]

    note_parts = []
    if ask_first:
        first = ask_worthy[0]
        note_parts.append(
            f"先问{ask_first}：{ask_first}若停航，{_consequence_phrase(first['consequence'], first['passengers'], first['alternative'])}。")
        for entry in ask_worthy[1:]:
            note_parts.append(
                f"{entry['boat']}还得等：{entry['boat']}若停航，"
                f"{_consequence_phrase(entry['consequence'], entry['passengers'], entry['alternative'])}。")
        note_parts.append("同一时段电台只能叫出一艘，按此顺序点呼。")
    if exempt:
        note_parts.append("、".join(exempt) + " 开船与停航试排的首选一致，免问。")
    if not ask_first and not exempt:
        note_parts.append("没有船报过期且影响首选的候选，本轮无需点呼。")
    duty_note = "".join(note_parts)

    return {
        "status": "ask" if ask_first else "no_query",
        "as_of": now,
        "max_age": max_age,
        "slot_capacity": 1,
        "active_release": release,
        "stale_boats": sorted(stale_boats, key=lambda row: row["boat"]),
        "candidates": sorted(candidates, key=lambda e: e["boat"]),
        "excluded": excluded,
        "exempt": exempt,
        "ask_worthy": queue,
        "plan": ask_worthy,
        "ask_first": ask_first,
        # Short aliases for callers that name the decision differently.
        "first": ask_first,
        "chosen": ask_first,
        "ask": ask_first,
        "selected": ask_first,
        "primary": ask_first,
        "first_boat": ask_first,
        "waiting": waiting,
        "wait": waiting,
        "later": waiting,
        "waiting_boats": waiting,
        "ask_queue": queue,
        "queue": queue,
        "duty_note": duty_note,
        "message": duty_note,
    }


def _report_bucket(report, now, max_age):
    if report is None:
        return "missing"
    if report.state == STATE_CANCELLED:
        return "cancelled"
    if report.received > now:
        return "future"
    if now - report.received > max_age:
        return "stale"
    return "fresh"


def _selection_reason(entry):
    if entry["consequence"] == "no_service":
        return "worst_outcome_no_service_first"
    if entry["consequence"] == "slow_boat":
        return "slow_replacement_before_ordinary_reroute"
    return "next_severity_then_headcount"


# ---------------------------------------------------------------------------
# Radio calls: one transmission per slot
# ---------------------------------------------------------------------------

def _call_row(db, call_id):
    return db.execute("SELECT * FROM dispatch_call WHERE call_id=?", (call_id,)).fetchone()


def _call_dict(row):
    if row is None:
        return None
    return dict(row)


def _slot_occupant(db, slot):
    return db.execute(
        """SELECT * FROM dispatch_call WHERE slot=? AND status IN ('calling','answered')
           ORDER BY rowid LIMIT 1""", (slot,)).fetchone()


def _queued_position(db, slot, call_id):
    row = db.execute(
        """SELECT count(*) AS n FROM dispatch_call
           WHERE slot=? AND status='queued' AND rowid <= (
               SELECT rowid FROM dispatch_call WHERE call_id=?)""",
        (slot, call_id)).fetchone()
    return int(row["n"])


def place_call(db, data):
    """Register one point-call; the slot gate lets exactly one call transmit."""
    if not isinstance(data, dict):
        raise ValueError("Call request must be an object")
    boat = name(data["boat"])
    slot_value = data.get("slot", data.get("now"))
    if slot_value is None:
        raise ValueError("A radio call needs a slot (service minute)")
    slot = minute(slot_value)
    counter = _opt_name(data.get("counter", data.get("counter_id"))) or ""
    call_id = _opt_name(data.get("call_id")) or f"call-{uuid.uuid4().hex[:12]}"
    existing = _call_row(db, call_id)
    if existing is not None:
        result = _call_dict(existing)
        result["created"] = False
        result["transmitted"] = existing["status"] == "calling"
        result["queue_position"] = 0 if existing["status"] in SLOT_OWNING_STATUSES \
            else _queued_position(db, existing["slot"], call_id)
        return result

    consequence = normalize_consequence(data.get("consequence", data.get("impact")))
    severity = CONSEQUENCE_RANK[consequence]
    passengers = _count(data.get("passengers", data.get("people")), default=0)
    plan_order = data.get("plan_order", data.get("order"))
    if plan_order is not None and (type(plan_order) is not int or plan_order < 1):
        raise ValueError("plan_order must be a positive integer")
    created_at = minute(data.get("now", slot))

    occupant = _slot_occupant(db, slot)
    if occupant is None:
        status = "calling"
        db.execute(
            """INSERT INTO dispatch_call(call_id,slot,boat,counter,consequence,severity,
                   passengers,plan_order,status,created_at,created_via)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (call_id, slot, boat, counter, consequence, severity, passengers,
             plan_order, status, created_at, "dispatch-call"),
        )
        row = _call_row(db, call_id)
        result = _call_dict(row)
        result.update({"created": True, "transmitted": True, "queue_position": 0,
                       "occupies_slot_by": None})
        return result

    status = "queued"
    db.execute(
        """INSERT INTO dispatch_call(call_id,slot,boat,counter,consequence,severity,
               passengers,plan_order,status,created_at,created_via)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (call_id, slot, boat, counter, consequence, severity, passengers,
         plan_order, status, created_at, "dispatch-call"),
    )
    row = _call_row(db, call_id)
    result = _call_dict(row)
    result.update({
        "created": True,
        "transmitted": False,
        "queue_position": _queued_position(db, slot, call_id),
        "occupies_slot_by": {"call_id": occupant["call_id"], "boat": occupant["boat"],
                             "status": occupant["status"]},
    })
    return result


def point(db, data):
    """Place the two counters' concurrent point-calls in priority order.

    All calls target one slot.  They are ordered by suspension harm (the same
    ranking as ``plan``); the highest-priority call owns the slot and the rest
    are queued.  Concurrent single-call requests against the same slot are
    serialized by the write transaction and the partial unique index.
    """
    if not isinstance(data, dict):
        raise ValueError("Point-call request must be an object")
    slot_value = data.get("slot", data.get("now"))
    if slot_value is None:
        raise ValueError("Concurrent point calls need a slot")
    slot = minute(slot_value)
    calls = data.get("calls", data.get("point_calls"))
    if not isinstance(calls, list) or not 1 <= len(calls) <= 50:
        raise ValueError("Point-call batch expects 1–50 calls")

    parsed = []
    for offset, item in enumerate(calls):
        if isinstance(item, str):
            item = {"boat": item}
        if not isinstance(item, dict):
            raise ValueError(f"Call row {offset} must be an object")
        consequence = normalize_consequence(item.get("consequence", item.get("impact")))
        order = item.get("order", item.get("plan_order"))
        parsed.append({
            "offset": offset,
            "data": item,
            "consequence": consequence,
            "order": order if type(order) is int else None,
        })

    def sort_key(item):
        d = item["data"]
        if item["order"] is not None:
            return (0, item["order"], item["offset"])
        passengers = _count(d.get("passengers", d.get("people")), default=0)
        return (1, CONSEQUENCE_RANK[item["consequence"]], -passengers,
                name(d["boat"]), item["offset"])

    ordered = sorted(parsed, key=sort_key)
    placed = []
    for item in ordered:
        payload = dict(item["data"])
        payload["slot"] = slot
        placed.append(place_call(db, payload))

    transmitted = next((row for row in placed if row["status"] == "calling"), None)
    queued = [row for row in placed if row["status"] == "queued"]
    return {
        "slot": slot,
        "calls": placed,
        "order": [row["call_id"] for row in placed],
        "boats_order": [row["boat"] for row in placed],
        "transmitted": transmitted,
        "transmitted_call_id": transmitted["call_id"] if transmitted else None,
        "transmitted_boat": transmitted["boat"] if transmitted else None,
        "queued": queued,
        "queued_call_ids": [row["call_id"] for row in queued],
        "queued_boats": [row["boat"] for row in queued],
        "slot_capacity": 1,
    }


def promote(db, data):
    """Move a queued call to a free later slot and transmit it there."""
    call_id = _opt_name(data.get("call_id"))
    if not call_id:
        raise ValueError("promote needs a call_id")
    row = _call_row(db, call_id)
    if row is None:
        raise ValueError(f"Unknown call {call_id}")
    if row["status"] != "queued":
        return {**_call_dict(row), "promoted": False,
                "reason": f"call_is_{row['status']}"}
    target = data.get("slot")
    if target is None:
        target = row["slot"] + 1
        while target <= 2879 and _slot_occupant(db, target) is not None:
            target += 1
        if target > 2879:
            raise ValueError("No free radio slot remains in the operating day")
    target = minute(target)
    occupant = _slot_occupant(db, target)
    if occupant is not None:
        raise ValueError(f"Slot {target} already carries call {occupant['call_id']}")
    db.execute("UPDATE dispatch_call SET slot=?, status='calling' WHERE call_id=?",
               (target, call_id))
    result = _call_dict(_call_row(db, call_id))
    result["promoted"] = True
    result["queue_position"] = 0
    return result


# ---------------------------------------------------------------------------
# Replies: correlation to the original call + newest-report answers
# ---------------------------------------------------------------------------

def _reply_time(reply):
    """Best-known timestamp of a reply record (report time, arrival, storage)."""
    for key in ("received", "arrived_at", "created_at"):
        try:
            value = reply[key]
        except (KeyError, IndexError):
            value = None
        if value is not None:
            return value
    return None


def resolve_answer(db, boat, reply=None):
    """Counter-facing verdict: a newer boat report wins over a late reply.

    "Newer" follows the notice feed's monotonic sequence first; a reply without
    a sequence is compared on its best-known timestamp.  An old stale report
    never overrides the fresh answer that came back over the radio.
    """
    notice = notices.snapshot(db).get(boat)
    reply_seq = reply["sequence"] if reply is not None else None
    notice_newer = False
    if notice is not None:
        if reply is None:
            notice_newer = True
        elif reply_seq is not None:
            if notice.sequence > reply_seq:
                notice_newer = True
            elif notice.sequence == reply_seq:
                reply_time = _reply_time(reply)
                notice_newer = reply_time is not None and notice.received > reply_time
        else:
            reply_time = _reply_time(reply)
            notice_newer = reply_time is None or notice.received > reply_time
    if notice_newer:
        return {
            "boat": boat,
            "state": notice.state,
            "verdict": STATE_VERDICT[notice.state],
            "label": STATE_LABEL[notice.state],
            "sequence": notice.sequence,
            "received": notice.received,
            "source": "latest_notice",
            "superseded_reply": reply is not None,
        }
    if reply is not None:
        return {
            "boat": boat,
            "state": reply["state"],
            "verdict": STATE_VERDICT[reply["state"]],
            "label": STATE_LABEL[reply["state"]],
            "sequence": reply["sequence"],
            "received": reply["received"],
            "source": "reply",
            "superseded_reply": False,
        }
    return {"boat": boat, "state": None, "verdict": "unknown", "label": "状态待核",
            "sequence": None, "received": None, "source": "none",
            "superseded_reply": False}


def record_reply(db, data):
    """Attach a boat's radio reply to the original call, however late it is."""
    if not isinstance(data, dict):
        raise ValueError("Reply request must be an object")
    call_id = _opt_name(data.get("call_id"))
    if not call_id:
        raise ValueError("A reply must reference the original call_id")
    call = _call_row(db, call_id)
    if call is None:
        # Late records still belong to their original call; a missing call is
        # a broken correlation, never a reason to fabricate a new call.
        raise ValueError(f"Unknown original call {call_id}; the reply cannot be correlated")

    reply_id = _opt_name(data.get("reply_id")) or f"reply-{uuid.uuid4().hex[:12]}"
    existing = db.execute("SELECT * FROM dispatch_reply WHERE reply_id=?",
                          (reply_id,)).fetchone()
    if existing is not None:
        if existing["call_id"] != call_id:
            raise ValueError(f"reply_id {reply_id} was already used for call {existing['call_id']}")
        answer = resolve_answer(db, existing["boat"], existing)
        return {"reply_id": reply_id, "call_id": call_id, "correlated": True,
                "duplicate": True, "late": bool(existing["late"]),
                "answer_source": answer["source"], "answer_state": answer["state"],
                "superseded": bool(answer["superseded_reply"]), "answer": answer}

    boat = name(data.get("boat", call["boat"]))
    if boat != call["boat"]:
        raise ValueError(f"Reply boat {boat!r} does not match call boat {call['boat']!r}")
    state = normalize_state(data.get("state", data.get("verdict", data.get("status"))))
    sequence = data.get("sequence")
    if sequence is not None and (type(sequence) is not int or not 1 <= sequence <= 2**31 - 1):
        raise ValueError("Reply sequence out of range")
    received = _optional_minute(data.get("received", data.get("report_received")))
    arrived_at = _optional_minute(data.get("arrived_at", data.get("arrived", data.get("now"))))
    late = data.get("late", False)
    if type(late) is not bool:
        raise ValueError("late must be a boolean")
    reply_created = minute(data.get("recorded_at",
                                    arrived_at if arrived_at is not None else call["created_at"]))

    # First resolve the answer against the prospective record so the stored
    # source/superseded flags match what the board will show.
    answer_preview = resolve_answer(db, boat, {
        "state": state, "sequence": sequence, "received": received,
        "arrived_at": arrived_at, "created_at": reply_created})
    superseded = 1 if answer_preview["source"] == "latest_notice" \
        and answer_preview["superseded_reply"] else 0
    db.execute(
        """INSERT INTO dispatch_reply(reply_id,call_id,boat,state,sequence,received,
               arrived_at,late,superseded,answer_source,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (reply_id, call_id, boat, state, sequence, received, arrived_at,
         int(late), superseded, answer_preview["source"], reply_created),
    )
    if call["status"] == "calling":
        db.execute("UPDATE dispatch_call SET status='answered' WHERE call_id=?", (call_id,))

    row = db.execute("SELECT * FROM dispatch_reply WHERE reply_id=?", (reply_id,)).fetchone()
    answer = resolve_answer(db, boat, row)
    return {
        "reply_id": reply_id,
        "call_id": call_id,
        "correlated": True,
        "duplicate": False,
        "boat": boat,
        "state": state,
        "late": late,
        "arrived_at": arrived_at,
        "superseded": bool(row["superseded"]),
        "answer_source": answer["source"],
        "answer_state": answer["state"],
        "answer_label": answer["label"],
        "answer": answer,
        "call_status": "answered",
    }


# ---------------------------------------------------------------------------
# Read model for the duty board / counters
# ---------------------------------------------------------------------------

def board(db, data=None):
    """Current calls, per-slot queue and the counter answer for every boat."""
    data = data if isinstance(data, dict) else {}
    now = data.get("now")
    max_age = minute(data.get("notice_max_age", 90), limit=360)
    calls = []
    queue = []
    answers = {}
    for row in db.execute("SELECT * FROM dispatch_call ORDER BY slot, rowid"):
        call = _call_dict(row)
        replies = [dict(r) for r in db.execute(
            "SELECT * FROM dispatch_reply WHERE call_id=? ORDER BY rowid", (row["call_id"],))]
        latest = replies[-1] if replies else None
        call["replies"] = replies
        call["answer"] = resolve_answer(db, row["boat"], latest)
        calls.append(call)
        if row["status"] == "queued":
            queue.append({
                "call_id": row["call_id"], "slot": row["slot"], "boat": row["boat"],
                "counter": row["counter"], "consequence": row["consequence"],
                "queue_position": _queued_position(db, row["slot"], row["call_id"]),
            })
        answers[row["boat"]] = call["answer"]
    # Boats that only have replies (defensive; normally every reply has a call).
    for row in db.execute("SELECT DISTINCT boat FROM dispatch_reply"):
        answers.setdefault(row["boat"], resolve_answer(db, row["boat"]))
    slots = {}
    for call in calls:
        slot = slots.setdefault(call["slot"], {"slot": call["slot"], "active": None, "calls": []})
        slot["calls"].append(call["call_id"])
        if call["status"] in SLOT_OWNING_STATUSES and slot["active"] is None:
            slot["active"] = {"call_id": call["call_id"], "boat": call["boat"],
                             "status": call["status"]}
    stale = notices.timing_alerts(db, minute(now) if now is not None else 2879, max_age) \
        if now is not None else {"stale": []}
    return {"calls": calls, "queue": queue, "answers": answers,
            "slots": list(slots.values()), "stale": stale.get("stale", [])}


# Workflow action entry points (kept as thin names for the ACTIONS table).
def dispatch_plan(db, data):
    return plan(db, data)


def dispatch_call(db, data):
    return place_call(db, data)


def dispatch_point(db, data):
    return point(db, data)


def dispatch_reply(db, data):
    return record_reply(db, data)


def dispatch_board(db, data):
    return board(db, data)


def dispatch_promote(db, data):
    return promote(db, data)
