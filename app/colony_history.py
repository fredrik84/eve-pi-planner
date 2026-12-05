"""Retain the inputs for colony history and derive output when a user opens it."""
import json
import time
from collections import Counter, defaultdict
from contextlib import closing
from heapq import heappop, heappush

from app.db import get_connection
from app.pi_sim import _epoch, extractor_cycle_yields

DAY = 86400
RETENTION_DAYS = 365
BUCKET_SECONDS = {1: 1800, 7: 6 * 3600, 30: DAY, RETENTION_DAYS: DAY}
EMPTY = "{}"


def create_history_table(con):
    con.execute("""
        CREATE TABLE IF NOT EXISTS pp_colony_history (
            character_id BIGINT NOT NULL REFERENCES pp_characters(character_id) ON DELETE CASCADE,
            planet_id BIGINT NOT NULL,
            observed_at DOUBLE PRECISION NOT NULL,
            state TEXT NOT NULL,
            PRIMARY KEY (character_id, planet_id, observed_at)
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_pp_colony_history_observed ON pp_colony_history(observed_at)")


def prune_colony_history():
    cutoff = int(time.time()) - RETENTION_DAYS * DAY
    with closing(get_connection()) as con, con:
        removed = con.execute("DELETE FROM pp_colony_history WHERE observed_at < ?", (cutoff,)).rowcount
    return f"{removed} observations expired"


def observation_state(detail, schematics):
    """Keep recipe groups and routed stock, without the layout, coordinates, or raw ESI payload."""
    pins = detail.get("pins") or []
    recipes = {s["schematic_id"]: (tid, s.get("inputs", [])) for tid, s in schematics.items()}
    factory_ids = {}
    for pin in pins:
        sid = pin.get("schematic_id") or (pin.get("factory_details") or {}).get("schematic_id")
        if sid in recipes:
            factory_ids[pin["pin_id"]] = sid

    routes = {(r["source_pin_id"], r["destination_pin_id"], r["content_type_id"])
              for r in detail.get("routes", []) if r.get("quantity", 0) > 0}
    inbound = {(dest, tid) for _, dest, tid in routes}
    # Each group estimates output from a shared pool of inputs that are routed to its factories.
    # An extractor/factory can supply that pool directly, or through a storage pin.
    factory_inputs = {(pid, inp["type_id"]) for pid, sid in factory_ids.items() for inp in recipes[sid][1]}
    stock_sources = {(source, tid) for source, dest, tid in routes if (dest, tid) in factory_inputs}
    feeds_pool = stock_sources | {
        (source, tid) for source, dest, tid in routes if (dest, tid) in stock_sources
    }
    installed, supplied, recycled = Counter(), Counter(), Counter()
    for pid, sid in factory_ids.items():
        installed[sid] += 1
        output, ingredients = recipes[sid]
        if all((pid, inp["type_id"]) in inbound for inp in ingredients):
            supplied[sid] += 1
            if (pid, output) in feeds_pool:
                recycled[sid] += 1

    stock = Counter()
    programs = []
    for pin in pins:
        pid = pin["pin_id"]
        for item in pin.get("contents") or []:
            tid = item["type_id"]
            if item["amount"] > 0 and ((pid, tid) in stock_sources or (pid, tid) in factory_inputs):
                stock[tid] += item["amount"]
        details = pin.get("extractor_details") or {}
        installed_at, expires = _epoch(pin.get("install_time")), _epoch(pin.get("expiry_time"))
        tid, cycle, qty = (details.get(key) for key in ("product_type_id", "cycle_time", "qty_per_cycle"))
        if installed_at and expires and expires > installed_at and tid and cycle and cycle > 0 and qty is not None:
            programs.append((pid, tid, int(installed_at), int(expires), cycle, qty, (pid, tid) in feeds_pool))

    if not programs and not installed:
        return EMPTY
    return json.dumps({
        "programs": sorted(programs),
        "factories": [(sid, count, supplied[sid], recycled[sid]) for sid, count in sorted(installed.items())],
        "stock": sorted(stock.items()),
    }, separators=(",", ":"))


def record_observation(con, character_id, planet_id, observed_at, state):
    """The live colony UPSERT serializes observations of the same (character, planet)."""
    latest = con.execute("""
        SELECT observed_at, state FROM pp_colony_history
        WHERE character_id=? AND planet_id=? ORDER BY observed_at DESC LIMIT 1
    """, (character_id, planet_id)).fetchone()
    if latest and (latest["observed_at"] >= observed_at or latest["state"] == state):
        return
    if not latest and state == EMPTY:
        return
    con.execute("""
        INSERT INTO pp_colony_history (character_id, planet_id, observed_at, state) VALUES (?,?,?,?)
        ON CONFLICT (character_id, planet_id, observed_at) DO NOTHING
    """, (character_id, planet_id, observed_at, state))


def _cycles(program, start, end):
    _, tid, installed_at, expires, cycle, qty, _ = program
    first = max(0, (start - installed_at) // cycle)
    count = (min(end, expires) - installed_at) // cycle
    for index, units in enumerate(extractor_cycle_yields(qty, cycle, count, first), start=first + 1):
        yield installed_at + index * cycle, tid, units


def _factory_totals(state, recipes, types, start, end, add, span):
    """Estimate whole batches from the last observed routed inventory and extractor programs."""
    stock = Counter(dict(state["stock"]))
    events = []
    lines = []
    local_until = {}
    for program in state["programs"]:
        if program[-1]:
            tid, expires = program[1], program[3]
            local_until[tid] = max(local_until.get(tid, 0), expires)
            for at, tid, units in _cycles(program, start, end):
                heappush(events, (at, 0, tid, units))
    available = [(recipes[sid], installed, supplied, recycled)
                 for sid, installed, supplied, recycled in state["factories"] if sid in recipes]
    for (tid, recipe), installed, supplied, recycled in sorted(
        available, key=lambda group: types.get(group[0][0], {}).get("pi_tier") or 0
    ):
        if recipe["cycle_time"] <= 0:
            continue
        span("capacity", tid, start, end, installed * recipe["output_qty"] / recipe["cycle_time"])
        span("installed_seconds", tid, start, end, 1)
        if not supplied:
            continue
        # The model treats output routed downstream as available at its cycle completion.
        lines.append((tid, recipe, supplied, recycled))
        heappush(events, (start, 2, len(lines) - 1, 0))

    # Do upstream lines first at a common start time (SDE tiers increase with every recipe step).
    blocked = set()
    while events:
        at, event, key, units = heappop(events)
        if event != 2:
            stock[key] += units
            continue

        tid, recipe, supplied, recycled = lines[key]
        finish = at + recipe["cycle_time"]
        if finish > end:
            continue
        output = recipe["output_qty"]
        ingredients = recipe.get("inputs", [])
        batches = min([supplied, *(stock[i["type_id"]] // i["quantity"] for i in ingredients)])
        missing = [i["type_id"] for i in ingredients if stock[i["type_id"]] < supplied * i["quantity"]]
        unknown = any(local_until.get(item, 0) < at for item in missing)
        if unknown:
            # Imports/refills between snapshots are unknown. Credit modeled batches fed
            # from the checkpoint and leave gaps once the stored input is insufficient.
            blocked.add(key)
        if batches or key not in blocked:
            add("production", tid, finish, batches * output)
        if key not in blocked:
            span("estimated_seconds", tid, at, finish, 1)
        for ingredient in ingredients:
            stock[ingredient["type_id"]] -= batches * ingredient["quantity"]
        if recycled:
            if key not in blocked:
                local_until[tid] = max(local_until.get(tid, 0), finish)
            if batches:
                heappush(events, (finish, 1, tid, min(batches, recycled) * output))
        heappush(events, (finish, 2, key, 0))


def history_series(observations, legacy, pi_data, start, end, step):
    points = defaultdict(Counter)

    def add(kind, tid, at, units):
        # A batch completing exactly at midnight belongs to the day of its cycle.
        if start < at <= end:
            bucket = ((at - 1) // step) * step
            points[kind, tid][bucket] += units

    def span(kind, tid, begin, finish, rate):
        begin, finish = max(begin, start), min(finish, end)
        while begin < finish:
            boundary = min(finish, (begin // step + 1) * step)
            add(kind, tid, boundary, rate * (boundary - begin))
            begin = boundary

    programs = {}
    active = {}
    recipes = {s["schematic_id"]: (tid, s) for tid, s in pi_data["schematics"].items()}
    for index, observation in enumerate(observations):
        at, state = observation
        following = {p[0]: p for p in state.get("programs", [])}
        for pin, program in active.items():
            replacement = following.get(pin)
            if replacement is None or replacement[2] != program[2]:
                stopped = replacement[2] if replacement else at
                programs[pin, program[2]] = (program, min(stopped, at))
        for pin, program in following.items():
            programs[pin, program[2]] = (program, end)
        active = following

        until = observations[index + 1][0] if index + 1 < len(observations) else end
        if until > start and state.get("factories"):
            # Replay from the checkpoint, including cycles outside the displayed window that
            # consumed the starting buffer. Only add() emits plotted points.
            _factory_totals(state, recipes, pi_data["types"], at, min(until, end), add, span)

    first_detail = min((p[2] for p, _ in programs.values()), default=end)
    for program, stopped in programs.values():
        for at, tid, units in _cycles(program, start, min(stopped, end)):
            add("extraction", tid, at, units)

    for row in legacy:
        begin = max(start, int(row["install_ts"]))
        finish = min(end, first_detail, int(row["install_ts"] + (row["prog_days"] or 0) * DAY))
        span("program_average", row["p0_type_id"], begin, finish, (row["peak_day"] or 0) / DAY)

    series = []
    for (kind, tid), buckets in list(points.items()):
        if kind in {"estimated_seconds", "installed_seconds"}:
            continue
        entry = {
            "kind": kind, "type_id": tid,
            "name": pi_data["types"].get(tid, {}).get("name", f"Type {tid}" if tid else "Mixed materials"),
            "points": [[at, round(amount)] for at, amount in sorted(buckets.items())],
        }
        if kind == "production":
            estimated = points["estimated_seconds", tid]
            installed = points["installed_seconds", tid]
            entry["partial"] = [at for at in sorted(buckets) if estimated[at] < installed[at]]
        series.append(entry)
    return series
