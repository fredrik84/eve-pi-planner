"""
Planetary Planning — planet database and allocation.
"""

import logging
from typing import Optional

from fastapi import APIRouter, Cookie, Depends, HTTPException
from pydantic import BaseModel

from app.sde import get_connection, load_pi_data, ensure_once, add_columns
from app.cache import cache_get_json, cache_set_json, cache_invalidate
from app.esi import require_context, is_admin, require_admin
from app.notifiers import notify_admin_discord
from app.geography import looks_like_jspace_system_name
from app.features import feature_enabled_for

log = logging.getLogger(__name__)
router = APIRouter()

# P0 resources per planet type, sorted alphabetically.
# Each planet type yields exactly FIVE P0 resources (verified vs EVE University's
# Planetary Commodities table). Each type's 5-set is unique, so a planet's resources
# identify its type unambiguously. Names sorted alphabetically (used for positional import).
PLANET_P0_MAP: dict[str, list[str]] = {
    "Barren":    ["Aqueous Liquids", "Base Metals",    "Carbon Compounds",   "Microorganisms",   "Noble Metals"],
    "Gas":       ["Aqueous Liquids", "Base Metals",    "Ionic Solutions",    "Noble Gas",        "Reactive Gas"],
    "Ice":       ["Aqueous Liquids", "Heavy Metals",   "Microorganisms",     "Noble Gas",        "Planktic Colonies"],
    "Lava":      ["Base Metals",     "Felsic Magma",   "Heavy Metals",       "Non-CS Crystals",  "Suspended Plasma"],
    "Oceanic":   ["Aqueous Liquids", "Carbon Compounds","Complex Organisms", "Microorganisms",   "Planktic Colonies"],
    "Plasma":    ["Base Metals",     "Heavy Metals",   "Noble Metals",       "Non-CS Crystals",  "Suspended Plasma"],
    "Storm":     ["Aqueous Liquids", "Base Metals",    "Ionic Solutions",    "Noble Gas",        "Suspended Plasma"],
    "Temperate": ["Aqueous Liquids", "Autotrophs",     "Carbon Compounds",   "Complex Organisms","Microorganisms"],
}

P0_COLUMNS = [
    "aqueous_liquids", "autotrophs", "base_metals", "carbon_compounds",
    "complex_organisms", "felsic_magma", "heavy_metals", "ionic_solutions",
    "micro_organisms", "noble_gas", "noble_metals", "non_cs_crystals",
    "planktic_colonies", "reactive_gas", "suspended_plasma",
]

# Display name → DB column (handles capitalisation & spacing variants)
_NAME_TO_COL: dict[str, str] = {
    "aqueous liquids":   "aqueous_liquids",
    "aqueous liquid":    "aqueous_liquids",   # singular variant (some exports)
    "autotrophs":        "autotrophs",
    "autotroph":         "autotrophs",
    "base metals":       "base_metals",
    "carbon compounds":  "carbon_compounds",
    "complex organisms": "complex_organisms",
    "felsic magma":      "felsic_magma",
    "heavy metals":      "heavy_metals",
    "ionic solutions":   "ionic_solutions",
    "microorganisms":    "micro_organisms",
    "micro organisms":   "micro_organisms",
    "noble gas":         "noble_gas",
    "noble metals":      "noble_metals",
    "non-cs crystals":   "non_cs_crystals",
    "non cs crystals":   "non_cs_crystals",
    "planktic colonies": "planktic_colonies",
    "reactive gas":      "reactive_gas",
    "suspended plasma":  "suspended_plasma",
}

# Reverse: db col → display name
_COL_TO_NAME: dict[str, str] = {v: k.title() for k, v in _NAME_TO_COL.items()}


def _p0_col(header: str) -> Optional[str]:
    return _NAME_TO_COL.get(header.strip().lower())


@ensure_once
def ensure_tables():
    p0_ddl = "\n".join(f"    {col} INTEGER NOT NULL DEFAULT 0," for col in P0_COLUMNS)
    con = get_connection()
    con.execute(f"""
        CREATE TABLE IF NOT EXISTS pp_planets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            system TEXT NOT NULL,
            planet_num INTEGER NOT NULL,
            planet_type TEXT NOT NULL,
            constellation TEXT NOT NULL,
            solar_system_id INTEGER,
            {p0_ddl}
            UNIQUE(system, planet_num)
        )
    """)
    # Only contributions that change an existing planet need admin review.
    con.execute("""
        CREATE TABLE IF NOT EXISTS pp_planet_submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            context_id INTEGER NOT NULL,
            submitter_name TEXT NOT NULL DEFAULT '',
            raw_text TEXT NOT NULL,
            planet_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            reviewed_at TEXT
        )
    """)
    con.commit()
    add_columns(con, "pp_planet_submissions", "review_seen_at TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_pp_planet_submission_reviews "
                "ON pp_planet_submissions (context_id, review_seen_at)")
    con.commit()
    # Add solar_system_id if upgrading from older schema
    add_columns(con, "pp_planets", "solar_system_id INTEGER")
    # Populate from solar_systems table (created by SDE build)
    try:
        con.execute("""
            UPDATE pp_planets SET solar_system_id = (
                SELECT system_id FROM solar_systems
                WHERE name = pp_planets.system COLLATE NOCASE
                LIMIT 1
            )
            WHERE solar_system_id IS NULL
        """)
    except Exception:
        pass
    con.commit()
    con.close()


# Planet DB is a single global, shared table (no context_id). Logged-in contributors
# can insert new planets; updating existing planets and clearing still require an admin.
# A single global cache entry serves every visitor,
# invalidated on those writes rather than a bare TTL. No-ops (falls through to the DB) wherever
# REDIS_URL isn't set, same as the /api/characters cache.
_PLANETS_CACHE_KEY = "planetdb:planets"
_CONSTELLATIONS_CACHE_KEY = "planetdb:constellations"


def _invalidate_planetdb_cache():
    cache_invalidate(_PLANETS_CACHE_KEY)
    cache_invalidate(_CONSTELLATIONS_CACHE_KEY)
    # Local import: planner_recommendations imports FROM this module (PLANET_P0_MAP/_NAME_TO_COL),
    # so a top-level import here would be circular. Bumps the sysrec cache version instead of
    # scanning/deleting sysrec:* keys (Redis has no wildcard delete via cache_invalidate).
    from app.planner_recommendations import bump_sysrec_cache_version
    bump_sysrec_cache_version()


@router.get("/api/planets")
def list_planets():
    cached = cache_get_json(_PLANETS_CACHE_KEY)
    if cached is not None:
        return cached
    ensure_tables()
    con = get_connection()
    cur = con.cursor()
    cols = ", ".join(["system", "planet_num", "planet_type", "constellation"] + P0_COLUMNS)
    cur.execute(f"SELECT {cols} FROM pp_planets ORDER BY system, planet_num")
    rows = [dict(r) for r in cur.fetchall()]

    # Pooled real-world measured yield (see app/yield_stats.py) — supplementary, sparse, never
    # overwrites the static columns above. Attached only where it exists (system, planet_num, p0).
    from app.yield_stats import ensure_yield_avg_table
    ensure_yield_avg_table()
    measured: dict[tuple[str, int], dict[str, dict]] = {}
    for r in con.execute(
        "SELECT system, planet_num, p0_name, measured_pct, sample_count FROM pp_planet_yield_avg"
    ):
        measured.setdefault((r["system"], r["planet_num"]), {})[r["p0_name"]] = {
            "pct": round(r["measured_pct"]), "n": r["sample_count"],
        }
    con.close()
    for row in rows:
        m = measured.get((row["system"], row["planet_num"]))
        if m:
            row["measured"] = m

    result = {"planets": rows, "p0_columns": P0_COLUMNS, "planet_p0_map": PLANET_P0_MAP}
    cache_set_json(_PLANETS_CACHE_KEY, result, ttl=3600)
    return result


@router.get("/api/pi-products")
def list_pi_products(include_prices: bool = False):
    pi_data = load_pi_data()
    products = [
        {"type_id": tid, "name": t["name"], "tier": t["pi_tier"]}
        for tid, t in pi_data["types"].items()
        if t["pi_tier"] in (1, 2, 3, 4)
    ]
    products.sort(key=lambda p: (p["tier"], p["name"]))
    if include_prices:
        from app.market import fetch_prices
        prices = fetch_prices([p["type_id"] for p in products])
        for p in products:
            p["sell_price"] = prices.get(p["type_id"])
    return {"products": products}


class LayoutRequest(BaseModel):
    type_id: int
    planet_type: str = "Barren"
    launchpads: Optional[int] = None   # None → per-tier default (3 factory / 1 extractor)
    count: Optional[int] = None         # production units on the planet; None → max that fits
    cc_level: Optional[int] = None      # command-centre level 1–5; None → CMD_CTR_LEVEL (5)
    no_storage: bool = False            # extractor: buffer in launchpad, no storage hub (frees PG)
    diameter: Optional[float] = None    # REAL planet diameter (km); None → planet-type default. On an
    # extractor, a smaller planet fits more basics (link PG ∝ radius), so pass the actual size.


@router.post("/api/layout")
def factory_layout(req: LayoutRequest):
    from app.layout import generate_layout
    try:
        return generate_layout(req.type_id, req.planet_type, req.launchpads, req.count,
                               cc_level=req.cc_level, no_storage=req.no_storage,
                               diam_override=req.diameter)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _safe_filename(name: str) -> str:
    name = name.replace("→", "to")
    return "".join(c if (c.isalnum() or c in " -_") else "_" for c in name).strip().replace(" ", "_")


@router.get("/api/layout/download")
def download_layout(type_id: int, planet_type: str = "Barren", launchpads: Optional[int] = None,
                    count: int = 1, cc_level: Optional[int] = None, no_storage: int = 0,
                    diameter: Optional[float] = None):
    """Return a single planet template as a downloadable .json attachment."""
    import json
    from fastapi import Response
    from app.layout import generate_layout
    try:
        result = generate_layout(type_id, planet_type, launchpads, count, cc_level=cc_level,
                                 no_storage=bool(no_storage), diam_override=diameter)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    tmpl = result["planets"][0]["template"]
    fname = _safe_filename(result["planets"][0]["name"]) + ".json"
    return Response(content=json.dumps(tmpl), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@router.get("/api/layout/bundle")
def download_bundle(type_ids: str = "", expand: int = 0, splits: str = "", no_storage: int = 0):
    """
    Return a ZIP of templates for one or more products (comma-separated `type_ids`).
    Each token is `id[:launchpads[:count[:cc[:planet_type]]]]` — the optional `cc`
    (command-centre level 1–5) and `planet_type` scale the factory template to where it
    actually lands (a lower CC fits fewer facilities; a larger planet → longer links →
    more grid). With expand=1, each product also includes the P0→P1 extractor templates
    for its whole chain. Launchpads default per tier (3 factory / 1 extractor).

    `splits` is a comma-list of two-ECU extractor tokens `p1a:p1b:headsA:headsB[:cc[:ptype]]`
    (from a split-extraction plan) — each becomes one importable split planet template.
    """
    import io, json, zipfile
    from fastapi import Response
    from app.layout import generate_layout, bundle_templates, generate_split_extractor_layout
    tokens = []
    for tok in type_ids.split(","):
        tok = tok.strip()
        if not tok:
            continue
        parts = tok.split(":")
        tid = int(parts[0])
        lp = int(parts[1]) if len(parts) > 1 and parts[1] else None
        # Blank count → None so generate_layout packs the MAX facilities that fit (a full
        # factory). Defaulting to 1 here produced single-facility "corrupted" templates.
        cnt = int(parts[2]) if len(parts) > 2 and parts[2] else None
        cc = int(parts[3]) if len(parts) > 3 and parts[3] else None
        ptype = parts[4] if len(parts) > 4 and parts[4] else "Barren"
        # Optional 6th field: the REAL per-planet diameter (km, from pp_planets.diameter). Extractor
        # templates fit fewer basics on a bigger planet (link PG ∝ radius), so using the actual
        # planet size instead of the planet-type default sizes each colony's basic count correctly.
        diam = float(parts[5]) if len(parts) > 5 and parts[5] else None
        tokens.append((tid, lp, cnt, cc, ptype, diam))
    split_tokens = []
    for tok in splits.split(","):
        tok = tok.strip()
        if not tok:
            continue
        p = tok.split(":")
        if len(p) < 4:
            continue
        split_tokens.append((
            int(p[0]), int(p[1]), int(p[2]), int(p[3]),
            int(p[4]) if len(p) > 4 and p[4] else None,
            p[5] if len(p) > 5 and p[5] else "Barren",
            float(p[6]) if len(p) > 6 and p[6] else None,   # optional 7th field: real planet diameter (km)
        ))
    if not tokens and not split_tokens:
        raise HTTPException(status_code=400, detail="no type_ids or splits given")
    items: list[tuple] = []
    seen: set[str] = set()
    try:
        for tid, lp, cnt, cc, ptype, diam in tokens:
            if expand:
                # Scale the whole chain to the host CC: the factory takes the chosen planet
                # type, each P0→P1 extractor keeps the planet type its P0 grows on.
                pairs = bundle_templates(tid, cc_level=cc, planet_type=ptype, no_storage=bool(no_storage))
            else:
                r = generate_layout(tid, planet_type=ptype, launchpads=lp, count=cnt, cc_level=cc,
                                    no_storage=bool(no_storage), diam_override=diam)
                pairs = [(r["planets"][0]["name"], r["planets"][0]["template"])]
            for name, tmpl in pairs:
                # Disambiguate per (planet type, CC, real diameter) variants so they don't collide in
                # the zip. Key on the template's planet-type id (Pln), not the name — factory names no
                # longer carry the type — plus the rounded Diam so two same-type planets of different
                # size (→ different basic count) each get their own template.
                key = f"{name}|{tmpl.get('Pln')}|CC{tmpl.get('CmdCtrLv', 5)}|D{round(tmpl.get('Diam', 0))}"
                if key not in seen:
                    seen.add(key)
                    items.append((name, tmpl))
        for p1a, p1b, ha, hb, cc, ptype, diam in split_tokens:
            r = generate_split_extractor_layout(p1a, p1b, heads_a=ha, heads_b=hb,
                                                planet_type=ptype, cc_level=cc, diam=diam)
            name, tmpl = r["planets"][0]["name"], r["planets"][0]["template"]
            key = f"{name}|{tmpl.get('Pln')}|CC{tmpl.get('CmdCtrLv', 5)}|D{round(tmpl.get('Diam', 0))}"
            if key not in seen:
                seen.add(key)
                items.append((name, tmpl))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        used: set[str] = set()
        for name, tmpl in items:
            fname = f"{_safe_filename(name)}_CC{tmpl.get('CmdCtrLv', 5)}"
            # Guard against any residual filename collision.
            base, n = fname, 2
            while fname in used:
                fname = f"{base}_{n}"; n += 1
            used.add(fname)
            z.writestr(fname + ".json", json.dumps(tmpl))
    buf.seek(0)
    return Response(content=buf.read(), media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="pi_templates.zip"'})


class ImportRequest(BaseModel):
    text: str


def _parse_planet_rows(text: str, con) -> tuple[list[dict], int, list[str]]:
    """Parse pasted spreadsheet text into planet rows WITHOUT writing anything.
    Returns (rows, skipped, errors); each row is a dict ready for _write_planet_rows.
    `con` is read-only here (only for the optional system_geo constellation map)."""
    rows: list[dict] = []
    lines = [l for l in text.strip().splitlines() if l.strip()]
    if not lines:
        return rows, 0, []

    # ── Detect format ────────────────────────────────────────────────────────
    # Named P0 headers map directly. Numbered density headers and legacy positional
    # rows map the five readings according to the planet type.
    sep = "\t" if "\t" in lines[0] else ","
    headers = [p.strip().lower() for p in lines[0].split(sep)]

    p0_header_map: dict[str, int] = {}   # db_col → column_index  (column-map mode)
    structural_map: dict[str, int] = {}  # "system"/"planet_num"/etc → column_index

    STRUCT_KEYS = {
        "system": "system", "planet": "planet_num", "planet_num": "planet_num",
        "type": "planet_type", "planet_type": "planet_type", "constellation": "constellation",
    }

    for i, h in enumerate(headers):
        if h in STRUCT_KEYS:
            structural_map[STRUCT_KEYS[h]] = i
        p0c = _p0_col(h)
        if p0c:
            p0_header_map[p0c] = i

    use_column_map = bool(p0_header_map)  # True if header row had P0 column names
    density_indexes = []
    if not use_column_map:
        density_headers = [f"density {i}" for i in range(1, 6)]
        numbered_headers = [h for h in headers if h in density_headers]
        if numbered_headers:
            if (sorted(numbered_headers) != density_headers
                    or not {"system", "planet_num", "planet_type"} <= structural_map.keys()):
                return rows, len(lines) - 1, [
                    "Use System, Planet, Type, and one column each for Density 1 through Density 5."]
            density_indexes = [headers.index(h) for h in density_headers]
    data_start = 1 if (use_column_map or "system" in structural_map) else 0

    skipped = 0
    errors: list[str] = []

    # casefolded system → canonical SDE identity (also auto-fills constellation).
    # Canonicalising matters especially for pasted J-space names: ``j123456`` must not
    # create a second, topology-less spelling beside the SDE's ``J123456`` row.
    sysgeo: dict[str, tuple[str, str]] = {}
    try:
        for r in con.execute("SELECT system, constellation FROM system_geo"):
            sysgeo[r["system"].casefold()] = (r["system"], r["constellation"])
    except Exception:
        # system_geo is populated by scripts/populate_geo.py — legitimately absent in a fresh
        # dev checkout that hasn't run it yet, but in production the Dockerfile's boot chain
        # guarantees this table exists before traffic is served, so a failure here is a real
        # regression, not a routine routing quirk. Log it instead of swallowing silently.
        log.exception("system_geo lookup failed (constellation auto-fill degraded to none)")
    # Planet type ↔ its P0 column set (infer type from positive resource readings).
    type_p0_sets = {t: frozenset(c for c in (_p0_col(n) for n in names) if c)
                    for t, names in PLANET_P0_MAP.items()}
    p0set_to_type = {s: t for t, s in type_p0_sets.items()}

    for line in lines[data_start:]:
        parts = [p.strip() for p in line.split(sep)]

        def _col(key: str, default: str = "") -> str:
            if key in structural_map:
                idx = structural_map[key]
            elif not (use_column_map or density_indexes):  # legacy positional layout
                idx = {"system": 0, "planet_num": 1, "planet_type": 2, "constellation": 3}.get(key, -1)
            else:
                return default              # missing header → blank (derive it)
            return parts[idx].strip() if 0 <= idx < len(parts) else default

        system    = _col("system")
        praw      = _col("planet_num")
        ptype_raw = _col("planet_type")

        if not system:
            skipped += 1
            continue
        geo = sysgeo.get(system.casefold())
        if geo:
            system = geo[0]
        elif looks_like_jspace_system_name(system):
            # A typo in J-space cannot be rescued by static adjacency later.  Reject it as
            # one bad row, with a useful import error, instead of poisoning the shared DB or
            # raising out of the whole paste.
            errors.append(f"Unknown J-space system {system!r} — check the six-digit J-name")
            skipped += 1
            continue
        # Explicit constellation wins; otherwise derive it from the canonical SDE system.
        constel = _col("constellation") or (geo[1] if geo else "")
        try:
            planet_num = int(praw)
        except ValueError:
            skipped += 1
            continue

        # Parse header-mapped readings once, before rounding for storage: zero-filled
        # cells mean no resource, while even a small positive reading identifies one.
        p0_readings: dict[str, float] = {}
        if use_column_map:
            for db_col, col_idx in p0_header_map.items():
                if col_idx < len(parts) and parts[col_idx]:
                    try:
                        p0_readings[db_col] = float(parts[col_idx])
                    except ValueError:
                        pass

        # Planet type: explicit ("Scorched Barren" → "Barren"), else inferred from
        # positive P0 readings (each planet type has a unique five-resource set).
        ptype_key = None
        if ptype_raw:
            ptype_key = next((k for k in PLANET_P0_MAP if ptype_raw.lower().endswith(k.lower())), None)
        elif use_column_map:
            present = frozenset(db_col for db_col, value in p0_readings.items() if value > 0)
            ptype_key = p0set_to_type.get(present)   # exact five-resource match → unique
            if ptype_key is None and present:
                cands = sorted(t for t, s in type_p0_sets.items() if present <= s)
                if len(cands) == 1:
                    ptype_key = cands[0]
                elif len(cands) >= 2:
                    # Ambiguous: this planet reports only four of its five P0s and those four are
                    # shared by two types (e.g. Lava/Plasma, Gas/Storm). Best-guess the
                    # first and warn — the missing P0 is blank (unusable) either way, so
                    # extraction planning is unaffected; only the type label is a guess.
                    ptype_key = cands[0]
                    errors.append(f"{system} P{praw}: ambiguous type ({'/'.join(cands)}) "
                                  f"— assumed {ptype_key}; add a Type column to disambiguate")
        if ptype_key is None:
            errors.append(f"Could not determine planet type at {system} P{praw or '?'}"
                          f"{' — ' + repr(ptype_raw) if ptype_raw else ''}")
            skipped += 1
            continue

        p0_vals: dict[str, int] = {col: 0 for col in P0_COLUMNS}

        if use_column_map:
            p0_vals.update((col, round(value)) for col, value in p0_readings.items())
        else:
            # Compact readings follow the planet type's alphabetical P0 order.
            for p0_name, col_idx in zip(PLANET_P0_MAP[ptype_key], density_indexes or range(4, 9)):
                db_col = _p0_col(p0_name)
                if db_col and col_idx < len(parts) and parts[col_idx]:
                    try:
                        p0_vals[db_col] = round(float(parts[col_idx]))
                    except ValueError:
                        pass

        # Drop any P0 value that doesn't grow on this planet type (e.g. a Noble Gas reading on a Plasma
        # planet — usually a "Noble Gas"/"Noble Metals" column mix-up). Keeps contradictory data out of
        # the DB; the planner's per-P0 planet-type filter is the backstop if any still slips through.
        valid_cols = {_p0_col(n) for n in PLANET_P0_MAP.get(ptype_key, [])}
        stray = [c for c in list(p0_vals) if c not in valid_cols and p0_vals.get(c)]
        for c in stray:
            p0_vals.pop(c, None)
        if stray:
            errors.append(f"{system} P{praw}: dropped {', '.join(_COL_TO_NAME.get(c, c) for c in stray)}"
                          f" — doesn't occur on {ptype_key} planets")

        row = {"system": system, "planet_num": planet_num,
               "planet_type": ptype_key, "constellation": constel}
        row.update(p0_vals)
        rows.append(row)

    return rows, skipped, errors


def _write_planet_rows(con, rows: list[dict]) -> tuple[int, int]:
    """Upsert parsed planet rows into pp_planets, **merging** rather than overwriting: a new
    planet is inserted, an existing one is updated only where the incoming value is non-blank.
    A 0/blank P0 cell keeps the current value (so a sparse paste can't wipe good data); a blank
    constellation keeps the current one. Caller is responsible for authorisation.
    Returns (imported, skipped) — imported counts rows inserted *or* updated."""
    cur = con.cursor()
    all_cols = ["system", "planet_num", "planet_type", "constellation"] + P0_COLUMNS
    placeholders = ", ".join("?" * len(all_cols))
    set_parts = [
        "planet_type = excluded.planet_type",
        "constellation = CASE WHEN excluded.constellation != '' "
        "THEN excluded.constellation ELSE pp_planets.constellation END",
    ] + [
        f"{c} = CASE WHEN excluded.{c} != 0 THEN excluded.{c} ELSE pp_planets.{c} END"
        for c in P0_COLUMNS
    ]
    sql = (f"INSERT INTO pp_planets ({', '.join(all_cols)}) VALUES ({placeholders}) "
           f"ON CONFLICT(system, planet_num) DO UPDATE SET {', '.join(set_parts)}")
    imported = skipped = 0
    for row in rows:
        values = [row["system"], row["planet_num"], row["planet_type"], row["constellation"]] \
                 + [row.get(c, 0) for c in P0_COLUMNS]
        try:
            cur.execute(sql, values)
            imported += 1
        except Exception:
            skipped += 1
    return imported, skipped


def _submitter_name(con, context_id: int) -> str:
    r = con.execute(
        "SELECT character_name FROM pp_characters WHERE context_id=? LIMIT 1", (context_id,)
    ).fetchone()
    return (r["character_name"] if r else "") or ""


def _planet_changes(stored, incoming: dict) -> list[dict]:
    """Describe precisely the changes the merge writer would apply."""
    changes = []
    for col in ["planet_type", "constellation", *P0_COLUMNS]:
        value = incoming.get(col)
        if col == "constellation" and not value:
            continue
        if col in P0_COLUMNS and not value:
            continue
        if value != stored[col]:
            changes.append({"field": col, "label": _COL_TO_NAME.get(col, col.replace("_", " ").title()),
                            "old": stored[col], "new": value})
    return changes


def _planet_rows_text(rows: list[dict]) -> str:
    # Persist ONLY the rows awaiting review. Replaying the full mixed paste would
    # later overwrite planets that were auto-added and subsequently corrected.
    columns = ["system", "planet_num", "planet_type", "constellation", *P0_COLUMNS]
    headers = ["System", "Planet", "Type", "Constellation", *[_COL_TO_NAME[c] for c in P0_COLUMNS]]
    return "\t".join(headers) + "\n" + "\n".join(
        "\t".join(str(row.get(c, "")) for c in columns) for row in rows)


def _contribute_planet_rows(con, rows: list[dict]) -> tuple[int, int, list[dict], list[str]]:
    """Insert new planets atomically; never update an existing row without review."""
    columns = ["system", "planet_num", "planet_type", "constellation", *P0_COLUMNS]
    sql = (f"INSERT INTO pp_planets ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)}) "
           "ON CONFLICT(system, planet_num) DO NOTHING RETURNING system")
    imported = unchanged = 0
    pending, differences = [], []
    for row in rows:
        inserted = con.execute(sql, [row[c] for c in columns]).fetchone()
        if inserted:
            imported += 1
            continue
        stored = con.execute("SELECT * FROM pp_planets WHERE system=? AND planet_num=?",
                             (row["system"], row["planet_num"])).fetchone()
        changes = _planet_changes(stored, row)
        if not changes:
            unchanged += 1
            continue
        pending.append(row)
        for change in changes:
            if len(differences) < 20:
                differences.append(f"{row['system']} P{row['planet_num']} · {change['label']}: "
                                   f"{change['old']} → {change['new']}")
    return imported, unchanged, pending, differences


@router.post("/api/planets/import")
def import_planets(req: ImportRequest,
                   pp_session: str = Cookie(default=None),
                   context_id: int = Depends(require_context)):
    """Add new planets immediately; queue only changes to existing planets for review."""
    ensure_tables()
    con = get_connection()
    rows, skipped, errors = _parse_planet_rows(req.text, con)
    if not rows and skipped == 0 and not errors:
        con.close()
        raise HTTPException(status_code=400, detail="No data provided")

    if is_admin(pp_session):
        imported, wskip = _write_planet_rows(con, rows)
        con.commit()
        con.close()
        _invalidate_planetdb_cache()
        return {"queued": False, "imported": imported,
                "skipped": skipped + wskip, "errors": errors[:10]}

    imported, unchanged, pending, differences = _contribute_planet_rows(con, rows)
    submitter = _submitter_name(con, context_id) if imported or pending else ""
    if pending:
        con.execute(
            "INSERT INTO pp_planet_submissions (context_id, submitter_name, raw_text, "
            "planet_count, status) VALUES (?,?,?,?, 'pending')",
            (context_id, submitter, _planet_rows_text(pending), len(pending)),
        )
    con.commit()
    con.close()
    if imported:
        _invalidate_planetdb_cache()
    if pending:
        notify_admin_discord("Planet value changes need review",
                             f"{len(pending)} existing planet(s) submitted by {submitter}. "
                             f"{imported} new planet(s) added immediately. "
                             "Review in Admin → Planet submissions.\n" + "\n".join(differences))
    elif imported:
        notify_admin_discord("New planets added",
                             f"{imported} new planet(s) added by {submitter}. No approval needed.")
    return {"queued": bool(pending), "submitted": len(pending), "imported": imported,
            "unchanged": unchanged, "skipped": skipped, "errors": errors[:10]}


@router.get("/api/planet-submissions/reviews")
def get_planet_submission_reviews(context_id: int = Depends(require_context)):
    """The caller's reviewed contributions, retained until explicitly acknowledged."""
    if not feature_enabled_for("planet_submission_reviews", context_id):
        return {"reviews": []}
    ensure_tables()
    with get_connection() as con:
        reviews = con.execute(
            "SELECT id, planet_count, status, created_at, reviewed_at "
            "FROM pp_planet_submissions WHERE context_id=? "
            "AND status IN ('approved', 'rejected') AND review_seen_at IS NULL "
            "ORDER BY reviewed_at DESC, id DESC LIMIT 20",
            (context_id,),
        ).fetchall()
    return {"reviews": [dict(row) for row in reviews]}


@router.post("/api/planet-submissions/{sub_id}/acknowledge")
def acknowledge_planet_submission(sub_id: int, context_id: int = Depends(require_context)):
    """Dismiss only the caller's reviewed submission; repeated requests are harmless."""
    if not feature_enabled_for("planet_submission_reviews", context_id):
        raise HTTPException(status_code=404, detail="Not found")
    ensure_tables()
    with get_connection() as con:
        n = con.execute(
            "UPDATE pp_planet_submissions "
            # The column is TEXT; datetime('now') also translates to UTC text on Postgres.
            "SET review_seen_at=COALESCE(review_seen_at, datetime('now')) "
            "WHERE id=? AND context_id=? AND status IN ('approved', 'rejected')",
            (sub_id, context_id),
        ).rowcount
        if not n:
            raise HTTPException(status_code=404, detail="Submission not found")
    return {"acknowledged": True}


@router.get("/api/planet-submissions")
def list_planet_submissions(status: str = "pending", _: int = Depends(require_admin)):
    """Admin: list planet-data submissions awaiting review, each with a parsed preview
    of its planets flagged new vs overwrite (against the current live Planet DB)."""
    ensure_tables()
    con = get_connection()
    subs = con.execute(
        "SELECT id, submitter_name, raw_text, planet_count, status, created_at "
        "FROM pp_planet_submissions WHERE status=? ORDER BY created_at DESC, id DESC",
        (status,),
    ).fetchall()
    existing = {(r["system"], r["planet_num"]): dict(r) for r in
                con.execute("SELECT * FROM pp_planets")}
    out = []
    for s in subs:
        rows, _skip, _err = _parse_planet_rows(s["raw_text"], con)
        planets = [{
            "system": r["system"], "planet_num": r["planet_num"],
            "planet_type": r["planet_type"],
            "exists": (r["system"], r["planet_num"]) in existing,
            "changes": _planet_changes(existing[(r["system"], r["planet_num"])], r)
                       if (r["system"], r["planet_num"]) in existing else [],
        } for r in rows]
        out.append({
            "id": s["id"], "submitter_name": s["submitter_name"],
            "planet_count": s["planet_count"], "status": s["status"],
            "created_at": s["created_at"], "planets": planets,
        })
    con.close()
    return {"submissions": out}


@router.post("/api/planet-submissions/{sub_id}/approve")
def approve_planet_submission(sub_id: int, _: int = Depends(require_admin)):
    """Admin: apply a submission to the live Planet DB (insert new / overwrite existing)."""
    ensure_tables()
    con = get_connection()
    s = con.execute(
        "SELECT raw_text FROM pp_planet_submissions WHERE id=? AND status='pending'", (sub_id,)
    ).fetchone()
    if not s:
        con.close()
        raise HTTPException(status_code=404, detail="Submission not found or already reviewed")
    rows, skipped, errors = _parse_planet_rows(s["raw_text"], con)
    imported, wskip = _write_planet_rows(con, rows)
    con.execute(
        "UPDATE pp_planet_submissions SET status='approved', reviewed_at=CURRENT_TIMESTAMP WHERE id=?",
        (sub_id,),
    )
    con.commit()
    con.close()
    _invalidate_planetdb_cache()
    return {"approved": True, "imported": imported, "skipped": skipped + wskip, "errors": errors[:10]}


@router.post("/api/planet-submissions/{sub_id}/reject")
def reject_planet_submission(sub_id: int, _: int = Depends(require_admin)):
    """Admin: discard a submission without touching the Planet DB."""
    ensure_tables()
    con = get_connection()
    n = con.execute(
        "UPDATE pp_planet_submissions SET status='rejected', reviewed_at=CURRENT_TIMESTAMP "
        "WHERE id=? AND status='pending'",
        (sub_id,),
    ).rowcount
    con.commit()
    con.close()
    if not n:
        raise HTTPException(status_code=404, detail="Submission not found or already reviewed")
    return {"rejected": True}


@router.delete("/api/planets")
def clear_planets(context_id: int = Depends(require_context), _: int = Depends(require_admin)):
    """Wipe the planet database. **Site admin only, since 2026-08-15.**

    `pp_planets` is GLOBAL — one shared table of community-contributed planet data behind every
    user's PI planning. This was gated on `require_context`, i.e. any logged-in player, and the
    "Clear all" button sat in plain sight on the Planet DB page next to Import. On 2026-08-15
    production was found with 0 rows: every planet, for everybody, behind one confirm dialog.

    Nothing about the endpoint said "global" — it reads like the per-account clears elsewhere in
    this file, which is precisely the trap. `require_admin` and a name that says what it does.

    The import path (`_write_planet_rows`) merges and never deletes, so imports stay open to
    everyone; only the destructive direction is restricted.
    """
    ensure_tables()
    con = get_connection()
    try:
        before = con.execute("SELECT COUNT(*) FROM pp_planets").fetchone()[0]
        con.execute("DELETE FROM pp_planets")
        con.commit()
    finally:
        con.close()
    _invalidate_planetdb_cache()
    # Recorded, not just logged: reconstructing the 2026-08-15 wipe needed eight nightly dumps to
    # bracket it to a DAY, and never did answer who. One row here answers both.
    from app.audit import record, GLOBAL_SCOPE
    record("planets.clear", scope=GLOBAL_SCOPE, context_id=context_id,
           target="pp_planets", affected=before,
           detail="cleared the shared planet database")
    return {"cleared": True, "deleted": before}


@router.get("/api/constellations")
def list_constellations():
    cached = cache_get_json(_CONSTELLATIONS_CACHE_KEY)
    if cached is not None:
        return cached
    ensure_tables()
    con = get_connection()
    names = [r["constellation"] for r in con.execute(
        "SELECT DISTINCT constellation FROM pp_planets WHERE constellation != '' ORDER BY constellation"
    ).fetchall()]
    # constellation→region map (the `constellations` table is optional — populate via
    # scripts/populate_geo.py). Missing rows just have no region.
    region_of: dict[str, str] = {}
    try:
        for r in con.execute("SELECT name, region FROM constellations"):
            region_of[r["name"]] = r["region"]
    except Exception:
        # See the matching comment in _parse_planet_rows — legitimately absent only in a fresh
        # dev checkout that hasn't run scripts/populate_geo.py yet.
        log.exception("constellations lookup failed (region grouping degraded to none)")
    con.close()
    result = {"constellations": names, "regions": {n: region_of.get(n, "") for n in names}}
    cache_set_json(_CONSTELLATIONS_CACHE_KEY, result, ttl=3600)
    return result


@router.get("/api/systems/search")
def search_systems(q: str = ""):
    """Solar systems matching `q`, for the reaction/build-system typeahead.

    That setting is resolved by exact name (`app.reactions.settings._resolve_system_id`) and
    rejected if unknown, so a typo silently leaves every job-fee estimate light — this makes the
    right spelling one click away. Static SDE geography only (no per-user data), so it is open
    like `/api/constellations`; min length and the 25-row cap match `/api/industry/search`.
    Constellation + region + security come back with each hit because a bare system name doesn't
    disambiguate for a player who knows their space by region, and security drives rig bonuses.
    """
    q = (q or "").strip()
    if len(q) < 2:
        return {"results": []}
    con = get_connection()
    try:
        # LOWER() both sides — Postgres LIKE is case-sensitive (see /api/industry/search).
        # Prefix hits first, then shortest, so typing a full name puts the exact system on top.
        rows = con.execute(
            "SELECT system, constellation, security, system_id FROM system_geo "
            "WHERE LOWER(system) LIKE ? "
            "ORDER BY CASE WHEN LOWER(system) LIKE ? THEN 0 ELSE 1 END, LENGTH(system), system "
            "LIMIT 25",
            (f"%{q.lower()}%", f"{q.lower()}%"),
        ).fetchall()
        region_of: dict[str, str] = {}
        try:
            for r in con.execute("SELECT name, region FROM constellations"):
                region_of[r["name"]] = r["region"]
        except Exception:
            # Optional table (scripts/populate_geo.py) — degrade to no region, don't fail search.
            log.exception("constellations lookup failed (region label degraded to none)")
    except Exception:
        # system_geo is absent in a fresh checkout that never ran populate_geo.py. The field it
        # feeds is free text and validates on save, so an empty list is a working fallback.
        log.exception("system search failed")
        return {"results": []}
    finally:
        con.close()
    return {"results": [{
        "system": r["system"],
        "constellation": r["constellation"] or "",
        "region": region_of.get(r["constellation"] or "", ""),
        "security": round(r["security"], 1) if r["security"] is not None else None,
        "system_id": r["system_id"],
    } for r in rows]}
