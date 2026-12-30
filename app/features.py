"""Feature flags: gate features behind an admin-controlled on/off switch.

We have no separate staging environment, so new (or risky) features ship to production
hidden from the public and visible only to admins. An admin flips a flag from the Admin tab
to roll a feature out to everyone. The flag state lives in `pp_features`; the set of known
features is the code-defined `FEATURE_REGISTRY` (a feature missing from the registry can't be
toggled). Admins always see every feature regardless of its flag (so they can preview); the
public sees a feature only when its flag is enabled. Mirrors the auth/table pattern in admin.py.
"""
from datetime import datetime, timezone

from fastapi import APIRouter, Cookie, Depends, HTTPException
from pydantic import BaseModel

from app.sde import get_connection, ensure_once, add_columns
from app.esi import require_admin, admin_and_tester_status

router = APIRouter()

# key, label, one-line description, and the default public-visibility state. New/experimental
# features default False (admin-only until rolled out); already-shipped features default True
# (visible now, but retrofitted with a flag so an admin can pull them if they misbehave).
# `group` clusters related features in the Admin UI (collapsible sections — see admin.js
# loadAdminFeatures) so the list stays scannable as it grows; pick the app area the feature's
# `description` names first (most descriptions already lead with "On the X tab:" / "On X:").
# GROUP_ORDER below controls display order; a group missing from it sorts last.
#
# **A flag is a ROLLOUT control, and it should be retired once the rollout is over.** 18 of these
# were removed on 2026-08-12: every one had been `public` since June or July, which means the flag
# had stopped deciding anything and was only a permanent conditional in the code plus a line in a
# list nobody could scan any more. Retiring one means deleting its entry here and its
# `feature_enabled`/`_featureActive` call sites, so the behaviour is simply how the app works.
#
# What that costs, stated plainly: the retrofitted kill switch goes with it. That was the argument
# for adding a flag to an already-shipped feature, and it is a real one — but a switch nobody has
# touched in two months is not insurance, it is a conditional you have to reason about every time
# you read the code around it. Retire when the answer to "would we ever turn this off again?" is no.
FEATURE_REGISTRY = [
    {"key": "pi_usage_stats", "label": "PI flow usage statistics", "group": "Dashboard",
     "description": "Count wizard progress, saved plans, existing-setup imports and manual colony "
                    "rescans in the app database. Public enables collection for logged-in accounts; "
                    "only admins see 7/30-day action and distinct-account totals. Daily data is kept "
                    "for 90 days and removed on account deletion. Respects DNT/GPC.",
     "default": False},
    {"key": "page_profiling", "label": "Private page profiling", "group": "Dashboard",
     "description": "Record numeric request/DB/cache timings and cookie-free initial browser loads "
                    "in the private log store; export aggregate database/Redis metrics. "
                    "Also collect anonymous background/ESI outcomes and aggregate job/character health. "
                    "Public enables collection. No SQL text, keys, URLs or visitor identifiers.",
     "default": False},
    {"key": "referral_stats", "label": "Referral statistics", "group": "Dashboard",
     "description": "Collect cookie-free page-arrival sources in the local log store and show "
                    "7/30-day counts in Admin → System stats. Public enables collection; "
                    "the report always requires a site admin. No IPs, full URLs, or search terms.",
     "default": False},
    # Restored 2026-08-15 after being retired in `d916c92` on the stated premise that it had been
    # "public since June". It had NOT — it was on the admin rung, and retiring it published the tab,
    # and with it the "Clear all" button that wipes the shared planet database. Production lost all
    # 5,302 planets within hours; restored from the 08-12 dump.
    #
    # Two lessons, both worth more than the flag: a flag's rung is a fact about PRODUCTION, so read
    # the live `pp_features` row before retiring one — the registry default says nothing about where
    # it actually sits. And a gate is not access control: the delete behind this tab is now
    # `require_admin` in its own right (`clear_planets`), so removing this flag again cannot repeat
    # the incident.
    {"key": "planet_db", "label": "Planet DB tab", "group": "Planet DB",
     "description": "Show the Planet DB tab — the shared planet density database the planner uses; "
                    "also lets users submit and browse planet data. The tab carries destructive "
                    "controls that are separately admin-gated.",
     "default": False},
    {"key": "planet_db_copy", "label": "Copy current view", "group": "Planet DB",
     "description": "Search for multiple constellations by name and copy all matching planets "
                    "in table order for sharing in a spreadsheet.",
     "default": False},
    {"key": "planet_submission_reviews", "label": "Planet submission review alerts", "group": "Planet DB",
     "description": "Show a dismissible alert on every page when your Planet DB contribution "
                    "is approved or rejected. Results remain available until acknowledged, "
                    "including reviews completed while you were offline.",
     "default": False},
    {"key": "factory_layout", "label": "Factory Layout tab", "group": "Planner",
     "description": "Show the Factory Layout tab — generates importable EVE PI templates for any "
                    "P1–P4 product.",
     "default": False},
    {"key": "refill_deadline", "label": "Refill to a deadline", "group": "Planner",
     "description": "On PI Planner → Refill a plan: a \"Run dry at…\" mode that sizes each factory's "
                    "P1 drop to a time you pick (local, shown alongside EVE time) instead of filling "
                    "the pads, so the next login lands on your schedule.",
     "default": False},
    {"key": "colony_history", "label": "Colony history", "group": "Setup Analysis",
     "description": "Open a deployed colony's past extraction and estimated production from its "
                    "planet row. Colony observations are collected on existing ESI scans and kept for 365 days.",
     "default": False},
    {"key": "redeploy_proximity", "label": "Overlapping extraction ranges", "group": "Setup Analysis",
     "description": "On Setup Analysis: flag when two colonies on the same planet have overlapping "
                    "reachable extraction areas for the same P0 — they compete for the same hotspots "
                    "and reseating can't escape it, so it suggests redeploying one command centre to "
                    "a clear area. Overlap % cutoff is set in Settings → General. Needs a rescan to "
                    "capture extractor positions.",
     "default": False},
    {"key": "reaction_orders", "label": "Reactions: customer orders", "group": "Reactions",
     "description": "On the Reactions tab: track a fixed-unit order for another player — runs "
                    "needed for the whole chain, materials to import, a cost breakdown (no "
                    "markup applied — you decide what to charge), and a rough time estimate. "
                    "Committing to an order occupies real reaction slots the same way the "
                    "suggestion/manual-assign flow does.",
     "default": False},
    {"key": "local_market", "label": "Reactions: local / alliance market pricing", "group": "Reactions",
     "description": "On the Reactions tab: follow one or more markets (a player structure market "
                    "and/or a public region market) in a priority order and price reactions "
                    "against them, falling back to Jita for anything not listed locally. Adds a "
                    "market & freight setup card and a per-line price-source badge.",
     "default": False},
    {"key": "local_sell_hint", "label": "Reactions: local buy-order sell hint", "group": "Reactions",
     "description": "In the 'reactions completed' alert: if one of your followed local/alliance "
                    "markets has a buy order that beats hauling the output to Jita (after jump-freight "
                    "cost), tell you how much you can sell there and the ISK you'd gain. Read-only — "
                    "no auto-sell. Requires local / alliance market pricing to be set up.",
     "default": False},
    {"key": "industry", "label": "Industry / manufacturing planner", "group": "Industry",
     "description": "Adds an Industry tab: pick a buildable (module up to a capital) and a "
                    "quantity, and it decides build-vs-buy for every component, prices a shopping "
                    "list against your followed markets (local → Jita), and reports what it costs "
                    "and how long it takes. Spans manufacturing AND reactions for deep builds. "
                    "Admin-preview while it's built out.",
     "default": False},
    {"key": "required_skills", "label": "Industry: required skills to build", "group": "Industry",
     "description": "On the Industry plan: which skills the account is MISSING to actually install "
                    "every job in the build tree, and which character comes closest. Needs the "
                    "SDE blueprint_skills table and per-character full skill lists — both only "
                    "populated while this is on, so turning it off costs nothing.",
     "default": False},
    {"key": "industry_share", "label": "Industry: customer build-status links", "group": "Industry",
     "description": "Share a queued build with the person who ordered it: a login-free link showing "
                    "what's being built, which stage it's on, a progress bar and an ETA. Deliberately "
                    "carries no character names, systems or ISK — only the build's own progress. "
                    "Revocable at any time.",
     "default": False},
    {"key": "industry_manual_done", "label": "Industry: mark jobs running or done by hand",
     "group": "Industry",
     "description": "Click a build step to move it on: not started → running → done → back again, "
                    "for work the app can't see — a job run on a character that isn't connected, "
                    "or a component acquired by trade instead of built. Counts as progress and "
                    "never overrides what we can measure; never writes to the earnings ledger, so "
                    "it can't inflate your turnover.",
     "default": False},
    {"key": "industry_blacklist", "label": "Industry: always-buy list", "group": "Industry",
     "description": "Items you never build, however the make-or-buy math comes out. Kept per "
                    "account and applied to every plan; an individual order set to build one of "
                    "them anyway still does.",
     "default": False},
    {"key": "industry_corp_assets", "label": "Industry: corp hangars over ESI", "group": "Industry",
     "description": "Read corp hangars and containers directly instead of pasting them, for "
                    "characters with the Director role — EVE allows nothing weaker. They become "
                    "ordinary opt-in stock sources. Everyone else keeps the paste, which needs no "
                    "role at all.",
     "default": False},
    {"key": "industry_sourcing", "label": "Industry: material sourcing per build", "group": "Industry",
     "description": "Per order: which materials are already gathered and which are still to buy. "
                    "Point an order at the container you're hauling into and it keeps itself up to "
                    "date from your assets; anything we can't see can be ticked off by hand.",
     "default": False},
    {"key": "industry_rig_routing", "label": "Industry: rigs per structure, jobs per rig",
     "group": "Industry",
     "description": "Say what each structure's rigs are FOR (capital ships, advanced components, "
                    "ammunition, …) and the planner picks the right structure per job: only jobs a "
                    "rig actually covers get its ME/TE, and each job's fee follows the system it "
                    "lands in. Or pin a family — capital ships, advanced components — to one "
                    "structure and every job in it is installed there whatever the scoring says. "
                    "The plan names the structure per step. A structure with no families set still "
                    "covers everything.",
     # Starts with the testers, alongside every other Industry feature — this was asked for by the
     # builders using the tab, so admin-only would be a rung nobody needed.
     "default": False, "state": "testers"},
    {"key": "industry_plan_sources", "label": "Industry: each build owns its containers",
     "group": "Industry",
     "description": "Per order: bind SEVERAL containers to a build (grouped by station and system), "
                    "save a reusable named set, and count only those boxes as that build's stock — "
                    "sharing a container between builds becomes a deliberate pick rather than a "
                    "side effect of binding it. Orders queued before this keep using the "
                    "account-wide tick list until you edit them.",
     "default": False, "state": "testers"},
    {"key": "reactions_assign_guard", "label": "Reactions: assigning twice doesn't book it twice",
     "group": "Reactions",
     "description": "Re-assigning the same product to the same character REPLACES that plan entry "
                    "instead of adding a second copy of it, and an assignment that would need more "
                    "reaction slots than the character has is refused rather than silently booked. "
                    "Chain tiers run one after another, so a deep chain is still allowed — only "
                    "jobs that would run at the same moment count against the slots.",
     "default": False, "state": "testers"},
    {"key": "industry_install_skill_aware", "label": "Industry: don't tell you to start a job you can't",
     "group": "Industry",
     "description": "The start-now checklist names a character with a free slot — now ranked by "
                    "who can actually install that job, the same way the schedule below it is. "
                    "Before this the two could disagree: the checklist would say 'start it on X' "
                    "above a plan already marking that job blocked for X.",
     "default": False, "state": "testers"},
    {"key": "industry_placeholder_slots", "label": "Industry: placeholder characters carry job slots",
     "group": "Industry",
     "description": "Placeholder characters can declare how many manufacturing and reaction job "
                    "slots they have, and those slots count toward the Industry planner's pool — "
                    "so an alt army can be planned for without connecting every alt over ESI. "
                    "Own flag because it ADDS capacity to accounts that already use placeholders "
                    "for PI, which changes every plan they run.",
     "default": False},
    {"key": "industry_default_build_system", "label": "Industry: assume a build system when none is set",
     "group": "Industry",
     "description": "Job installation fees include the system cost index, which is 76% of the fee "
                    "in Jita — but it only counts once a build system is configured, and almost "
                    "nobody has. This falls back to the system of a structure you build in, or to "
                    "Jita as a labelled reference when we know nothing, so quotes stop being light "
                    "by that share. The plan always says which it used.",
     "default": False, "state": "testers"},
    {"key": "industry_group_structures", "label": "Industry: build in your group's structures",
     "group": "Industry",
     "description": "Structures shared to your alliance group are available to every member as "
                    "build facilities, so one person describes a building — its hull, rigs, system "
                    "and tax — and nobody else has to add it again. Your own row always wins for a "
                    "structure you have described yourself.",
     "default": False, "state": "testers"},
    {"key": "industry_manual_structures", "label": "Industry: describe a build structure by hand",
     "group": "Industry",
     "description": "Add a structure you build in by typing its name and picking its hull and "
                    "system — no connected character and no structure-search scopes needed. Its "
                    "security (and so its rig bonuses) comes from the system you pick. It can be "
                    "built in like any other structure, but never priced from: reading a "
                    "structure's market needs ESI and a real structure id.",
     "default": False, "state": "testers"},
    {"key": "industry_per_order_plans", "label": "Industry: plan each order on its own",
     "group": "Industry",
     "description": "Plan every queued order separately instead of aggregating the queue into one "
                    "shared batch. A job outputs to exactly ONE container, so a batch shared "
                    "between two builds has nowhere to deliver — this is what lets a builder run a "
                    "container per customer. It costs real ISK: shared components are built once "
                    "per order and blueprint copies bought per order. Compare both plans on the "
                    "real queue before switching.",
     "default": False, "state": "testers"},
    {"key": "industry_job_length_policy", "label": "Industry: cap how long one reaction job runs",
     "group": "Industry",
     "description": "Say the longest a single REACTION job may run (in days) and the planner splits a "
                    "big batch across more of your reaction slots instead of parking 5,000 runs in "
                    "one slot for weeks. A ceiling only ever makes jobs shorter — a consumer's "
                    "deadline still wins, and it can never invent slots or formulas, so where the "
                    "concurrency isn't there the plan honours what it can and says so. Manufacturing "
                    "is untouched: splitting a manufacturing batch spends blueprint COPIES, which "
                    "cost ISK, while a reaction formula is durable and reused.",
     # Testers, like every other Industry feature — the ceiling came from a builder using the tab.
     "default": False, "state": "testers"},
    {"key": "industry_reaction_policy", "label": "Industry: which reactions a build runs",
     "group": "Industry",
     "description": "Say once that this account's builds don't run reactions — or don't run certain "
                    "families of them (composites & intermediates, hybrid polymers, biochemicals) — "
                    "instead of blacklisting every output by hand. Those outputs are bought, their "
                    "sub-steps disappear, and the plan says what buying them instead added to the "
                    "cost. A single order can still be set to make its own.",
     # Testers, like every other Industry feature — this came from the builders using the tab.
     "default": False, "state": "testers"},
    {"key": "industry_reaction_handoff", "label": "Industry: reserve ready reaction work",
     "group": "Industry",
     "description": "When a Manufacturing stage reaches reaction work, create one linked reaction "
                    "order and let Reactions allocate formulas, cadence and character slots. Later "
                    "waves stay scheduled until ready; slot shortages remain visible and retry.",
     "default": False, "state": "testers"},
    {"key": "industry_build_setup", "label": "Industry: one place for build settings",
     "group": "Industry",
     "description": "Collects every rule that shapes a build — facility, build threshold, reactions, "
                    "never-build list, job length, build pins, stock sources — into a single Build "
                    "setup dialog, instead of eight strips scattered down the plan card that don't "
                    "read as settings. The same dialog edits an order's overrides, showing which "
                    "values it inherits and which this build changed. The strips stay as read-only "
                    "summaries of what is in force, each linking into the section that set it.",
     # Testers, like every other Industry feature. Storage is untouched: this is a surface over the
     # stores that already own each field, not a new settings table (see TODO 18 Half A).
     "default": False, "state": "testers"},
    {"key": "industry_manual_blueprints", "label": "Industry: declare a blueprint or formula by hand",
     "group": "Industry",
     "description": "Type in the blueprints and reaction formulas you own — product, ME, TE, runs "
                    "(blank = an original) and how many — for the prints ESI cannot see. The "
                    "blueprint endpoint is PERSONAL-only, so a builder whose prints live in a corp "
                    "hangar was planned at ME 0 / TE 0 and every material and duration figure was "
                    "wrong. A declaration replaces what ESI read for that product (never adds to "
                    "it, which would double-count), is reported as \"declared\" rather than "
                    "measured, and can say whether to spend the original or the copies.",
     "default": False, "state": "testers"},
    {"key": "industry_formulas_from_stock", "label": "Industry: count formulas in your hangars",
     "group": "Industry",
     "description": "Count reaction formulas found in your enabled stock sources (corp hangars, "
                    "containers, pasted hangars) — and the formulas your own industry jobs were "
                    "installed on — toward how many reactions of a product can run at once. ESI "
                    "only reports PERSONAL blueprints, so formulas kept in a corp container were "
                    "invisible and the plan scheduled parallel jobs off a formula you own one of. "
                    "A pasted hangar wins for the formulas it names. Concurrency only — neither an "
                    "asset row nor a job states ME, TE or runs.",
     "default": False},
    {"key": "industry_sourced_counts",
     "label": "Industry: what you've marked as sourced counts as stock",
     "group": "Industry",
     "description": "On the Industry build page: material you have ticked or pasted as already "
                    "sourced for an order stops appearing on the shopping list. Until now those "
                    "notes were only a checklist for you — the plan never read them, so anything "
                    "you were holding outside a bound container was still listed as something to "
                    "buy. A note and a bound box are two answers to the same question, so the "
                    "higher one wins rather than both being counted.",
     "default": False},
    {"key": "alert_rescan_backoff", "label": "Alerts: nag less each time",
     "group": "Notifications",
     "description": "Back off repeated colony alerts other than expired extractions, which always "
                    "use daily-to-weekly reminders for the same program. Every colony alert "
                    "is always re-read before sending; this flag controls the additional policy "
                    "that each repeat of an alert you have not acted on waits twice as long as "
                    "the last, up to twice a day, instead "
                    "of every two hours forever. The FIRST alert is never delayed by either. A "
                    "colony we could not check — a dead token, an ESI failure, or more colonies "
                    "due at once than one tick will read — is held back rather than reported off "
                    "stale data, so a character with a dead token goes quiet until it is "
                    "re-authorised on the characters page.",
     "default": False},
    {"key": "alert_rescan_reactions", "label": "Alerts: check reaction jobs before nagging too",
     "group": "Notifications",
     "description": "Extends the check-before-nagging rule above to the three reaction alerts, "
                    "which are about your industry jobs rather than a colony and so were left out "
                    "of the first cut. Before one is sent, that character's job list is re-read "
                    "from ESI — so collecting a finished reaction in game silences the alert "
                    "without you opening the Reactions tab and hitting Refresh. One job-list read "
                    "per character rather than one per alert, and skipped entirely inside ESI's "
                    "own five-minute cache window. A character that never granted the "
                    "industry-jobs scope cannot be checked at all, and keeps its alerts exactly "
                    "as they are today rather than losing them.",
     "default": False},
    {"key": "reactions_formula_cap", "label": "Reactions: a formula is one reaction at a time",
     "group": "Reactions",
     "description": "On Reactions: cap how many jobs of a product the wizard and customer orders "
                    "plan side by side at the number of formulas you actually hold — a formula is "
                    "locked into the reactor while a job runs on it, so ten free slots and one "
                    "Ferrofluid formula is one job, not ten. Chain tiers are unaffected (they run "
                    "in sequence), and a formula we have no evidence about is never capped.",
     "default": False},
    {"key": "reactions_tidy_runs", "label": "Reactions: round intermediate runs to tidy numbers",
     "group": "Reactions",
     "description": "Round the run count of an INTERMEDIATE reaction up to a number you can type "
                    "without checking — 79 stays 80, 41 becomes 45, 213 becomes 225 — instead of "
                    "making you read an exact figure for every job. Never more than 15% over what "
                    "the chain needs, never applied to the end product (its runs are what the "
                    "cost and profit were computed from), and never rounded down, which would "
                    "leave the next stage short. The extra output is stock, and gets spent by "
                    "your next plan.",
     "default": False},
    {"key": "reactions_use_stock", "label": "Reactions: skip stages you already have the materials for",
     "group": "Reactions",
     "description": "Count intermediates sitting in your enabled stock sources against a chain: "
                    "hold enough of a sub-reaction's output and that stage is shortened or dropped "
                    "outright, along with everything below it, instead of being reacted from goo "
                    "you already spent. What the stock covered is always named, so a stage never "
                    "just disappears. Within one plan a unit is spent once; across two separate "
                    "plans there is no reservation, so the same units can be promised twice.",
     "default": False},
    {"key": "reactions_parallel_stages", "label": "Reactions: don't idle reactors waiting on a stage",
     "group": "Reactions",
     "description": "A chain's stages run one after another, so they reuse the same reactor "
                    "instead of each holding one — free slots now show what you can really start, "
                    "not one fewer for every stage queued behind it. Whatever is still idle once "
                    "the wizard has placed everything is spent splitting the slowest step across "
                    "more jobs, so it finishes sooner. Never changes what gets suggested, what it "
                    "costs or what it earns — only how many reactors do the same work.",
     "default": False},
    {"key": "reactions_level_runs", "label": "Reactions: one run count per product, everywhere",
     "group": "Reactions",
     "description": "Every job of a product carries the SAME run count on every character, instead "
                    "of 125 runs on one and 90 and 75 on the others because three plans sized it "
                    "separately. The work is re-split into as many jobs as that one number needs, "
                    "so a stage also finishes in one go and usually in fewer reactors. A product "
                    "is pooled across your characters — the account's requirement, made wherever "
                    "there are reactors free, which assumes you keep the output somewhere every "
                    "character can reach it. Set the job length on the Reactions card to decide "
                    "how long a batch runs; the surplus from rounding up is stock.",
     "default": False},
    {"key": "reactions_cadence", "label": "Reactions: plan around your own login rhythm",
     "group": "Reactions",
     "description": "Say how often you come back — 'nothing longer than N days' — and the plan is "
                    "built around it: no reaction job is planned longer than that window, a stage "
                    "lands in one go, and the wizard's 'Run on a...' picks up the same number "
                    "instead of asking you twice in different units. Reactions owns this now; it "
                    "used to be reachable only through a Manufacturing setting, so a reactions-only "
                    "account could not set the one thing the whole plan is shaped around. It is the "
                    "SAME stored value the Industry scheduler reads (Build rules → 'Longest "
                    "reaction job'), written from either side — one number, never two.",
     "default": False},
    {"key": "stock_reservations", "label": "Stock: don't promise the same units to two plans",
     "group": "Industry",
     "description": "What is in your hangar is not the same as what is FREE. Materials already "
                    "assigned to a reactor — a job waiting to be installed — were still counted as "
                    "spendable by the next plan and by the other tab, so two plans could each "
                    "promise the same goo and the second one silently came up short. With this on, "
                    "work that is assigned but not yet installed holds its inputs, and both "
                    "Manufacturing and Reactions net them off the same pool. A job that is actually "
                    "running claims nothing: its materials have already left the container, so the "
                    "next asset scan reports that on its own. Derived from the assignments "
                    "themselves rather than a stored ledger, so it cannot drift out of step with "
                    "the work it describes.",
     "default": False},
    {"key": "config_export_import", "label": "Settings: export and import your configuration",
     "group": "Industry",
     "description": "In Settings → Backup & transfer: download your whole build configuration as one "
                    "JSON file — structures and their rigs, build rules, freight rates and tax, "
                    "component overrules, stock sources, placeholder slots — and load one back. "
                    "Meant for moving to another account, keeping a backup before a big change, and "
                    "handing a working setup to somebody starting out. An import always previews "
                    "what it would change before it writes, and validates the whole file first, so a "
                    "bad file changes nothing rather than half-applying. The file identifies you: it "
                    "carries your structures' names and locations and your placeholder characters' "
                    "names, and the download says so.",
     "default": False},
    {"key": "reactions_default_system", "label": "Reactions: work out where jobs are installed when no system is set",
     "group": "Reactions",
     "description": "Job install fees used to be left out of every estimate unless you typed a "
                    "reaction system in by hand, and the app reported the hole in a settings note "
                    "rather than filling it. That was survivable while 'cost' meant the shopping "
                    "list; it stopped being so once profit was netted against the full cost, "
                    "because a missing fee reads as profit you do not have. With this on, the fee "
                    "is quoted against a structure you have already told us you BUILD in (with "
                    "that building's own tax), or against Jita as a clearly-labelled floor when we "
                    "know nothing — and the card always says which of the three it used, so an "
                    "inference never reads as something you stated. Typing a system in still wins. "
                    "It uses the same resolver the Industry planner does, so the two can never "
                    "quote one job at two different fees.",
     "default": False},
    {"key": "reactions_ease_cost", "label": "Reactions: say what an easy plan costs, and how to get it back",
     "group": "Reactions",
     "description": "The plan spends real ISK to save you clicks — it rounds run counts up so a "
                    "stage lands in one go and reads as one number, and the surplus comes straight "
                    "off the margin. This says how much, in ISK, and what dropping to per-product "
                    "run counts would recover, against the jobs and logins the shared count saved. "
                    "A number with a remedy attached, not a nag: the under-production warning is "
                    "still the only thing that shouts, and spare goo is still stock.",
     "default": False},
    {"key": "reactions_stage_pipeline", "label": "Reactions: stages drawn as a pipeline, like builds",
     "group": "Reactions",
     "description": "The 'to install' list becomes the same pipeline the Industry tab draws for a "
                    "build: columns are the stages, rows are your characters, and each cell is what "
                    "that character installs at that stage — so a stage looks and reads the same "
                    "wherever you meet it. Nothing about the plan changes, only how it is drawn: "
                    "the same jobs, run counts and stage order as the table it replaces, with the "
                    "stages you cannot start yet marked as waiting on the one below.",
     "default": False, "state": "testers"},
    {"key": "reactions_manual_done", "label": "Reactions: mark a reaction installed or done by hand",
     "group": "Reactions",
     "description": "The same three states an Industry build step has, on your reaction plan: "
                    "click a step to say you have installed it, again when it has finished, and "
                    "once more to take it back. For when ESI cannot tell us — the job cache is up "
                    "to five minutes stale, a job installed under a different product than planned "
                    "matches nothing, and a stage reacted before this tool saw it has no job to "
                    "read — so the page stops saying 'after stage 1 finishes' about a stage that "
                    "finished an hour ago. A mark only ever brings a stage forward: it can never "
                    "hide a job ESI can actually see, and it is never counted as ISK earned.",
     "default": False, "state": "testers"},
    {"key": "reactions_missing_formulas", "label": "Reactions: formulas you need to acquire",
     "group": "Reactions",
     "description": "Once you have PASTED your industry window, a formula you never declared is "
                    "one you don't own — so the wizard, a manual assign and a customer order say "
                    "which formulas a plan needs that you'd have to buy first, instead of quietly "
                    "planning a sub-reaction you can't install. Reported with a contract price, "
                    "never added to any shopping list or cost. Without a paste nothing changes: "
                    "absence stays 'unknown' and unknown never refuses work.",
     "default": False},
]
GROUP_ORDER = ["Dashboard", "Setup Analysis", "Planner", "Planet DB", "Characters",
               "Notifications & Alerts", "Reactions", "Industry"]
_DEFAULTS = {f["key"]: f for f in FEATURE_REGISTRY}
VALID_STATES = {"hidden", "admin", "testers", "public"}


def _default_state(f: dict) -> str:
    """The rung a feature starts on when its row is first created.

    `default: True/False` is the old two-state shorthand (public / admin-only). A feature may
    instead name its starting rung explicitly with `"state"` — which is how something ships
    straight to the testers who asked for it, rather than landing on `admin` and needing a manual
    flip that only takes effect on whichever environment someone remembered to click.
    """
    state = f.get("state")
    if state in VALID_STATES:
        return state
    return "public" if f.get("default") else "admin"


@ensure_once
def ensure_features_table():
    con = get_connection()
    con.execute(
        """CREATE TABLE IF NOT EXISTS pp_features (
               key        TEXT PRIMARY KEY,
               enabled    INTEGER NOT NULL DEFAULT 0,
               updated_at TEXT
           )"""
    )
    con.commit()
    # Add state column and migrate from boolean enabled if needed
    add_columns(con, "pp_features", "state TEXT")
    con.execute(
        "UPDATE pp_features SET state = CASE WHEN enabled=1 THEN 'public' ELSE 'admin' END "
        "WHERE state IS NULL"
    )
    existing = {r["key"] for r in con.execute("SELECT key FROM pp_features")}
    now = datetime.now(timezone.utc).isoformat()
    for f in FEATURE_REGISTRY:
        if f["key"] not in existing:
            con.execute(
                "INSERT INTO pp_features (key, enabled, state, updated_at) VALUES (?,?,?,?)",
                (f["key"], 1 if f["default"] else 0, _default_state(f), now),
            )
    con.commit()
    con.close()


def _state_of(key: str) -> str:
    """The feature's current rung on the rollout ladder."""
    ensure_features_table()
    con = get_connection()
    row = con.execute("SELECT state FROM pp_features WHERE key=?", (key,)).fetchone()
    con.close()
    if row is not None:
        return row["state"] or "admin"
    return _default_state(_DEFAULTS.get(key, {"default": False}))


def feature_enabled(key: str) -> bool:
    """Is this feature public-visible? (For backend gating — ignores admin/tester roles.)

    Use `feature_enabled_for(key, context_id)` instead wherever the caller knows whose request it
    is: this one answers only "is it public", so a feature parked on `admin` or `testers` reads as
    OFF for everybody, including the admins and testers the rung exists to serve.
    """
    return _state_of(key) == "public"


def feature_enabled_for(key: str, context_id: int | None) -> bool:
    """Backend gate that respects the whole rollout ladder for a KNOWN caller.

    `feature_enabled()` alone made the ladder frontend-only: the Admin tab would show a feature
    rolled out to testers while every server-side gate behind it still answered "off", so the
    feature appeared enabled and did nothing. Anything gated in the backend must ask this instead,
    or its rung on the ladder is decoration.

    hidden → nobody. admin → admins. testers → admins and testers. public → everyone.
    """
    state = _state_of(key)
    if state == "public":
        return True
    if state == "hidden" or not context_id:
        return False
    from app.esi import admin_and_tester_status_for_context
    is_admin, is_tester = admin_and_tester_status_for_context(context_id)
    return is_admin if state == "admin" else (is_admin or is_tester)


@router.get("/api/features")
def list_features(pp_session: str = Cookie(default=None)):
    """Public. Returns every registered feature with its state, plus caller's admin/tester role."""
    ensure_features_table()
    con = get_connection()
    db_state = {r["key"]: r["state"] for r in con.execute("SELECT key, state FROM pp_features")}
    con.close()
    feats = [
        {"key": f["key"], "label": f["label"], "description": f["description"],
         "group": f.get("group") or "Other",
         "state": db_state.get(f["key"]) or _default_state(f)}
        for f in FEATURE_REGISTRY
    ]
    from app.main import GIT_COMMIT
    _admin, _tester = admin_and_tester_status(pp_session)
    return {"features": feats, "group_order": GROUP_ORDER, "is_admin": _admin, "is_tester": _tester,
            "git_commit": GIT_COMMIT}


class FeatureStateUpdate(BaseModel):
    state: str


def _keys_in_group(group: str) -> list[str]:
    """Every registry key filed under `group`, in registry order. The group name is the one the
    registry states (`GROUP_ORDER` orders them); a feature with no `group` is filed under 'Other',
    matching what `/api/features` reports, so the Admin UI can send back exactly what it rendered."""
    return [f["key"] for f in FEATURE_REGISTRY if (f.get("group") or "Other") == group]


@router.post("/api/features/group/{group}")
def set_feature_group(group: str, req: FeatureStateUpdate, _: int = Depends(require_admin)):
    """Move a whole GROUP to one rung in a single call.

    Rolling a service out meant clicking through every flag it owns one at a time — 15 for
    Industry, 14 for Reactions — which is both tedious and the shape of mistake that leaves one
    flag behind on a rung nobody meant it to sit on. The write is per-key and identical to
    `set_feature`, so nothing about the ladder changes; only the number of requests does.

    Registered ABOVE `/api/features/{key}` for readability only — the paths differ in segment
    count, so they cannot collide. Returns the keys it moved, which is what the caller shows.
    """
    if req.state not in VALID_STATES:
        raise HTTPException(status_code=400, detail=f"Invalid state — must be one of: {', '.join(sorted(VALID_STATES))}")
    keys = _keys_in_group(group)
    if not keys:
        raise HTTPException(status_code=404, detail="Unknown feature group")
    ensure_features_table()
    now = datetime.now(timezone.utc).isoformat()
    con = get_connection()
    # try/finally, unlike its single-key neighbour below: this holds the connection across N
    # statements, so a raise partway through the loop would leak the pool slot for the life of the
    # process rather than for one statement.
    try:
        for key in keys:
            con.execute(
                "INSERT INTO pp_features (key, enabled, state, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET enabled=excluded.enabled, state=excluded.state, updated_at=excluded.updated_at",
                (key, 1 if req.state == "public" else 0, req.state, now),
            )
        con.commit()
    finally:
        con.close()
    return {"ok": True, "group": group, "state": req.state, "keys": keys, "count": len(keys)}


@router.post("/api/features/{key}")
def set_feature(key: str, req: FeatureStateUpdate, _: int = Depends(require_admin)):
    if key not in _DEFAULTS:
        raise HTTPException(status_code=404, detail="Unknown feature")
    if req.state not in VALID_STATES:
        raise HTTPException(status_code=400, detail=f"Invalid state — must be one of: {', '.join(sorted(VALID_STATES))}")
    ensure_features_table()
    con = get_connection()
    con.execute(
        "INSERT INTO pp_features (key, enabled, state, updated_at) VALUES (?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET enabled=excluded.enabled, state=excluded.state, updated_at=excluded.updated_at",
        (key, 1 if req.state == "public" else 0, req.state, datetime.now(timezone.utc).isoformat()),
    )
    con.commit()
    con.close()
    return {"ok": True, "key": key, "state": req.state}
