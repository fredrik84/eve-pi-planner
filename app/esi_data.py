"""
Character data API: the ESI-authenticated character list, corp-wallet donation
summary, dummy (synthetic) characters, and manual planet refresh. OAuth login /
callback / logout and session/admin helpers live in app.esi — this module
imports what it needs from there rather than duplicating it.
"""
import json as _json
import logging
import time
from contextlib import closing
from datetime import datetime

from app import esi_http
from fastapi import APIRouter, Cookie, Depends, HTTPException
from pydantic import BaseModel

from app.sde import get_connection
from app.cache import cache_get_json, cache_set_json, cache_invalidate, charlist_key
from app.esi import (
    WALLET_SCOPE,
    _session_lookup, _is_configured, admin_and_tester_status_for_context,
    require_context, _get_valid_token, _fetch_skills, _fetch_planets, _fetch_alliance_id,
    ensure_char_tables, natural_name_key, revoke_refresh_token,
    # Shared with delete_account() in app.esi so the two deletion paths can't drift apart —
    # see the comments beside the lists there for what each deliberately excludes.
    _CHAR_OWNED_TABLES, _table_exists,
)

router = APIRouter()
log = logging.getLogger(__name__)

# /api/characters is invalidated (not TTL-expired-only) by every write path that changes what it
# returns: rescan, character add/remove, dummy edits. TTL is only a safety net for a missed spot.
_CHARLIST_TTL = 300

# ── Corp wallet (admin: see donations without logging the toon into the game) ──────

def _resolve_names(ids: list[int], client) -> dict[int, str]:
    """Resolve character/corp ids to names via /universe/names/ (best-effort)."""
    out: dict[int, str] = {}
    ids = [int(i) for i in ids if i]
    for i in range(0, len(ids), 1000):
        chunk = ids[i:i + 1000]
        try:
            r = esi_http.post("universe/names/?datasource=tranquility", client=client, json=chunk)
            if r.status_code == 200:
                for x in r.json():
                    out[x["id"]] = x["name"]
        except Exception:
            pass
    return out


def _wallet_character(context_id: int):
    """First character in this context that authorised the corp-wallet scope, or None."""
    con = get_connection()
    rows = con.execute(
        "SELECT character_id, character_name, scopes FROM pp_characters WHERE context_id=?",
        (context_id,),
    ).fetchall()
    con.close()
    for r in rows:
        if WALLET_SCOPE in (r["scopes"] or "").split():
            return r
    return None


def corp_wallet_summary(context_id: int) -> dict:
    """Corp wallet balance + recent player donations, read via the context's wallet character.

    Shapes (all carry `connected`):
      {connected: False}                              → no wallet character linked yet
      {connected: True, error: 'token'|'role'|'fetch'}→ linked but unavailable (re-auth / no role)
      {connected: True, balance, total_balance, donations:[...], total_donated, corp_name, ...}
    """
    ch = _wallet_character(context_id)
    if not ch:
        return {"connected": False}
    cid, name = ch["character_id"], ch["character_name"]
    token = _get_valid_token(cid)
    if not token:
        return {"connected": True, "character_name": name, "error": "token"}
    try:
        with esi_http.client(timeout=15) as client:
            pub = esi_http.get(f"characters/{cid}/?datasource=tranquility", client=client).json()
            corp_id = pub.get("corporation_id")
            corp = esi_http.get(f"corporations/{corp_id}/?datasource=tranquility", client=client).json()
            corp_name = corp.get("name")

            wresp = esi_http.get(f"corporations/{corp_id}/wallets/?datasource=tranquility", client=client, token=token)
            if wresp.status_code in (401, 403):
                # Authorised, but the character lacks the in-game role to read the corp wallet.
                return {"connected": True, "character_name": name, "corp_id": corp_id,
                        "corp_name": corp_name, "error": "role"}
            wresp.raise_for_status()
            wallets = sorted(wresp.json() or [], key=lambda w: w.get("division", 0))
            total = sum(w.get("balance", 0) for w in wallets)
            master = next((w.get("balance", 0) for w in wallets if w.get("division") == 1),
                          wallets[0].get("balance", 0) if wallets else 0)

            donations: list[dict] = []
            total_donated = 0.0
            journal_status = None
            journal_count = 0
            journal_modified = None
            journal_expires = None
            ref_types: dict[str, int] = {}
            try:
                jresp = esi_http.get(
                    f"corporations/{corp_id}/wallets/1/journal/?datasource=tranquility",
                    client=client, token=token,
                )
                journal_status = jresp.status_code
                # ESI caches the corp journal ~1h; surface when its snapshot was taken / next refreshes
                # so the UI can explain why a fresh donation (in the balance) isn't in the log yet.
                journal_modified = jresp.headers.get("last-modified")
                journal_expires = jresp.headers.get("expires")
                if jresp.status_code == 200:
                    entries = jresp.json() or []
                    journal_count = len(entries)
                    for e in entries:                                   # diagnostic: what ref_types exist
                        rt = e.get("ref_type", "?")
                        ref_types[rt] = ref_types.get(rt, 0) + 1
                    # A player giving ISK to the corp lands as `player_donation`; match any
                    # positive donation-typed entry so a CCP relabel can't silently hide it.
                    dons = [e for e in entries
                            if (e.get("amount") or 0) > 0 and "donation" in (e.get("ref_type") or "")]
                    dons.sort(key=lambda e: e.get("date", ""), reverse=True)
                    total_donated = sum(e.get("amount", 0) for e in dons)
                    dons = dons[:30]
                    names = _resolve_names(list({e.get("first_party_id") for e in dons if e.get("first_party_id")}), client)
                    for e in dons:
                        donations.append({
                            "date": e.get("date"),
                            "amount": e.get("amount"),
                            "donor": names.get(e.get("first_party_id"), str(e.get("first_party_id") or "?")),
                            "reason": (e.get("reason") or "").strip(),
                            "ref_type": e.get("ref_type"),
                        })
            except Exception:
                pass

            return {"connected": True, "character_name": name, "corp_id": corp_id, "corp_name": corp_name,
                    "balance": master, "total_balance": total,
                    "divisions": [{"division": w.get("division"), "balance": w.get("balance", 0)} for w in wallets],
                    "donations": donations, "total_donated": total_donated,
                    "journal_status": journal_status, "journal_count": journal_count,
                    "journal_modified": journal_modified, "journal_expires": journal_expires,
                    "ref_types": dict(sorted(ref_types.items(), key=lambda kv: -kv[1])[:12])}
    except Exception:
        return {"connected": True, "character_name": name, "error": "fetch"}


# ── Character API ─────────────────────────────────────────────────────────────

@router.get("/api/characters")
def list_characters(pp_session: str = Cookie(default=None)):
    ensure_char_tables()
    session_info = _session_lookup(pp_session)
    session_char = session_info[0] if session_info else None
    context_id   = session_info[1] if session_info else None

    if context_id:
        t0 = time.monotonic()
        cached = cache_get_json(charlist_key(context_id))
        if cached is not None:
            log.info("charlist cache HIT context=%s in %.1fms", context_id, (time.monotonic() - t0) * 1000)
            return {**cached, "logged_in": session_char is not None, "session_character_id": session_char}
        log.info("charlist cache MISS context=%s", context_id)
    t0 = time.monotonic()

    con = get_connection()
    if context_id:
        rows = con.execute("""
            SELECT character_id, character_name, token_expiry, refresh_token,
                   interplanetary_consolidation, command_center_upgrades,
                   planetology, advanced_planetology, COALESCE(is_dummy, 0) AS is_dummy,
                   COALESCE(mass_reactions, 0) AS mass_reactions,
                   COALESCE(advanced_mass_reactions, 0) AS advanced_mass_reactions,
                   COALESCE(mass_production, 0) AS mass_production,
                   COALESCE(advanced_mass_production, 0) AS advanced_mass_production,
                   COALESCE(dummy_mfg_slots, 0) AS dummy_mfg_slots,
                   COALESCE(dummy_rx_slots, 0) AS dummy_rx_slots,
                   COALESCE(scopes, '') AS scopes, scan_failed_at
            FROM pp_characters WHERE context_id=?
        """, (context_id,)).fetchall()
        # Natural sort (SQL COLLATE NOCASE is plain lexicographic — "alt 10" sorts before
        # "alt 2") so alt-army names order the way a human expects.
        rows = sorted(rows, key=lambda r: (r["is_dummy"], natural_name_key(r["character_name"])))

        # Scoped to this session's own characters via the JOIN below — these used to fetch
        # EVERY character's planets/yield history system-wide (no WHERE at all) and filter down
        # in Python, so every user's load scaled with the WHOLE app's data instead of their own.
        # Measured directly: the unscoped pp_colony_yield fetch alone cost ~360ms with just 12
        # accounts' worth of history — that only gets worse as more users sign up.
        try:
            planet_rows = con.execute("""
                SELECT cp.character_id, cp.planet_id, cp.planet_type, cp.is_extractor, cp.p0_name, cp.upgrade_level,
                       cp.planet_num, cp.num_pins, cp.products, cp.pad_contents, cp.pad_inputs, cp.drain, cp.checkpoint_at,
                       cp.sim_state, cp.esi_modified, cp.esi_expires, COALESCE(cp.is_hybrid, 0) AS is_hybrid,
                       cp.ext_heads, COALESCE(ss.name, '') AS system_name
                FROM pp_char_planets cp
                JOIN pp_characters ch ON ch.character_id = cp.character_id
                LEFT JOIN solar_systems ss ON ss.system_id = cp.solar_system_id
                WHERE ch.context_id=?
            """, (context_id,)).fetchall()
        except Exception:  # no geo table → no system names
            planet_rows = con.execute("""
                SELECT cp.character_id, cp.planet_id, cp.planet_type, cp.is_extractor, cp.p0_name, cp.upgrade_level,
                       cp.planet_num, cp.num_pins, cp.products, cp.pad_contents, cp.pad_inputs, cp.drain, cp.checkpoint_at,
                       cp.sim_state, cp.esi_modified, cp.esi_expires, COALESCE(cp.is_hybrid, 0) AS is_hybrid,
                       cp.ext_heads, '' AS system_name
                FROM pp_char_planets cp
                JOIN pp_characters ch ON ch.character_id = cp.character_id
                WHERE ch.context_id=?
            """, (context_id,)).fetchall()
    else:
        rows = []
        planet_rows = []

    # Per-colony yield history (oldest→newest), for the measured-decline burn-down. The parallel
    # centroid series (install_ts + head centroid per program) dates the last reseat/redeploy below.
    yield_hist: dict[tuple, list] = {}
    centroid_hist: dict[tuple, list] = {}
    try:
        for y in (con.execute("""
            SELECT y.character_id, y.planet_id, y.install_ts, y.peak_day, y.prog_days, y.scanned_ts,
                   y.head_centroid
            FROM pp_colony_yield y
            JOIN pp_characters ch ON ch.character_id = y.character_id
            WHERE ch.context_id=?
            ORDER BY y.install_ts ASC
        """, (context_id,)).fetchall() if context_id else []):
            key = (y["character_id"], y["planet_id"])
            yield_hist.setdefault(key, []).append(
                {"install": y["install_ts"], "peak": round(y["peak_day"] or 0),
                 "prog_days": y["prog_days"], "ts": y["scanned_ts"]})
            centroid_hist.setdefault(key, []).append((y["install_ts"], y["head_centroid"]))
    except Exception:
        yield_hist = {}
        centroid_hist = {}

    # Running reaction jobs per character — the Reactions tool tracks these in pp_char_industry_jobs;
    # surfaced here so the Characters tab shows a toon's active reactions alongside its PI colonies
    # (the parallel the user asked for). Only present for characters opted into job tracking and
    # only after a jobs refresh has populated the table — absent otherwise, not an error. Same DB as
    # the SDE `types` table, so product names resolve in one connection.
    reaction_jobs_by_char: dict[int, list] = {}
    # Every character we hold a jobs SNAPSHOT for, whether or not it still has anything running.
    # Row presence — not job presence — is what says "this data exists and something has to keep it
    # current"; a character that dropped the scope can no longer refresh it (see
    # `reactions_scope_lost` below).
    # Read (and turned into row presence) BEFORE the formatting block below, and not cleared by its
    # handler: the notification side suppresses this character's reaction alerts on the strength of
    # the same rows, so a type-lookup or malformed-job failure here must not be able to take the
    # prompt away while the alerts stay silent.
    _jobs_row_chars: set[int] = set()
    _job_rows: list = []
    try:
        _job_rows = con.execute("""
            SELECT ij.character_id, ij.jobs_json
            FROM pp_char_industry_jobs ij
            JOIN pp_characters ch ON ch.character_id = ij.character_id
            WHERE ch.context_id=?
        """, (context_id,)).fetchall() if context_id else []
        _jobs_row_chars = {j["character_id"] for j in _job_rows}
    except Exception:
        _job_rows, _jobs_row_chars = [], set()
    try:
        _raw_jobs: list[tuple] = []   # (character_id, job dict) for active reaction jobs
        _needed_type_ids: set[int] = set()
        for j in _job_rows:
            try:
                jobs = _json.loads(j["jobs_json"]) if j["jobs_json"] else []
            except Exception:
                continue
            for job in jobs:
                if job.get("activity_id") != 9 or job.get("status") not in ("active", "paused", "ready"):  # 9 = Reactions
                    continue
                _raw_jobs.append((j["character_id"], job))
                if job.get("product_type_id"):
                    _needed_type_ids.add(job["product_type_id"])
        type_names: dict[int, str] = {}
        if _needed_type_ids:
            ph = ",".join("?" * len(_needed_type_ids))
            type_names = {t["type_id"]: t["name"]
                          for t in con.execute(f"SELECT type_id, name FROM types WHERE type_id IN ({ph})",
                                               list(_needed_type_ids))}
        for cid, job in _raw_jobs:
            end = job.get("end_date")
            hours_left = None
            if end:
                try:
                    end_ts = datetime.fromisoformat(end.replace("Z", "+00:00")).timestamp()
                    hours_left = round((end_ts - time.time()) / 3600.0, 1)
                except Exception:
                    pass
            reaction_jobs_by_char.setdefault(cid, []).append({
                "name": type_names.get(job.get("product_type_id"), str(job.get("product_type_id"))),
                "runs": job.get("runs"),
                "status": job.get("status"),
                "facility_name": job.get("facility_name"),
                "hours_left": hours_left,
            })
    except Exception:
        reaction_jobs_by_char = {}

    con.close()

    # Local import (avoids a circular import at module load — planner imports esi, not esi_data).
    from app.planner_advisor import reseat_redeploy_events

    char_planets: dict[int, list] = {}
    for p in planet_rows:
        cid = p["character_id"]
        try:
            products = _json.loads(p["products"]) if p["products"] else []
        except Exception:
            products = []
        # Parse sim_state once and reuse below — it used to be re-parsed independently for pads,
        # production rate and program_days (3x _json.loads() of the same string per planet), which
        # added up across a real fleet's ~300+ planets. A parse failure here still degrades each of
        # the three downstream uses exactly as before (each already falls back gracefully on its own).
        sim = None
        if p["sim_state"]:
            try:
                sim = _json.loads(p["sim_state"])
            except Exception:
                sim = None
        # Pads: forward-simulate the colony to request time (matches the live in-game launchpad);
        # fall back to the raw ESI checkpoint snapshot for planets we can't simulate.
        pads = []
        if sim:
            try:
                from app.pi_sim import project
                pads = [{"type_id": o["type_id"], "name": o["name"], "amount": o["amount"]}
                        for o in project(sim)]
            except Exception:
                pads = []
        if not pads:
            try:
                pads = _json.loads(p["pad_contents"]) if p["pad_contents"] else []
            except Exception:
                pads = []
        # FACTORY planets have no sim_state, so `pads` above is the raw (often days-old) ESI checkpoint.
        # Project the FINAL product forward at its effective rate, capped by P1 runout — so the "In pads
        # ~est" tracks reality (P4 especially) and agrees with the dashboard instead of freezing.
        if not p["is_extractor"]:
            try:
                if products:
                    from app.planner import project_factory_pad
                    _tid = products[0]["type_id"]
                    _base = next((it.get("amount", 0) or 0 for it in pads if it.get("type_id") == _tid), 0)
                    _proj = project_factory_pad(_tid, _json.loads(p["pad_inputs"] or "[]"), _base, p["checkpoint_at"],
                                                drain=_json.loads(p["drain"] or "null"))
                    pads = [it for it in pads if it.get("type_id") != _tid]
                    if round(_proj) >= 1:
                        pads.insert(0, {"type_id": _tid, "name": products[0].get("name"), "amount": int(round(_proj))})
            except Exception:
                pass
        # Production rate (units/day) per output — reliable (from the extractor program config,
        # not the stale stored volume). Used by the Analyze tab to map setup vs a plan's needs.
        production = []
        if sim:
            try:
                for o in (sim.get("outputs") or []):
                    # Sustainable (extraction-limited) rate — poor planets can't hold full factory
                    # output, so this is the honest "units/day toward a quota". Falls back to the
                    # launchpad rate for sim states scanned before rate_sustained existed.
                    full = o.get("rate", 0) or 0                     # full factory appetite
                    sustained = o.get("rate_sustained")             # None on pre-rate_sustained scans
                    stale = sustained is None                       # → we're showing the optimistic full rate
                    rate = (sustained if sustained is not None else full) or 0
                    ext = o.get("ext_refined", full) or full      # heads' refined rate, BEFORE factory clip
                    if rate > 0:
                        # exportable=False means this output is entirely self-consumed by a
                        # colocated on-planet factory line (see pi_sim.colony_sim_state) — not
                        # available to the rest of the account. Default True so sim_state JSON
                        # scanned before this field existed keeps today's behavior until rescanned.
                        entry = {
                            "type_id": o["type_id"], "name": o["name"],
                            "per_day": round(rate * 86400),
                            "full_per_day": round(full * 86400),
                            # unclipped extraction the heads sustain — the surplus over full_per_day is
                            # the decay/overshoot buffer that rate_sustained hides once factory-limited
                            "ext_per_day": round(ext * 86400),
                            # extraction-limited: the planet can't keep its own factories fed
                            "capped": (not stale) and full > 0 and rate < full * 0.97,
                            "stale": stale,
                            "exportable": o.get("exportable", True),
                        }
                        if o.get("chain_input_type") is not None:
                            entry["chain_input_type"] = o["chain_input_type"]
                            entry["chain_need_per_day"] = round((o.get("chain_need_per_day") or 0) )
                        production.append(entry)
            except Exception:
                production = []
        program_days = None      # the extraction-program length the player set (install→expiry)
        prog_expiry = None       # extraction-program expiry (epoch) → drives the "extraction left" readout
        ext_p0_day = None        # game-true average P0 extraction/day (matches the in-game units/hour)
        if sim:
            try:
                program_days = sim.get("program_days")
                ext_p0_day = sim.get("peak_p0_day")
                prog_expiry = sim.get("expiry")
            except Exception:
                program_days = None
        # Last reseat / redeploy dates from the head-centroid trail — when the heads last shuffled
        # within reach (reseat) vs when the command centre last moved beyond it (redeploy).
        try:
            _ecus = _json.loads(p["ext_heads"]) if p["ext_heads"] else None
        except Exception:
            _ecus = None
        _events = reseat_redeploy_events(centroid_hist.get((cid, p["planet_id"]), []), _ecus)
        char_planets.setdefault(cid, []).append({
            "planet_id":     p["planet_id"],
            "planet_type":   p["planet_type"],
            "is_extractor":  bool(p["is_extractor"]),
            "is_hybrid":     bool(p["is_hybrid"]),
            "p0_name":       p["p0_name"],
            "upgrade_level": p["upgrade_level"],
            "system":        p["system_name"],
            "planet_num":    p["planet_num"],
            "num_pins":      p["num_pins"],
            "products":      products,
            "pads":          pads,
            "production":    production,
            "program_days":  program_days,
            "expiry":        prog_expiry,
            "esi_modified":  p["esi_modified"],
            "esi_expires":   p["esi_expires"],
            "ext_p0_day":    ext_p0_day,
            "yield_history": yield_hist.get((cid, p["planet_id"]), []),
            "reseat_at":     _events["reseat_at"],
            "redeploy_at":   _events["redeploy_at"],
        })

    chars = []
    for r in rows:
        is_dummy = bool(r["is_dummy"])
        # A character's token is usable as long as a refresh token exists — access tokens
        # expire in 20 minutes but are transparently refreshed on use. Only a truly revoked
        # or missing refresh token means the character needs to be re-added.
        token_ok = True if is_dummy else bool(r["refresh_token"])
        # A wallet-only toon (corp-wallet scope, no planets scope) is just a money viewer — it isn't
        # a PI character. Flagged so the UI can label it and keep it out of PI pickers; the planner /
        # dashboard exclude it in SQL already.
        sc = r["scopes"] or ""
        wallet_only = ("read_corporation_wallets" in sc) and ("manage_planets" not in sc)
        my_planets = char_planets.get(r["character_id"], [])
        # Earliest moment ESI will have anything new for this character (min of its planets'
        # Expires, ignoring ones already in the past — those are already rescan-ready now).
        _future_expiries = [p["esi_expires"] for p in my_planets
                             if p["esi_expires"] and p["esi_expires"] > time.time()]
        next_data_at = min(_future_expiries) if _future_expiries and len(_future_expiries) == len(my_planets) else None
        chars.append({
            "character_id":   r["character_id"],
            "name":           r["character_name"],
            "token_ok":       token_ok,
            # When an UNATTENDED alert rescan last failed on something that isn't a dead token —
            # a timeout or an ESI 5xx, which leave `token_ok` green. Surfaced because alerts for
            # this character are being held back while it is set, and a page that shows nothing
            # would make that silence unexplainable.
            "scan_failed_at": r["scan_failed_at"],
            "is_dummy":       is_dummy,
            "wallet_only":    wallet_only,
            "max_planets":    1 + r["interplanetary_consolidation"],
            "ccu":            r["command_center_upgrades"],
            "planetology":    r["planetology"],
            "adv_planetology":r["advanced_planetology"],
            "planets":        my_planets,
            "next_data_at":   next_data_at,
            # Reaction skills + capacity (mirrors the PI skill stats above). reaction_slots =
            # 1 base + 1/level of Mass Reactions + 1/level of Advanced Mass Reactions, capped at
            # the game's real max of 11 (same formula as reactions.reaction_slots).
            "mass_reactions":     r["mass_reactions"],
            "adv_mass_reactions": r["advanced_mass_reactions"],
            # A placeholder has no skills at all: its slot counts are the ones the user DECLARED,
            # not a formula over skill columns (which can never read below 1 — see dummy_mfg_slots).
            "reaction_slots":     (r["dummy_rx_slots"] if is_dummy else
                                   min(11, 1 + r["mass_reactions"] + r["advanced_mass_reactions"])),
            # Manufacturing skills + capacity (Industry planner). manufacturing_slots =
            # 1 base + 1/level of Mass Production + 1/level of Advanced Mass Production, capped 11.
            "mass_production":       r["mass_production"],
            "adv_mass_production":   r["advanced_mass_production"],
            "manufacturing_slots":   (r["dummy_mfg_slots"] if is_dummy else
                                      min(11, 1 + r["mass_production"] + r["advanced_mass_production"])),
            "reactions_opted_in": "read_character_jobs" in sc,
            # Opted into job tracking but the token predates (or never got) the corrected
            # structure-read scope — so facility names can't resolve and show as "Structure #<id>".
            # The UI nudges these characters to re-authorise (see esi.STRUCTURES_SCOPE's note).
            "reactions_needs_structures": ("read_character_jobs" in sc) and ("universe.read_structures" not in sc),
            # We hold a reaction-job snapshot for this character but its token no longer carries the
            # jobs scope — re-authorising through the NORMAL login drops the opt-in one, and nothing
            # says so. The snapshot then never updates again, so the Reactions tab and the reaction
            # alerts are both reading data frozen at whatever the last successful refresh saw. The
            # UI turns this into a one-click re-authorise, and the alert rescan holds those alerts
            # back only BECAUSE this prompt exists to name the fix (TODO §37a).
            "reactions_scope_lost": ("read_character_jobs" not in sc) and (r["character_id"] in _jobs_row_chars),
            "reaction_jobs":      reaction_jobs_by_char.get(r["character_id"], []),
        })
    _admin, _tester = admin_and_tester_status_for_context(context_id)
    from app.groups import managed_group_ids, caller_allowed_pages
    is_group_manager = bool(context_id and not _admin and managed_group_ids(context_id))
    # Site admins always see every page regardless of any group's restriction (same "admin
    # bypasses gating" convention used everywhere else in this app) — only a non-admin's own
    # group restriction (if any) applies. None = unrestricted (the common case).
    restricted_pages = None if (_admin or not context_id) else caller_allowed_pages(context_id)
    result = {
        "characters": chars,
        "configured": _is_configured(),
        "is_admin":   _admin,
        "is_tester":  _tester,
        "is_group_manager": is_group_manager,
        "restricted_pages": restricted_pages,
    }
    if context_id:
        log.info("charlist cache MISS context=%s built in %.1fms", context_id, (time.monotonic() - t0) * 1000)
        cache_set_json(charlist_key(context_id), result, ttl=_CHARLIST_TTL)
    return {
        **result,
        "logged_in": session_char is not None,
        "session_character_id": session_char,
    }


@router.delete("/api/characters/{character_id}")
def remove_character(character_id: int, context_id: int = Depends(require_context)):
    """Disconnect a character: forget its tokens and every piece of per-character state.

    Hard delete, not a soft unlink. A row left behind with context_id cleared would still hold a
    live refresh token — i.e. we could still read that character from ESI — which is the exact
    thing a user clicking "disconnect" is asking us to stop doing (see rule 8). It also matches
    what this endpoint has always done for placeholder and wallet-only characters.

    Irreversible for measured history: pp_colony_yield samples (the per-colony yield trend across
    reseats) cannot be re-derived by re-adding the character, since ESI only reports the CURRENT
    program. The UI confirm names that explicitly.
    """
    ensure_char_tables()
    con = get_connection()

    # Ownership check first — every delete below is keyed by character_id alone.
    row = con.execute(
        "SELECT character_name, refresh_token FROM pp_characters WHERE character_id=? AND context_id=?",
        (character_id, context_id),
    ).fetchone()
    if not row:
        con.close()
        raise HTTPException(status_code=404, detail="No such character on this account")
    char_name    = row["character_name"]
    stored_token = row["refresh_token"]

    try:
        for table in _CHAR_OWNED_TABLES:
            if not _table_exists(con, table):
                continue
            con.execute(f"DELETE FROM {table} WHERE character_id=?", (character_id,))

        # The designated market-data reader. _market_character already falls back to the first
        # scoped character, but leaving a dangling id here means the fallback silently decides
        # something the user explicitly chose — clear it so the next pick is deliberate.
        if _table_exists(con, "pp_market_config"):
            con.execute(
                "UPDATE pp_market_config SET market_character_id=NULL "
                "WHERE context_id=? AND market_character_id=?",
                (context_id, character_id),
            )

        # Saved plans store a factory-character priority list as a JSON id array. A stale id is a
        # harmless no-op to the planner, but it's exactly the residue a disconnect should clear.
        for prof in con.execute(
            "SELECT id, factory_character_ids FROM pp_profiles WHERE context_id=?", (context_id,)
        ).fetchall():
            try:
                ids = _json.loads(prof["factory_character_ids"] or "[]")
            except (TypeError, ValueError):
                continue
            if character_id in ids:
                con.execute("UPDATE pp_profiles SET factory_character_ids=? WHERE id=?",
                            (_json.dumps([i for i in ids if i != character_id]), prof["id"]))

        # Sessions are bound to the character you logged in WITH, but scoped to the account. If
        # the disconnected character is that one, re-point the session at any remaining character
        # rather than logging the user out mid-action; only a now-empty account ends the session.
        survivor = con.execute(
            "SELECT character_id FROM pp_characters WHERE context_id=? AND character_id!=? "
            "ORDER BY character_id LIMIT 1",
            (context_id, character_id),
        ).fetchone()
        if survivor:
            con.execute("UPDATE pp_sessions SET character_id=? WHERE character_id=? AND context_id=?",
                        (survivor["character_id"], character_id, context_id))
        else:
            con.execute("DELETE FROM pp_sessions WHERE character_id=? AND context_id=?",
                        (character_id, context_id))

        con.execute("DELETE FROM pp_characters WHERE character_id=? AND context_id=?",
                    (character_id, context_id))
        con.commit()
    except Exception:
        con.rollback()
        con.close()
        log.exception("disconnect character %s failed", character_id)
        raise HTTPException(status_code=500, detail="Disconnect failed — no data was changed")
    con.close()

    # After the commit: the user's data is gone regardless of whether CCP answers us.
    revoked = revoke_refresh_token(stored_token)

    cache_invalidate(charlist_key(context_id))
    return {"removed": character_id, "name": char_name, "token_revoked": revoked,
            "logged_out": survivor is None}


# ── Dummy (synthetic) characters ─────────────────────────────────────────────
# Let a player who won't log every alt in add placeholder toons that contribute planet
# slots + a CCU level to the plan. They carry no ESI token and no colonies; the planner
# picks them up by context_id exactly like real characters. is_admin ignores them.

class DummyCreate(BaseModel):
    count: int = 1
    max_planets: int = 6        # 1–6 (→ interplanetary_consolidation = max_planets − 1)
    ccu: int = 5               # 1–5 command-centre level
    name_prefix: str = "Alt"
    # Industry job slots the placeholder declares — asked for as SLOTS (what a builder knows about
    # their alt), stored verbatim in dummy_mfg_slots/dummy_rx_slots. 0 = doesn't do that activity,
    # which is the normal case for one of the two pools; 11 is EVE's real max (1 + 5 + 5).
    mfg_slots: int = 0
    rx_slots: int = 0


class DummyEdit(BaseModel):
    name: str | None = None
    max_planets: int | None = None
    ccu: int | None = None
    mfg_slots: int | None = None
    rx_slots: int | None = None


def _clamp(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


@router.post("/api/characters/dummy")
def add_dummy_characters(req: DummyCreate, context_id: int = Depends(require_context)):
    ensure_char_tables()
    count = _clamp(req.count, 1, 100, 1)
    mp = _clamp(req.max_planets, 1, 6, 6)
    ccu = _clamp(req.ccu, 1, 5, 5)
    mfg = _clamp(req.mfg_slots, 0, 11, 0)
    rx = _clamp(req.rx_slots, 0, 11, 0)
    prefix = (req.name_prefix or "Alt").strip()[:40] or "Alt"
    con = get_connection()
    # Globally unique negative ids (below any existing id) so synthetic chars never collide
    # with real EVE character ids (always positive).
    row = con.execute("SELECT MIN(character_id) AS m FROM pp_characters").fetchone()
    next_id = min(0, row["m"] or 0) - 1
    # Number new dummies after the count this context already has, so names stay readable.
    have = con.execute(
        "SELECT COUNT(*) AS c FROM pp_characters WHERE context_id=? AND COALESCE(is_dummy,0)=1",
        (context_id,),
    ).fetchone()["c"]
    created = []
    for i in range(count):
        name = f"{prefix} {have + i + 1}"
        con.execute(
            "INSERT INTO pp_characters (character_id, character_name, interplanetary_consolidation, "
            "command_center_upgrades, context_id, dummy_mfg_slots, dummy_rx_slots, is_dummy) "
            "VALUES (?,?,?,?,?,?,?,1)",
            (next_id, name, mp - 1, ccu, context_id, mfg, rx),
        )
        created.append(next_id)
        next_id -= 1
    con.commit()
    con.close()
    cache_invalidate(charlist_key(context_id))
    return {"created": created, "count": len(created)}


@router.put("/api/characters/dummy/{character_id}")
def edit_dummy_character(character_id: int, req: DummyEdit,
                         context_id: int = Depends(require_context)):
    ensure_char_tables()
    con = get_connection()
    row = con.execute(
        "SELECT 1 FROM pp_characters WHERE character_id=? AND context_id=? AND COALESCE(is_dummy,0)=1",
        (character_id, context_id),
    ).fetchone()
    if not row:
        con.close()
        raise HTTPException(status_code=404, detail="Dummy character not found")
    sets, params = [], []
    if req.name is not None and req.name.strip():
        sets.append("character_name=?"); params.append(req.name.strip()[:60])
    if req.max_planets is not None:
        sets.append("interplanetary_consolidation=?"); params.append(_clamp(req.max_planets, 1, 6, 6) - 1)
    if req.ccu is not None:
        sets.append("command_center_upgrades=?"); params.append(_clamp(req.ccu, 1, 5, 5))
    if req.mfg_slots is not None:
        sets.append("dummy_mfg_slots=?"); params.append(_clamp(req.mfg_slots, 0, 11, 0))
    if req.rx_slots is not None:
        sets.append("dummy_rx_slots=?"); params.append(_clamp(req.rx_slots, 0, 11, 0))
    if sets:
        params += [character_id, context_id]
        con.execute(f"UPDATE pp_characters SET {', '.join(sets)} WHERE character_id=? AND context_id=?", params)
        con.commit()
    con.close()
    cache_invalidate(charlist_key(context_id))
    return {"ok": True}


@router.post("/api/characters/{character_id}/refresh-planets")
def refresh_char_planets(character_id: int, context_id: int = Depends(require_context)):
    con = get_connection()
    ok = con.execute(
        "SELECT 1 FROM pp_characters WHERE character_id=? AND context_id=?",
        (character_id, context_id),
    ).fetchone()
    con.close()
    if not ok:
        raise HTTPException(status_code=403, detail="Character not in your context")
    token = _get_valid_token(character_id)
    if not token:
        raise HTTPException(status_code=400, detail="No valid token for character")
    # Re-fetch skills too. Skills (CCU, interplanetary consolidation, planetology) were only
    # written at add-time, so characters added before a skill column existed keep a stale 0
    # until refreshed. Only overwrite when the fetch actually returned data — a transient ESI
    # failure returns {} and must not wipe good values to 0.
    skills = _fetch_skills(character_id, token)
    if skills:
        con = get_connection()
        con.execute(
            "UPDATE pp_characters SET interplanetary_consolidation=?, command_center_upgrades=?, "
            "planetology=?, advanced_planetology=?, mass_reactions=?, advanced_mass_reactions=?, "
            "mass_production=?, advanced_mass_production=?, industry=?, advanced_industry=? "
            "WHERE character_id=?",
            (
                skills.get("interplanetary_consolidation", 0),
                skills.get("command_center_upgrades", 0),
                skills.get("planetology", 0),
                skills.get("advanced_planetology", 0),
                skills.get("mass_reactions", 0),
                skills.get("advanced_mass_reactions", 0),
                skills.get("mass_production", 0),
                skills.get("advanced_mass_production", 0),
                skills.get("industry", 0),
                skills.get("advanced_industry", 0),
                character_id,
            ),
        )
        con.commit()
        con.close()
    # Alliance affiliation can change over time (moved corps, alliance dissolved, etc.) — keep
    # it fresh on every rescan, same reasoning as skills. Public ESI endpoint, best-effort.
    alliance_id = _fetch_alliance_id(character_id)
    if alliance_id is not None:
        con = get_connection()
        try:
            con.execute("UPDATE pp_characters SET alliance_id=? WHERE character_id=?",
                         (alliance_id, character_id))
            con.commit()
        finally:
            con.close()
    scan = _fetch_planets(character_id, token)
    _clear_scan_failure(character_id, scan)
    cache_invalidate(charlist_key(context_id))
    return {"ok": True, "skills_updated": bool(skills),
            "planets_fetched": scan["fetched"], "planets_skipped_cached": scan["skipped"]}


def _clear_scan_failure(character_id: int, scan: dict) -> None:
    """A successful hand rescan clears the unattended-scan failure marker.

    Without this the amber dot is permanent: only the alert job ever cleared the flag, and it only
    runs for characters that still have a due alert — so a user who fixed the problem kept the
    warning forever, under a tooltip that told them to rescan.
    """
    # The SAME predicate `_default_scan` uses, and for the same reason: `_fetch_planets`'s outer
    # except returns all-zeros, so a scan that died before the per-planet loop (the list call timed
    # out, the token refresh failed) reports `failed == 0` while having read nothing. Testing only
    # `failed` would clear the marker on precisely the scans that should set it.
    scan = scan or {}
    if scan.get("failed", 0) or (scan.get("fetched", 0) + scan.get("skipped", 0)) < 1:
        return
    con = get_connection()
    try:
        con.execute("UPDATE pp_characters SET scan_failed_at=NULL WHERE character_id=?",
                    (character_id,))
        con.commit()
    except Exception:
        pass
    finally:
        con.close()


@router.get("/api/characters/{character_id}/planets/{planet_id}/history")
def get_colony_history(character_id: int, planet_id: int, days: int = 365,
                       context_id: int = Depends(require_context)):
    from app.colony_history import BUCKET_SECONDS, DAY, RETENTION_DAYS, history_series
    from app.features import feature_enabled_for
    from app.sde import load_pi_data

    if not feature_enabled_for("colony_history", context_id):
        raise HTTPException(status_code=404, detail="Colony history is unavailable")
    if days not in BUCKET_SECONDS:
        raise HTTPException(status_code=422, detail="Choose a supported history range")
    now = int(time.time())
    step = BUCKET_SECONDS[days]
    start = ((now - 1) // step + 1) * step - days * DAY
    retained_from = now - RETENTION_DAYS * DAY

    with closing(get_connection()) as con, con:
        colony = con.execute("""
            SELECT c.character_name, p.planet_num, s.name AS system
              FROM pp_char_planets p
              JOIN pp_characters c ON c.character_id=p.character_id
              LEFT JOIN solar_systems s ON s.system_id=p.solar_system_id
             WHERE c.context_id=? AND p.character_id=? AND p.planet_id=?
        """, (context_id, character_id, planet_id)).fetchone()
        if not colony:
            raise HTTPException(status_code=404, detail="No such colony on this account")
        previous = con.execute("""
            SELECT h.observed_at, h.state FROM pp_colony_history h
              JOIN pp_characters c ON c.character_id=h.character_id
             WHERE c.context_id=? AND h.character_id=? AND h.planet_id=?
               AND h.observed_at>=? AND h.observed_at<?
             ORDER BY h.observed_at DESC LIMIT 1
        """, (context_id, character_id, planet_id, retained_from, start)).fetchone()
        rows = con.execute("""
            SELECT h.observed_at, h.state FROM pp_colony_history h
              JOIN pp_characters c ON c.character_id=h.character_id
             WHERE c.context_id=? AND h.character_id=? AND h.planet_id=?
               AND h.observed_at>=? AND h.observed_at<=?
             ORDER BY h.observed_at
        """, (context_id, character_id, planet_id, start, now)).fetchall()
        legacy = con.execute("""
            SELECT install_ts, p0_type_id, peak_day, prog_days FROM pp_pi_program_ledger
             WHERE context_id=? AND character_id=? AND planet_id=? AND install_ts<=?
               AND install_ts + COALESCE(prog_days, 0) * 86400 > ?
             ORDER BY install_ts
        """, (context_id, character_id, planet_id, now, start)).fetchall()
    observations = [(int(row["observed_at"]), _json.loads(row["state"]))
                    for row in ([previous] if previous else []) + rows]
    return {
        "colony": dict(colony), "start": start, "end": now, "step": step,
        "series": history_series(observations, legacy, load_pi_data(), start, now, step),
    }


@router.post("/api/characters/{character_id}/refresh-planet/{planet_id}")
def refresh_one_planet(character_id: int, planet_id: int, context_id: int = Depends(require_context)):
    """Rescan ONE colony from ESI — the per-card 'rescan this planet' button, so checking progress
    on a single reseat/move doesn't force a full-account scan. Skips skills/alliance refresh (nothing
    to do with one colony) and force-fetches (bypasses the cache-skip)."""
    con = get_connection()
    try:
        ok = con.execute("SELECT 1 FROM pp_characters WHERE character_id=? AND context_id=?",
                         (character_id, context_id)).fetchone()
    finally:
        con.close()
    if not ok:
        raise HTTPException(status_code=403, detail="Character not in your context")
    token = _get_valid_token(character_id)
    if not token:
        raise HTTPException(status_code=400, detail="No valid token for character")
    scan = _fetch_planets(character_id, token, only_planet_id=planet_id)
    _clear_scan_failure(character_id, scan)
    cache_invalidate(charlist_key(context_id))
    return {"ok": True, "planets_fetched": scan["fetched"], "planets_skipped_cached": scan["skipped"]}
