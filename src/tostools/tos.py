"""tos — CLI for TOS station-metadata QC + write workflows.

Subcommand surface only; the legacy flat-arg form (Tryggvi original)
was removed in v0.7. XML / SC3 / FDSN export has been retired.
"""

import argparse
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .exceptions import TOSConnectionError
from .station_kind import domain_predicate, select_station

KNOWN_SUBCOMMANDS = {
    "owners",
    "device",
    "audit",
    "station",
    "location",
    "contact",
    "attribute",
    "fleet",
    "visit",
    "search",
}


def _owners_main(argv):
    """Handle `tos owners ...` subcommands."""
    from .api.tos_client import TOSClient
    from .owners import KNOWN_OWNERS, OwnersCache

    p = argparse.ArgumentParser(
        prog="tos owners",
        description="Manage the recognized TOS device-owner allow-list.",
    )
    sub = p.add_subparsers(dest="action", required=True)

    p_list = sub.add_parser("list", help="List recognized owner labels.")
    p_list.add_argument(
        "--refresh",
        action="store_true",
        help="Probe TOS to verify each owner is still in use; rewrites the cache.",
    )
    p_list.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_list.add_argument(
        "--cache-path",
        help="Override the cache file path (default: ~/.config/tostools/owners.yaml).",
    )
    p_list.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_list.add_argument("--port", type=int, default=443)

    args = p.parse_args(argv)

    if args.action != "list":
        p.error(f"unknown action: {args.action}")
        return 2

    cache_path = args.cache_path
    cache = OwnersCache(cache_path) if cache_path else OwnersCache()

    if args.refresh:
        scheme = "https" if args.port == 443 else "http"
        base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
        client = TOSClient(base_url=base_url)
        result = cache.refresh(client)
        owners = result.in_use
        missing = result.missing
    else:
        owners = cache.load()
        missing = []

    if args.json:
        import json as _json

        payload = {
            "owners": owners,
            "missing": missing,
            "cache_path": str(cache.cache_path),
            "seed": list(KNOWN_OWNERS),
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for o in owners:
            print(o)
        if missing:
            print(
                "\nMissing from TOS (not found via basic_search):",
                file=sys.stderr,
            )
            for o in missing:
                print(f"  - {o}", file=sys.stderr)
    return 0


def add_device_filter_arguments(parser, *, with_date: bool = True) -> None:
    """Add the standard device-filter argument set to a subparser.

    Reusable across `tos device list`, future `tos device search`, audit
    verbs that produce device tables, etc. Match semantics are documented
    on :func:`apply_device_filters`.

    Adds: ``--subtype``, ``--model``, ``--status``, ``--serial``. When
    ``with_date=True`` (default), also adds ``--date`` for point-in-time
    membership filtering — callers that have no time-bounded data
    (pure-attribute listings) can opt out.
    """
    parser.add_argument(
        "--subtype",
        help=(
            "Filter to a single TOS subtype (gnss_receiver, antenna, "
            "radome, monument, modem_gsm, sim_card, ...). Exact match."
        ),
    )
    parser.add_argument(
        "--model",
        help=(
            "Filter by device model — case-insensitive substring "
            "(e.g. 'NETR9' matches 'TRIMBLE NETR9')."
        ),
    )
    parser.add_argument(
        "--status",
        help=(
            "Filter by current status — exact match against the open "
            "status attribute value (e.g. virkt, bilað, óvirkt)."
        ),
    )
    parser.add_argument(
        "--serial",
        help="Filter by serial — substring match, case-sensitive.",
    )
    if with_date:
        parser.add_argument(
            "--date",
            help=(
                "Filter to devices present at the parent on this date "
                "(YYYY-MM-DD). Match rule: time_from <= date "
                "AND (time_to IS NULL OR time_to > date). For listing "
                "verbs that default to open-only joins, --date implicitly "
                "enables --all scanning."
            ),
        )


def add_attribute_filter_arguments(parser) -> None:
    """Add the standard attribute-filter argument set to a subparser.

    Reusable across `tos device show`, future fleet-wide attribute
    inspection verbs (`tos audit attribute-dates`, ...). Match semantics
    are documented on :func:`apply_attribute_filters`.

    Adds: ``--code`` (repeatable), ``--value``, ``--on-date``,
    ``--suspicious``.
    """
    parser.add_argument(
        "--code",
        action="append",
        dest="codes",
        help=(
            "Filter to one or more attribute codes (e.g. --code "
            "serial_number --code model). Repeatable; OR'd. Exact match."
        ),
    )
    parser.add_argument(
        "--value",
        help=(
            "Filter by attribute value — case-insensitive substring "
            "(e.g. '--value NETR9' matches 'TRIMBLE NETR9')."
        ),
    )
    parser.add_argument(
        "--on-date",
        dest="on_date",
        help=(
            "Filter to attribute periods active on this date "
            "(YYYY-MM-DD). Match rule: date_from <= date "
            "AND (date_to IS NULL OR date_to > date)."
        ),
    )
    parser.add_argument(
        "--suspicious",
        action="store_true",
        help=(
            "Filter to attribute periods opening on 2014-10-17 — the "
            "fleet-wide metadata-cleanup-artifact pattern (model / "
            "serial / etc. silently dated to the bulk-load date). See "
            "memory project_2014_10_17_metadata_cleanup_artifacts."
        ),
    )


def apply_attribute_filters(
    periods: List[Dict[str, Any]],
    args,
) -> List[Dict[str, Any]]:
    """Filter attribute-period rows by the standard CLI attribute-filter set.

    Reads ``args.codes`` (list), ``args.value``, ``args.on_date``,
    ``args.suspicious`` (any missing attribute is treated as "no
    constraint"). Filters are AND'd; preserves input order.

    Expected period shape: TOS attribute-value dict with ``code``,
    ``value``, ``date_from``, ``date_to`` (the rows from
    ``writer.get_attribute_values`` / ``client.get_entity_history``).

    Match semantics:
      - ``codes``: exact match against ``period['code']`` (any one of the
        listed codes — OR'd within the filter, AND'd with others)
      - ``value``: case-insensitive substring against
        ``str(period['value'])``
      - ``on_date``: period active on date —
        ``date_from <= date < date_to`` (or ``date_to`` is None). Same
        date-prefix lex compare as :func:`apply_device_filters`.
      - ``suspicious``: period's ``date_from[:10] == '2014-10-17'``
    """
    codes = getattr(args, "codes", None) or None
    value_needle = getattr(args, "value", None)
    on_date_raw = getattr(args, "on_date", None)
    on_date = on_date_raw[:10] if on_date_raw else None
    suspicious_only = bool(getattr(args, "suspicious", False))

    code_set = set(codes) if codes else None
    value_lower = value_needle.lower() if value_needle else None

    out: List[Dict[str, Any]] = []
    for p in periods:
        if code_set and p.get("code") not in code_set:
            continue
        if value_lower is not None:
            value = p.get("value")
            if value is None or value_lower not in str(value).lower():
                continue
        if on_date:
            df = (p.get("date_from") or "")[:10]
            dt_raw = p.get("date_to")
            dt = dt_raw[:10] if dt_raw else None
            if df and df > on_date:
                continue
            if dt is not None and dt <= on_date:
                continue
        if suspicious_only:
            if (p.get("date_from") or "")[:10] != _CLEANUP_ARTIFACT_DATE:
                continue
        out.append(p)
    return out


def apply_device_filters(
    rows: List[Dict[str, Any]],
    args,
) -> List[Dict[str, Any]]:
    """Filter enriched device rows by the standard CLI filter set.

    Reads ``args.subtype``, ``args.model``, ``args.status``, ``args.serial``,
    ``args.date`` (any missing attribute is treated as "no constraint").
    Filters are AND'd; preserves input order.

    Expected row shape: ``subtype``, ``model``, ``status``, ``serial``,
    ``time_from``, ``time_to`` (the row dicts emitted by
    :func:`_device_list_main` and similar producers).

    Match semantics:
      - ``subtype``: exact match against ``row['subtype']``
      - ``model``: case-insensitive substring against ``row['model']``
      - ``status``: exact match against ``row['status']``
      - ``serial``: case-sensitive substring against ``row['serial']``
      - ``date``: row's join straddles the date —
        ``row['time_from'] <= date < row['time_to']`` (or
        ``time_to`` is None). Date-only prefixes (YYYY-MM-DD) are
        compared lexicographically; TOS's full-datetime values compare
        correctly because year-first.
    """
    subtype = getattr(args, "subtype", None)
    model = getattr(args, "model", None)
    status = getattr(args, "status", None)
    serial = getattr(args, "serial", None)
    date_raw = getattr(args, "date", None)
    on_date = date_raw[:10] if date_raw else None

    out: List[Dict[str, Any]] = []
    for row in rows:
        if subtype and row.get("subtype") != subtype:
            continue
        if model and model.lower() not in (row.get("model") or "").lower():
            continue
        if status and row.get("status") != status:
            continue
        if serial and serial not in (row.get("serial") or ""):
            continue
        if on_date:
            tf = (row.get("time_from") or "")[:10]
            tt_raw = row.get("time_to")
            tt = tt_raw[:10] if tt_raw else None
            if tf and tf > on_date:
                continue
            if tt is not None and tt <= on_date:
                continue
        out.append(row)
    return out


#: Allowed maintenance-reason codes — match
#: :attr:`TOSWriter.MAINTENANCE_REASON_CODES` exactly so the read-side
#: filter and the (eventual) write-side validator stay in lock-step.
MAINTENANCE_REASON_CODES = frozenset(
    {"change", "repairs", "inspection", "improvements", "other"}
)

#: Display strings TOS uses on the list endpoint for each reason boolean.
#: The list endpoint flattens ``reason_change=true,reason_repairs=true``
#: into a single ``"reason"`` field with the Icelandic display strings
#: comma-joined ("Breyting, Viðgerð"). The detail endpoint returns the
#: raw booleans. ``apply_visit_filters`` uses this map to translate the
#: filter operator's English codes into the strings TOS actually emits.
#: ``change`` / ``repairs`` / ``improvements`` were empirically verified
#: against live data 2026-05-30; ``inspection`` / ``other`` are unused
#: in the GPS fleet today (best-guess translations — adjust if TOS
#: reveals them).
MAINTENANCE_REASON_DISPLAY = {
    "change": "Breyting",
    "repairs": "Viðgerð",
    "inspection": "Skoðun",
    "improvements": "Endurbætur",
    "other": "Annað",
}


def add_visit_filter_arguments(parser) -> None:
    """Add the standard vitjun-filter argument set to a subparser.

    Reusable across ``tos visit list``, future ``tos visit show``
    multi-match, and the visit-coverage audit. Match semantics are
    documented on :func:`apply_visit_filters`.

    Adds: ``--type {on_site,remote}``, ``--reason`` (repeatable),
    ``--since DATE``, ``--participants SUBSTR``, ``--open``,
    ``--completed`` (mutually exclusive).
    """
    parser.add_argument(
        "--type",
        dest="visit_type",
        choices=["on_site", "remote"],
        default=None,
        help=(
            "Filter to one visit type: on_site (Staðarvitjun) or remote (Fjarvitjun)."
        ),
    )
    parser.add_argument(
        "--reason",
        action="append",
        dest="reasons",
        choices=sorted(MAINTENANCE_REASON_CODES),
        help=(
            "Filter to one or more reason codes (e.g. --reason change "
            "--reason repairs). Repeatable; OR'd within the filter."
        ),
    )
    parser.add_argument(
        "--since",
        dest="since",
        default=None,
        help=(
            "Filter to visits with start_time >= this date (YYYY-MM-DD). "
            "Compared as a date-prefix lex compare against start_time."
        ),
    )
    parser.add_argument(
        "--participants",
        dest="participants",
        default=None,
        help=(
            "Filter by participants/participants_names — case-insensitive "
            "substring (e.g. '--participants bgo' matches "
            "'bgo@vedur.is' OR 'Benedikt Ófeigsson')."
        ),
    )
    status_group = parser.add_mutually_exclusive_group()
    status_group.add_argument(
        "--open",
        dest="open_only",
        action="store_true",
        help="Only visits with completed=False (long-running / unresolved).",
    )
    status_group.add_argument(
        "--completed",
        dest="completed_only",
        action="store_true",
        help="Only visits with completed=True (closed records).",
    )


def apply_visit_filters(
    rows: List[Dict[str, Any]],
    args,
) -> List[Dict[str, Any]]:
    """Filter vitjun rows by the standard CLI visit-filter set.

    Reads ``args.visit_type``, ``args.reasons`` (list), ``args.since``,
    ``args.participants``, ``args.open_only``, ``args.completed_only``
    (any missing attribute is treated as "no constraint"). Filters are
    AND'd; preserves input order.

    Expected row shape: TOS vitjun dict as returned by
    :meth:`TOSClient.list_maintenance_visits` —
    ``maintenance_type``, ``start_time``, ``reason`` (string with
    embedded codes; see below), ``participants`` /
    ``participants_names``, ``completed``.

    Match semantics:
      - ``visit_type``: exact match against ``row['maintenance_type']``
      - ``reasons``: TOS's list endpoint flattens the per-code
        booleans into a single ``reason`` field with Icelandic display
        strings ("Breyting, Viðgerð"). The filter translates the
        operator's English codes via :data:`MAINTENANCE_REASON_DISPLAY`
        and matches if any requested display string appears in the row
        (OR within the filter, AND against other filters).
      - ``since``: ``row['start_time'][:10] >= since[:10]`` (lex
        compare; YYYY-MM-DD ordering)
      - ``participants``: case-insensitive substring against
        ``participants_names`` OR ``participants`` (whichever has a
        value; participants_names is the human-resolved form)
      - ``open_only``: ``row['completed']`` is falsy
      - ``completed_only``: ``row['completed']`` is truthy
    """
    visit_type = getattr(args, "visit_type", None)
    reasons = getattr(args, "reasons", None) or None
    since_raw = getattr(args, "since", None)
    since = since_raw[:10] if since_raw else None
    participants_needle = getattr(args, "participants", None)
    open_only = bool(getattr(args, "open_only", False))
    completed_only = bool(getattr(args, "completed_only", False))

    # Translate operator codes → TOS display strings. Skip unknown
    # codes silently — argparse choices= already constrains input.
    reason_displays = (
        [
            MAINTENANCE_REASON_DISPLAY[c]
            for c in reasons
            if c in MAINTENANCE_REASON_DISPLAY
        ]
        if reasons
        else None
    )
    participants_lower = participants_needle.lower() if participants_needle else None

    out: List[Dict[str, Any]] = []
    for row in rows:
        if visit_type and row.get("maintenance_type") != visit_type:
            continue
        if reason_displays:
            raw = str(row.get("reason") or "")
            # Comma-joined display strings; match if any operator-
            # requested display appears as a substring of the field.
            if not any(d in raw for d in reason_displays):
                continue
        if since:
            start = (row.get("start_time") or "")[:10]
            if start and start < since:
                continue
            if not start:
                # Row with no start_time can't be filtered by --since;
                # exclude rather than silently keep it.
                continue
        if participants_lower is not None:
            names = str(row.get("participants_names") or "")
            emails = str(row.get("participants") or "")
            if (
                participants_lower not in names.lower()
                and participants_lower not in emails.lower()
            ):
                continue
        if open_only and row.get("completed"):
            continue
        if completed_only and not row.get("completed"):
            continue
        out.append(row)
    return out


def _select_gated_station(client, marker: str, entity_ids, predicate):
    """Fetch each candidate's history and let ``predicate`` pick one.

    ``basic_search`` hits carry no ``attributes``, so the predicate cannot
    judge them in place — one ``/history/entity/<id>/`` per candidate is the
    price of the gate, and it is paid **only** when a predicate is given.
    """
    resolved = []
    for eid in entity_ids:
        history = client.get_entity_history(int(eid))
        if history:
            history.setdefault("id_entity", int(eid))
            resolved.append(history)
    if not resolved:
        return None
    return select_station(marker, resolved, predicate)


#: `tos audit <kind>` verbs that resolve a STATION marker. Every other kind
#: either takes no station (`device`, `orphans`, `attribute-catalog`), is
#: fleet-wide (`fleet-gaps`, `duplicate-serials`, `fleet-sweep`), or replays
#: ids from a file (`apply`, `show`, `timeline`, `reconstruct-from-archive`,
#: `rinex-timeline`). `apply` in particular MUST stay ungated — the
#: gps-tos-corrections repo records 270 `tos audit apply` runs as operational
#: procedure and they replay entity ids directly.
_AUDIT_STATION_KINDS = frozenset(
    {
        "station",
        "attribute-dates",
        "version-chains",
        "missing-attributes",
        "visit-coverage",
        "contact-dates",
        "verify-from-rinex",
        "firmware-chain",
        "constellations",
        # Resolves --station LIVE and walks that entity's child joins; the
        # "replays ids from a file" grouping below does not cover it.
        "reconstruct-from-archive",
    }
)


def _gated_station_id(client, marker, predicate):
    """``(ok, id_entity)`` for ``marker`` under the station filter.

    ``ok=False`` means no GPS station carries the marker — the caller must
    NOT fall through to the verb, which would resolve the marker again,
    ungated, and reach the very entity the filter just excluded.

    Ungated (``predicate is None``) it is ``(True, None)``: no request, and
    the verb resolves the marker itself exactly as it always has.
    """
    if predicate is None:
        return True, None
    from .audit import _resolve_station_entity

    try:
        entity = _resolve_station_entity(
            client, name=marker, id_entity=None, predicate=predicate
        )
    except LookupError:
        # Narrow on purpose — exactly one call, so an unrelated LookupError
        # from elsewhere in the verb cannot be swallowed here.
        #
        # The resolver's own text is not reused: it ends in "Try --id
        # <id_entity> if the marker is non-standard", and `station
        # verify/triage` have no --id flag, so that hint would send an
        # operator after an option that does not exist.
        print(
            f"tos station: no GPS station with marker {marker!r}",
            file=sys.stderr,
        )
        return False, None
    return True, int(entity["id_entity"])


def _gate_audit_station(client, args, predicate) -> bool:
    """Pre-resolve `tos audit <kind> <STN>`'s marker and pin it on ``args``.

    Resolving ONCE here, rather than letting each audit resolve its own
    marker, is what makes the filter uniform across nine verbs — and it is
    also what keeps the diagnosis honest: the audit verbs catch
    ``LookupError`` and return 2, so a miss raised any deeper would be
    reported as "the audit failed" rather than as "there is no GPS station
    under that marker".

    Returns ``True`` to proceed. ``False`` means no GPS station carries the
    marker, and the caller must NOT fall through to the verb — the audit
    would resolve the marker again, ungated, and find the very entity the
    filter just excluded.

    No-ops (returning ``True``) when ``predicate`` is ``None`` (every ``tos``
    invocation), when the verb takes no station, or when the operator already
    named ``--id`` — an explicit id is naming an entity outright.
    """
    if predicate is None:
        return True
    if getattr(args, "kind", None) not in _AUDIT_STATION_KINDS:
        return True
    if getattr(args, "id_entity", None) is not None:
        return True
    marker = getattr(args, "name", None) or getattr(args, "station", None)
    if not isinstance(marker, str) or not marker:
        return True
    ok, eid = _gated_station_id(client, marker, predicate)
    if not ok:
        return False
    args.id_entity = eid
    return True


def _resolve_parent_id(
    client,
    *,
    station_marker: Optional[str] = None,
    location_name: Optional[str] = None,
    predicate=None,
) -> Optional[int]:
    """Resolve a parent entity id from a station marker or a location name.

    Read-only helper used by ``tos device list``. Uses
    :meth:`TOSClient.basic_search` directly (rather than the
    TOSWriter wrappers ``find_station_by_marker`` /
    ``find_location_by_name``) to keep the read CLI off the writer
    surface — same convention as ``tos device show``. See memory note
    ``project_tos_client_writer_read_duplication`` for the eventual
    consolidation plan.

    ``predicate`` (see :mod:`tostools.station_kind`) filters the marker's
    **candidates**; ``None`` — every ``tos`` caller — means no gate and the
    exact previous behaviour, request sequence included.

    Returns the parent's ``id_entity`` or ``None`` if no exact match.

    Raises:
        AmbiguousStation: only when ``predicate`` is given and the marker
            admits MORE than one candidate. Admitting none is not an error
            here — it is ``None``, the same answer an absent marker gives.
    """
    if station_marker:
        _candidate_ids: List[int] = []
        # Live station search first — /basic_search/'s fuzzy index mis-indexes
        # some markers (e.g. HELC, id 16095, marker 'helc' is absent from it),
        # mirroring the audit_station / find_station_by_marker migration.
        for hit in client.search_stations(station_marker):
            hit_marker = next(
                (
                    a.get("value")
                    for a in (hit.get("attributes") or [])
                    if a.get("code") == "marker" and a.get("date_to") is None
                ),
                None,
            )
            if (
                hit_marker
                and hit_marker.lower() == station_marker.lower()
                and hit.get("id_entity")
            ):
                if predicate is None:
                    return int(hit["id_entity"])
                _candidate_ids.append(int(hit["id_entity"]))

        needle = station_marker.lower()
        for hit in client.basic_search(needle):
            if hit.get("code") != "marker":
                continue
            if hit.get("distance") != 0:
                continue
            if (hit.get("value_varchar") or "").lower() != needle:
                continue
            if hit.get("type_lvl_two") != "stöð":
                continue
            entity_id = hit.get("id_entity") or hit.get("id_lvl_two")
            if entity_id:
                if predicate is None:
                    return int(entity_id)
                if int(entity_id) not in _candidate_ids:
                    _candidate_ids.append(int(entity_id))

        if predicate is None or not _candidate_ids:
            return None
        chosen = _select_gated_station(
            client, station_marker, _candidate_ids, predicate
        )
        return int(chosen["id_entity"]) if chosen else None
    if location_name:
        for hit in client.basic_search(location_name):
            if hit.get("code") != "name":
                continue
            if hit.get("distance") != 0:
                continue
            if hit.get("value_varchar") != location_name:
                continue
            entity_id = hit.get("id_entity") or hit.get("id_lvl_two")
            if entity_id:
                return int(entity_id)
        return None
    return None


def _device_list_main(args, *, predicate=None) -> int:
    """Handle ``tos device list`` — list devices joined to a parent.

    Resolves the parent entity from ``--station`` (marker) or
    ``--location`` (name), reads its ``children_connections``, and
    prints a table of currently-joined devices. Mirrors the TOS web UI's
    per-station device panel: ``id_entity, serial, model, subtype,
    status, since`` plus ``id_connection`` for use in subsequent ACTION
    lines.

    Defaults to **open** joins only (devices presently at the parent).
    ``--all`` includes closed joins for full-history inspection.

    Each child's serial / model / subtype / status comes from a
    follow-up ``get_entity_history(child_id)`` call. One HTTP per
    distinct device; cheap for a station with <10 children.
    """
    import json as _json

    from .api.tos_client import TOSClient
    from .devices import open_attribute

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    client = TOSClient(base_url=base_url)

    parent_id = _resolve_parent_id(
        client,
        predicate=predicate,
        station_marker=args.station,
        location_name=args.location,
    )
    if parent_id is None:
        needle = args.station or args.location
        kind = "station marker" if args.station else "location name"
        print(f"No parent entity found for {kind} {needle!r}", file=sys.stderr)
        return 1

    parent = client.get_entity_history(parent_id)
    if not parent:
        print(
            f"Parent id_entity={parent_id} returned no history payload",
            file=sys.stderr,
        )
        return 1

    parent_name = open_attribute(parent, "name") or open_attribute(parent, "marker")
    children = parent.get("children_connections") or []

    # --date implies --all: closed joins must be scanned to know what was
    # at the parent on a past date. Open-vs-all filtering happens here
    # (no child fetch needed); all other filters happen after enrichment
    # via apply_device_filters.
    include_closed = args.all or args.date is not None
    if not include_closed:
        children = [c for c in children if c.get("time_to") is None]

    rows: List[Dict[str, Any]] = []
    for conn in children:
        child_id_raw = conn.get("id_entity_child")
        if child_id_raw is None:
            continue
        try:
            child_id = int(child_id_raw)
        except (TypeError, ValueError):
            continue
        child = client.get_entity_history(child_id) or {}
        rows.append(
            {
                "id_entity": child_id,
                "serial": open_attribute(child, "serial_number") or "?",
                "model": open_attribute(child, "model") or "?",
                "subtype": child.get("code_entity_subtype") or "?",
                "status": open_attribute(child, "status") or "—",
                "time_from": conn.get("time_from") or "?",
                "time_to": conn.get("time_to"),
                "id_connection": conn.get("id_entity_connection") or conn.get("id"),
            }
        )

    rows = apply_device_filters(rows, args)

    active_filters = {
        "subtype": args.subtype,
        "model": args.model,
        "status": args.status,
        "serial": args.serial,
        "on_date": args.date,
    }
    active_filters = {k: v for k, v in active_filters.items() if v}

    if args.json:
        payload = {
            "parent_id_entity": parent_id,
            "parent_name": parent_name,
            "include_closed": include_closed,
            "filters": active_filters,
            "devices": rows,
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    parent_label = parent_name or f"id_entity={parent_id}"
    if args.date:
        scope = f"as-of {args.date}"
    elif include_closed:
        scope = "all"
    else:
        scope = "open"
    filter_suffix = ""
    if active_filters:
        bits = [f"{k}={v!r}" for k, v in active_filters.items()]
        filter_suffix = f"  [filters: {', '.join(bits)}]"
    print(
        f"Devices at {parent_label} (id_entity={parent_id}) — {len(rows)} {scope} "
        f"join(s):{filter_suffix}"
    )
    if not rows:
        print("  (no matching children_connections)")
        return 0

    # Render via Rich so the subtype / date / id / status cells get
    # the same color treatment as `tos station show`. Caller already
    # printed the "Devices at ... — N <scope> join(s)" header line
    # above (tests assert on that substring), so the table itself
    # has no title — just the column box.
    #
    # ``no_wrap=True`` on text columns prevents Rich from splitting
    # "TRIMBLE NETR9" across two lines when the terminal is narrow;
    # horizontal overflow is preferable to wrapping for grep / tail
    # workflows. Matches the pre-Rich plain-text behavior.
    from rich.console import Console
    from rich.table import Table

    table = Table(box=None, show_edge=False, pad_edge=False)
    table.add_column("id", justify="right")
    table.add_column("serial", no_wrap=True)
    table.add_column("model", no_wrap=True)
    table.add_column("subtype", no_wrap=True)
    table.add_column("status", no_wrap=True)
    table.add_column("since", no_wrap=True)
    table.add_column("until", no_wrap=True)
    table.add_column("conn", justify="right")
    for r in rows:
        tf = str(r["time_from"])[:19]
        tt = str(r["time_to"])[:19] if r["time_to"] else "—"
        table.add_row(
            _color_id(r["id_entity"]),
            str(r["serial"]),
            str(r["model"]),
            _color_subtype(r["subtype"]),
            _color_status(r["status"]),
            _color_date(tf) if tf else "?",
            _color_date(tt) if r["time_to"] else "—",
            _color_id(r["id_connection"]) if r["id_connection"] is not None else "?",
        )
    # Width override matches the legacy plain-print overflow
    # behavior: don't squeeze columns just because the terminal is
    # narrow — let the user pipe to `less -S` or widen the window.
    # Cap at 240 to keep tests deterministic across environments.
    Console(width=240).print(table)
    return 0


# ----------------------------------------------------------------------
# `tos device show` rendering helpers
# ----------------------------------------------------------------------
#
# Suspicion-coloring rules surface known TOS data-quality smells without
# requiring the operator to re-derive them:
#
#  - "2014-10-17" date_from on any attribute / join is the fleet-wide
#    metadata-cleanup-artifact pattern (see memory
#    project_2014_10_17_metadata_cleanup_artifacts). Yellow.
#  - status == bilað / óvirkt is operationally relevant. Red.
#  - closed periods (date_to set) are dimmed so the open / current
#    periods stand out at a glance.
#  - id_attribute_value and id_connection are cyan — they're what the
#    operator copies into the next ACTION line in a triage file.

_CLEANUP_ARTIFACT_DATE = "2014-10-17"
_SUSPICIOUS_STATUSES = ("bilað", "óvirkt")

# Per-subtype color for the device-table subtype column. Aligned with
# the legacy `tosGPS PrintTOS` palette in `io/rich_formatters.py`:
# receivers green, antennas/radomes red, monuments yellow. Anything
# else (digitizer, sim_card, ...) stays uncolored. Kept separate from
# the more general `_color_status` / `_color_date` family because
# subtype is identity, not condition.
_SUBTYPE_COLOR = {
    "gnss_receiver": "green",
    "antenna": "red",
    "radome": "red",
    "monument": "yellow",
}

# Default color for attribute-value cells in the station-level
# attribute tables (`tos station show`). Matches the legacy
# `Property | Value` formatter (Value column = cyan).
_STATION_VALUE_COLOR = "cyan"

# Canonical display order for the GPS quartet — receiver first because it
# carries firmware history (the most frequent drill-down target), then
# antenna / radome / monument matching the IGS site-log convention.
# Anything outside this set (digitizer, sim_card, ...) sorts after.
_DEVICE_SUBTYPE_DISPLAY_ORDER = ("gnss_receiver", "antenna", "radome", "monument")

# Canonical display order for station-level attribute rows. Identity
# fields first (subtype / marker / name), then location triple
# (lon / lat / altitude), then operational metadata. Everything
# unlisted sorts alphabetically after this prefix — preserves a
# predictable top-of-table even as new attribute codes are added.
_STATION_ATTRIBUTE_DISPLAY_ORDER = (
    "subtype",
    "marker",
    "name",
    "iers_domes_number",
    "lon",
    "lat",
    "altitude",
    "operational_class",
    "in_network_epos",
)


def _ordered_codes(codes: List[str], priority: tuple) -> List[str]:
    """Sort ``codes`` by ``priority`` first, alphabetical for the rest.

    ``priority`` is a tuple of canonical codes that should appear in
    that order at the top. Any code in ``codes`` not listed in
    ``priority`` is appended afterward, sorted alphabetically.
    """
    in_priority = [c for c in priority if c in codes]
    extras = sorted(c for c in codes if c not in priority)
    return in_priority + extras


def _device_row_sort_key(row: Dict[str, Any]) -> tuple:
    """Sort key for joined-device rows: (subtype priority, date_from).

    Used by `tos station show` to order both the open and closed
    joined-device tables consistently. Subtype priority follows
    :data:`_DEVICE_SUBTYPE_DISPLAY_ORDER`; date_from sorts chronologically
    within each subtype group so a station's history reads top-to-bottom.
    """
    subtype = row.get("subtype") or ""
    try:
        priority = _DEVICE_SUBTYPE_DISPLAY_ORDER.index(subtype)
    except ValueError:
        priority = len(_DEVICE_SUBTYPE_DISPLAY_ORDER)
    date_from = row.get("time_from") or ""
    return (priority, date_from)


def _color_subtype(subtype: Optional[str]) -> str:
    """Wrap a device subtype in its canonical color (see ``_SUBTYPE_COLOR``).

    Falls through uncoloured for unknown subtypes so unfamiliar entity
    kinds don't silently get repainted.
    """
    if not subtype:
        return "?"
    style = _SUBTYPE_COLOR.get(subtype)
    if style is None:
        return str(subtype)
    return f"[{style}]{subtype}[/{style}]"


def _color_value(value: Any, code: str) -> str:
    """Render an attribute-value cell with the station-table coloring.

    Status uses the existing red treatment for ``bilað`` / ``óvirkt``;
    everything else is wrapped in :data:`_STATION_VALUE_COLOR` so the
    Value column pops visually in `tos station show`. Used by the
    station path only — device-show keeps plain values for now.
    """
    if code == "status":
        return _color_status(value)
    if value is None:
        return "—"
    return f"[{_STATION_VALUE_COLOR}]{value}[/{_STATION_VALUE_COLOR}]"


def _color_date(date_str: Optional[str]) -> str:
    """Wrap a date in rich markup.

    Yellow for the fleet-wide 2014-10-17 cleanup-artifact backdate
    (operationally suspicious). Plain blue for everything else,
    matching the legacy `tosGPS PrintTOS` From/To column style so
    dates pop consistently across both views. Empty / None renders
    as an em-dash placeholder.
    """
    if not date_str:
        return "—"
    if str(date_str)[:10] == _CLEANUP_ARTIFACT_DATE:
        return f"[yellow]{date_str}[/yellow]"
    return f"[blue]{date_str}[/blue]"


def _color_status(value: Optional[str]) -> str:
    """Wrap a status value in red if it's bilað/óvirkt."""
    if value is None:
        return "—"
    if str(value) in _SUSPICIOUS_STATUSES:
        return f"[red]{value}[/red]"
    return str(value)


def _color_id(value: Any) -> str:
    """Wrap an id in cyan — visually distinguishes copy-into-ACTION-line values."""
    if value is None:
        return "?"
    return f"[cyan]{value}[/cyan]"


def _color_id_with_recency(value: Any, highlight_since: Optional[int]) -> str:
    """Like :func:`_color_id` but flag values above ``highlight_since``.

    Renders a leading ★ and switches the cell to bold magenta when the
    id is above the threshold. Used by ``tos device show
    --highlight-since`` to surface attribute_value / id_connection rows
    that were written recently (likely retrospective back-fills, since
    TOS exposes no created_at field — see CLAUDE.md "Retrospective
    writes" section).
    """
    if value is None:
        return "?"
    if highlight_since is not None:
        try:
            if int(value) > int(highlight_since):
                return f"[bold magenta]★ {value}[/bold magenta]"
        except (TypeError, ValueError):
            pass
    return f"[cyan]{value}[/cyan]"


def _render_show_header(console, history: Dict[str, Any]) -> None:
    """One-line device summary: id, subtype, open serial/model/status."""
    from .devices import open_attribute

    did = history.get("id_entity")
    subtype = history.get("code_entity_subtype") or "?"
    serial = open_attribute(history, "serial_number") or "?"
    model = open_attribute(history, "model") or "?"
    status = open_attribute(history, "status")
    console.print(
        f"Device id={_color_id(did)}  subtype={subtype}  "
        f"SN [bold]{serial}[/bold]  model [bold]{model}[/bold]  "
        f"status {_color_status(status)}"
    )


def _render_show_open_attributes(
    console,
    history: Dict[str, Any],
    args=None,
    *,
    priority_codes: Optional[tuple] = None,
    colorize_values: bool = False,
) -> None:
    """Render the currently-open attribute periods only (--attributes view).

    Mirrors the TOS web UI 'Eiginleikar' panel. Highlights yellow when an
    open period's date_from is the cleanup-artifact date 2014-10-17.

    When ``args`` carries attribute filters (see
    :func:`add_attribute_filter_arguments`), only matching periods are
    shown. Filters AND'd with the implicit "open only" constraint.

    ``priority_codes`` reorders the rows so the listed codes appear
    first in that order, with everything else alphabetical afterwards.
    Used by ``tos station show`` to surface the station-identity
    triple (marker / name / location) above arbitrary metadata.
    Default ``None`` preserves the legacy alphabetical-only ordering
    for ``tos device show``.

    ``colorize_values=True`` wraps each value cell (status excepted)
    in :data:`_STATION_VALUE_COLOR` so the Value column pops. Off by
    default — only ``tos station show`` opts in.
    """
    from rich.table import Table

    from .devices import attribute_periods

    by_code = attribute_periods(history)
    if priority_codes is not None:
        ordered_codes = _ordered_codes(list(by_code), priority_codes)
    else:
        ordered_codes = sorted(by_code)
    open_rows = []
    for code in ordered_codes:
        for p in by_code[code]:
            if p.get("date_to") is None:
                open_rows.append((code, p))

    if args is not None:
        filtered = apply_attribute_filters([p for _, p in open_rows], args)
        keep_ids = {id(p) for p in filtered}
        open_rows = [(code, p) for code, p in open_rows if id(p) in keep_ids]

    highlight_since = (
        getattr(args, "highlight_since", None) if args is not None else None
    )

    table = Table(title="Current attributes (open periods only)")
    table.add_column("code")
    table.add_column("value")
    table.add_column("date_from")
    table.add_column("id_attribute_value", justify="right")
    for code, p in open_rows:
        value = p.get("value")
        if colorize_values:
            rendered_value = _color_value(value, code)
        else:
            rendered_value = (
                _color_status(value)
                if code == "status"
                else (str(value) if value is not None else "—")
            )
        table.add_row(
            code,
            rendered_value,
            _color_date(p.get("date_from")),
            _color_id_with_recency(p.get("id_attribute_value"), highlight_since),
        )
    console.print(table)


def _render_show_attribute_history(
    console,
    history: Dict[str, Any],
    args=None,
    *,
    closed_only: bool = False,
    priority_codes: Optional[tuple] = None,
    colorize_values: bool = False,
) -> None:
    """Render the attribute history (--attributes-history view).

    Mirrors the TOS web UI 'Saga eiginda tækis' panel. By default shows
    all periods (open + closed), with closed rows dimmed so the
    currently-open ones stand out. Pass ``closed_only=True`` to drop
    open rows entirely — used by ``tos station show --all`` where the
    open periods are already shown in the Current-attributes table
    immediately above.

    When ``args`` carries attribute filters (see
    :func:`add_attribute_filter_arguments`), only matching periods are
    shown.

    ``colorize_values=True`` opts the Value column into the station
    coloring (see :func:`_color_value`).
    """
    from rich.table import Table

    from .devices import attribute_periods

    by_code = attribute_periods(history)
    if args is not None:
        # Per-code filter, preserving the chronological sort
        # attribute_periods built. Drop codes that lose all periods so
        # the table doesn't show empty per-code groupings.
        filtered_by_code: Dict[str, List[Dict[str, Any]]] = {}
        for code, periods in by_code.items():
            kept = apply_attribute_filters(periods, args)
            if kept:
                filtered_by_code[code] = kept
        by_code = filtered_by_code
    highlight_since = (
        getattr(args, "highlight_since", None) if args is not None else None
    )

    title = (
        "Attribute history (closed periods only)"
        if closed_only
        else "Attribute history (all periods)"
    )
    table = Table(title=title)
    table.add_column("code")
    table.add_column("value")
    table.add_column("date_from")
    table.add_column("date_to")
    table.add_column("type")
    table.add_column("id_attribute_value", justify="right")

    if priority_codes is not None:
        ordered_codes = _ordered_codes(list(by_code), priority_codes)
    else:
        ordered_codes = sorted(by_code)

    rows_added = 0
    for code in ordered_codes:
        for p in by_code[code]:
            is_closed = p.get("date_to") is not None
            if closed_only and not is_closed:
                continue
            value = p.get("value")
            if colorize_values:
                rendered_value = _color_value(value, code)
            else:
                rendered_value = (
                    _color_status(value)
                    if code == "status"
                    else (str(value) if value is not None else "—")
                )
            datatype = p.get("attribute_datatype_code") or "?"

            cells = [
                code,
                rendered_value,
                _color_date(p.get("date_from")),
                _color_date(p.get("date_to")) if p.get("date_to") else "open",
                datatype,
                _color_id_with_recency(p.get("id_attribute_value"), highlight_since),
            ]
            if is_closed:
                # Dim the whole row by wrapping each cell. Keep the
                # color markup intact (rich nests styles cleanly).
                cells = [f"[dim]{c}[/dim]" for c in cells]
            table.add_row(*cells)
            rows_added += 1

    if rows_added == 0 and closed_only:
        # Nothing to show — print a one-liner instead of an empty table.
        console.print(f"{title}: (none)")
        return
    console.print(table)


def _render_show_parent_history(
    console,
    client,
    parent_history: List[Dict[str, Any]],
    args=None,
) -> None:
    """Render the parent (location/station) history (--list view).

    Mirrors the TOS web UI 'Saga staðsetningar tækis' panel. Resolves
    parent names via on-demand get_entity_history, cached per id.
    Highlights cleanup-artifact dates yellow; dims closed joins.
    """
    from rich.table import Table

    if not parent_history:
        console.print(
            "[dim]Parent history: (no parent connections — device is orphan or "
            "never joined to a parent)[/dim]"
        )
        return

    parent_names: Dict[int, str] = {}

    def _parent_name(pid: int) -> str:
        cached = parent_names.get(pid)
        if cached is not None:
            return cached
        try:
            parent_entity = client.get_entity_history(pid)
        except Exception:  # noqa: BLE001
            parent_entity = None
        name: Optional[str] = None
        if parent_entity:
            for a in parent_entity.get("attributes") or []:
                if a.get("code") in ("name", "marker") and a.get("date_to") is None:
                    name = a.get("value")
                    break
        resolved = name or "?"
        parent_names[pid] = resolved
        return resolved

    highlight_since = (
        getattr(args, "highlight_since", None) if args is not None else None
    )

    table = Table(title=f"Parent history ({len(parent_history)} join(s))")
    table.add_column("#", justify="right")
    table.add_column("state")
    table.add_column("time_from")
    table.add_column("time_to")
    table.add_column("parent")
    table.add_column("name")
    table.add_column("id_connection", justify="right")

    for i, j in enumerate(parent_history, 1):
        is_open = j.get("time_to") is None
        pid = j.get("id_entity_parent")
        pname = _parent_name(int(pid)) if pid is not None else "?"
        conn_id = j.get("id")

        cells = [
            str(i),
            "[green]open[/green]" if is_open else "closed",
            _color_date(j.get("time_from")),
            _color_date(j.get("time_to")) if j.get("time_to") else "—",
            str(pid) if pid is not None else "?",
            pname,
            _color_id_with_recency(conn_id, highlight_since),
        ]
        if not is_open:
            cells = [f"[dim]{c}[/dim]" for c in cells]
        table.add_row(*cells)
    console.print(table)


def _device_find_main(args) -> int:
    """Handle ``tos device find`` — serial → entity dup-guard lookup.

    Read-only. Walks the global join index (~110s on the IMO fleet), reports
    every device entity carrying ``--serial``, and classifies the result into
    the create / move / reopen / duplicate / inconclusive bucket.

    Exit codes are a **create-gate**: 0 ONLY when the serial is provably absent
    (CREATE), so ``tos device find … && tos device add …`` is a safe shell
    gate. Non-zero otherwise — 1 INCONCLUSIVE (walk incomplete), 3 the device
    already exists (ATTACHED / REOPEN), 4 DUPLICATE, 2 usage error.
    """
    import json as _json

    from . import audit as audit_mod
    from . import device_find as find_mod
    from .api.tos_client import TOSClient

    canonical_subtype = (
        audit_mod.canonical_subtype(args.subtype) if args.subtype else None
    )

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    client = TOSClient(base_url=base_url)

    progress = None
    if not (args.no_progress or args.json or not sys.stderr.isatty()):
        sys.stderr.write(
            "Resolving station markers + walking joins (~110s for the IMO "
            "fleet), then one serial fetch per device...\n"
        )
        sys.stderr.flush()

        def _emit_progress(idx: int, total: int, _n: int) -> None:
            end = "\n" if idx == total else ""
            sys.stderr.write(f"\r  devices: {idx}/{total}{end}")
            sys.stderr.flush()

        progress = _emit_progress

    lookup = find_mod.find_devices_by_serial(
        client,
        args.serial,
        subtype=canonical_subtype,
        progress=progress,
    )

    if args.json:
        print(_json.dumps(lookup.to_json_dict(), ensure_ascii=False, indent=2))
    else:
        print(find_mod.format_report(lookup))

    # 0 only for CREATE — see EXIT_CODES / the docstring's create-gate note.
    return find_mod.EXIT_CODES.get(lookup.bucket, 1)


def _device_show_main(args) -> int:
    """Handle ``tos device show`` — read-only device inspection.

    Resolves a device by ``id_entity`` or ``(--serial, --subtype)`` and
    renders one or more sections. Defaults to all three; flag-restricted
    via ``--list``, ``--attributes``, ``--attributes-history`` (mutually
    exclusive).

    Sections:
      - **Header** — id, subtype, currently-open serial / model / status.
        Always printed in pretty mode (unless a flag suppresses it; see
        below).
      - **Current attributes** (``--attributes``) — currently-open
        attribute periods. Mirrors the TOS web UI 'Eiginleikar' panel.
      - **Attribute history** (``--attributes-history``) — full open +
        closed periods. Mirrors 'Saga eiginda tækis'.
      - **Parent history** (``--list``) — every join, open and closed,
        with parent names resolved via on-demand
        :meth:`TOSClient.get_entity_history` (cached per parent id).
        Mirrors 'Saga staðsetningar tækis'.

    Suspicion coloring:
      - **yellow** date_from / date_to matching ``2014-10-17`` (the
        fleet-wide metadata-cleanup-artifact pattern)
      - **red** status value ``bilað`` / ``óvirkt``
      - **dim** closed periods (date_to set) so open / current periods
        stand out
      - **cyan** id_attribute_value / id_connection — the values the
        operator copies into ACTION lines

    ``--json`` emits the raw entity history + parent_history payload as
    a single JSON object, bypassing the pretty-print path. Section flags
    are ignored when ``--json`` is set.
    """
    import json as _json

    from rich.console import Console

    from .api.tos_client import TOSClient
    from .devices import find_device

    if args.serial is None and args.id_entity is None:
        print(
            "tos device show requires either id_entity or --serial",
            file=sys.stderr,
        )
        return 2
    if args.serial is not None and args.subtype is None:
        print(
            "tos device show --serial requires --subtype to disambiguate",
            file=sys.stderr,
        )
        return 2

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    client = TOSClient(base_url=base_url)

    try:
        history = find_device(
            client,
            serial=args.serial,
            id_entity=args.id_entity,
            subtype=args.subtype,
        )
    except (LookupError, ValueError) as e:
        print(f"Device lookup failed: {e}", file=sys.stderr)
        return 1

    did = int(history["id_entity"])
    parent_history = client.get_parent_history(did)

    no_visits = bool(getattr(args, "no_visits", False))
    # Always fetch for the JSON path; for the pretty path skip the
    # HTTP when the operator opted out via --no-visits or picked an
    # explicit section flag that doesn't include visits.
    show_all_sections = not (
        args.section_list or args.section_attributes or args.section_attributes_history
    )
    want_visits = args.json or (show_all_sections and not no_visits)
    visits: List[Dict[str, Any]] = []
    if want_visits:
        try:
            visits = client.list_maintenance_visits(did) or []
        except Exception as exc:  # noqa: BLE001
            print(
                f"warning: list_maintenance_visits({did}) failed: {exc}",
                file=sys.stderr,
            )
            visits = []

    if args.json:
        payload = {
            "id_entity": did,
            "history": history,
            "parent_history": parent_history,
            "visits": visits,
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    console = Console()

    if show_all_sections or args.section_list or args.section_attributes:
        _render_show_header(console, history)

    if show_all_sections or args.section_attributes:
        console.print()
        _render_show_open_attributes(console, history, args)

    if show_all_sections or args.section_attributes_history:
        console.print()
        _render_show_attribute_history(console, history, args)

    if show_all_sections or args.section_list:
        console.print()
        _render_show_parent_history(console, client, parent_history, args)

    if show_all_sections and not no_visits:
        visible_visits, hidden = _trim_visits_for_show(visits, show_all=False)
        console.print()
        console.print(
            f"Recent vitjanir — {len(visible_visits)} record(s) for device {did}"
        )
        if hidden:
            console.print(
                f"  [dim]({hidden} more closed — use "
                f"`tos visit list --device {did}` to see them)[/dim]"
            )
        _render_visits_table(console, visible_visits, title="")
        if visible_visits:
            sample_id = visible_visits[0].get("id")
            if sample_id:
                console.print(
                    f"[dim]Drill: tos visit show {sample_id}  |  "
                    f"tos visit list --device {did}[/dim]"
                )

    return 0


def _substitute_id_in_triage(
    path: Path, placeholder: str, id_entity: int
) -> Dict[str, Any]:
    """Substitute ``<placeholder>`` with ``id_entity`` in a triage file in-place.

    Used by ``tos device add --triage PATH --placeholder TOKEN`` to drop a
    freshly-created entity's id into a waiting triage file, eliminating
    the copy-paste step between ``device add`` and ``audit apply``.

    Args:
        path: Triage file to update in-place. Read + write text, UTF-8.
        placeholder: Token name (without angle brackets). The actual
            match string is ``<TOKEN>``.
        id_entity: The new entity's id, substituted as ``str(id_entity)``.

    Returns:
        Dict with ``token`` (the angle-bracketed match string), ``count``
        (number of substitutions; 0 if the placeholder wasn't present),
        and ``written`` (True iff the file was modified — False on
        count==0, no write performed).

    Raises:
        OSError on read/write failure — caller surfaces to stderr.

    The ``path`` is resolved cwd-safely via
    :func:`tostools.archive.resolve_triage_path`: absolute or
    existing-relative paths are used as-is, otherwise it resolves under the
    ``gps-tos-corrections`` repo — so ``--triage kriv/kriv_x.txt`` works no
    matter which directory ``tos device add`` is run from.
    """
    from .archive import resolve_triage_path

    path = resolve_triage_path(path)
    token = f"<{placeholder}>"
    content = path.read_text(encoding="utf-8")
    count = content.count(token)
    if count == 0:
        return {"token": token, "count": 0, "written": False}
    path.write_text(content.replace(token, str(id_entity)), encoding="utf-8")
    return {"token": token, "count": count, "written": True}


_DEVICE_SUBTYPES = frozenset(
    {
        "gnss_receiver",
        "antenna",
        "radome",
        "monument",
        "modem_gsm",
        "sim_card",
        "router",
    }
)


def _append_device_deletion_record(repo_dir: Path, record: Dict[str, Any]) -> Path:
    """Append one JSON record to ``<repo>/deletions/device_deletions.jsonl``.

    The append-only ledger is the audit trail for destructive
    ``tos device delete`` runs (the corrections repo otherwise has no artifact
    for a deletion, unlike an applied triage file). Creates the ``deletions/``
    directory and the file on first use. Returns the log path.
    """
    import json as _json

    log_dir = repo_dir / "deletions"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "device_deletions.jsonl"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(_json.dumps(record, ensure_ascii=False) + "\n")
    return log_path


def _audit_log_device_deletion(
    id_entity: int,
    *,
    subtype: Optional[str],
    serial: Optional[str],
    model: Optional[str],
    deleted_attribute_values: List[int],
    note: Optional[str],
) -> Dict[str, Any]:
    """Append + commit an audit record for a confirmed device deletion.

    Best-effort and **non-fatal**: the entity is already gone, so a logging or
    git failure warns on stderr and returns an ``error`` field rather than
    raising. Resolves the corrections repo via :func:`archive.tos_corrections_dir`.
    """
    from datetime import datetime

    from .archive import tos_corrections_dir

    record = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "action": "device_delete",
        "id_entity": id_entity,
        "subtype": subtype,
        "serial": serial,
        "model": model,
        "deleted_attribute_values": deleted_attribute_values,
        "note": note,
    }
    try:
        repo = tos_corrections_dir()
        log_path = _append_device_deletion_record(repo, record)
    except Exception as exc:  # noqa: BLE001
        print(f"⚠ --commit: could not write deletion record: {exc}", file=sys.stderr)
        return {"logged": False, "error": str(exc)}

    committed = _git_commit_file(
        log_path, message=f"deletions: delete dev {id_entity} ({serial})"
    )
    return {"logged": True, "log": str(log_path), "committed": committed}


def _append_device_creation_record(repo_dir: Path, record: Dict[str, Any]) -> Path:
    """Append one JSON record to ``<repo>/additions/device_additions.jsonl``.

    The append-only ledger is the audit trail for device CREATIONS (``tos device
    add`` / ``receivers cfg add-receiver``) — symmetric with
    ``deletions/device_deletions.jsonl``. A creation is just as much a TOS
    mutation as a deletion, but unlike an applied triage it otherwise leaves no
    corrections-repo artifact. Creates the ``additions/`` directory on first use.
    """
    import json as _json

    log_dir = repo_dir / "additions"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "device_additions.jsonl"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(_json.dumps(record, ensure_ascii=False) + "\n")
    return log_path


def audit_log_device_creation(
    id_entity: int,
    *,
    subtype: Optional[str],
    serial: Optional[str],
    model: Optional[str],
    location: Optional[str] = None,
    date_start: Optional[str] = None,
    source: str = "tos device add",
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """Append + commit an audit record for a confirmed device creation.

    Public so ``receivers cfg add-receiver`` can log the devices it creates
    through the same ledger as ``tos device add``. Best-effort and
    **non-fatal**: the entity already exists, so a logging or git failure warns
    on stderr and returns an ``error`` field rather than raising. Resolves the
    corrections repo via :func:`archive.tos_corrections_dir`.
    """
    from datetime import datetime

    from .archive import tos_corrections_dir

    record = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "action": "device_create",
        "id_entity": id_entity,
        "subtype": subtype,
        "serial": serial,
        "model": model,
        "location": location,
        "date_start": date_start,
        "source": source,
        "note": note,
    }
    try:
        repo = tos_corrections_dir()
        log_path = _append_device_creation_record(repo, record)
    except Exception as exc:  # noqa: BLE001
        print(f"⚠ --commit: could not write creation record: {exc}", file=sys.stderr)
        return {"logged": False, "error": str(exc)}

    committed = _git_commit_file(
        log_path, message=f"additions: create dev {id_entity} ({subtype} {serial})"
    )
    return {"logged": True, "log": str(log_path), "committed": committed}


def _audit_log_contact_change(
    *,
    action: str,
    subdir: str,
    filename: str,
    record: Dict[str, Any],
    commit_msg: str,
) -> Dict[str, Any]:
    """Append + git-commit an audit record for a confirmed contact write.

    The corrections-repo counterpart for the ``tos contact`` write verbs
    (``create`` / ``assign`` / ``remove`` / ``patch-relationship`` /
    ``patch-entity``) — symmetric with the device ``additions/`` and
    ``deletions/`` ledgers, so contact/relationship mutations leave the same
    audit trail. One generic helper (the five verbs differ only in
    ``action`` / ``subdir`` / ``filename`` / ``record`` / ``commit_msg``).

    Best-effort and **non-fatal**: the TOS write already happened, so a logging
    or git failure warns on stderr and returns an ``error`` field rather than
    raising. Resolves the corrections repo via
    :func:`archive.tos_corrections_dir`; never pushes.
    """
    import json as _json
    from datetime import datetime

    from .archive import tos_corrections_dir

    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "action": action}
    rec.update(record)
    try:
        repo = tos_corrections_dir()
        log_dir = repo / subdir
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / filename
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001 - audit is best-effort, never fatal
        print(f"⚠ --commit: could not write contact record: {exc}", file=sys.stderr)
        return {"logged": False, "error": str(exc)}

    committed = _git_commit_file(log_path, message=commit_msg)
    return {"logged": True, "log": str(log_path), "committed": committed}


def _device_delete_main(args) -> int:
    """Handle ``tos device delete --id <n>`` — delete a jointless device entity.

    Strict guards: the entity must exist, be a device subtype (unless
    ``--force``), and have **no** joins (open or closed). Deletes its
    attribute_value rows, then the entity row (the TOS admin API has no
    cascade). Dry-run by default; ``--apply`` commits and **re-reads** to
    confirm the row is gone (the admin DELETE family can silently no-op).

    Exit codes: 0 deleted / clean dry-run; 1 refused or DELETE no-op;
    2 entity not found.
    """
    import json as _json

    from .api.tos_client import TOSClient
    from .api.tos_writer import TOSWriter

    def _open(attrs, code):
        return next(
            (
                a.get("value")
                for a in (attrs or [])
                if a.get("code") == code and a.get("date_to") is None
            ),
            None,
        )

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    dry_run = not args.apply
    dev = args.id_entity

    client = TOSClient(base_url=base_url)
    history = client.get_entity_history(dev)
    if not history:
        if args.json:
            print(_json.dumps({"id_entity": dev, "status": "not_found"}))
        else:
            print(f"device {dev}: not found", file=sys.stderr)
        return 2

    subtype = history.get("code_entity_subtype")
    attrs = history.get("attributes") or []
    serial = _open(attrs, "serial_number")
    model = _open(attrs, "model")
    attr_ids = [
        a.get("id_attribute_value") for a in attrs if a.get("id_attribute_value")
    ]
    joins = client.get_parent_history(dev)
    children = history.get("children_connections") or []

    # ---- guards (the no-joins guard is never bypassable) -----------------
    refusals = []
    if subtype not in _DEVICE_SUBTYPES and not args.force:
        refusals.append(
            f"subtype '{subtype}' is not a device subtype; pass --force to override"
        )
    if joins:
        refusals.append(
            f"{len(joins)} parent join(s) still reference it — remove them first "
            "(not an orphan husk)"
        )
    if children:
        refusals.append(f"{len(children)} child join(s) still attached")
    if refusals:
        if args.json:
            print(
                _json.dumps(
                    {"id_entity": dev, "status": "refused", "reasons": refusals},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(
                f"REFUSING to delete device {dev} ({subtype}/{serial}):",
                file=sys.stderr,
            )
            for r in refusals:
                print(f"    - {r}", file=sys.stderr)
        return 1

    # ---- dry-run: show the plan, touch nothing ---------------------------
    if dry_run:
        if args.json:
            print(
                _json.dumps(
                    {
                        "id_entity": dev,
                        "subtype": subtype,
                        "serial": serial,
                        "dry_run": True,
                        "attr_rows_to_delete": len(attr_ids),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"device {dev}: {subtype} / {serial} ({model}) — DRY-RUN")
            print(
                f"  jointless ✓ — would delete {len(attr_ids)} attribute_value "
                "row(s), then the entity row"
            )
            print("(dry-run — nothing deleted; re-run with --apply)")
        return 0

    # ---- apply: strip attrs, delete entity, RE-READ to confirm -----------
    writer = TOSWriter(base_url=base_url, dry_run=False)
    if not args.json:
        print(f"device {dev}: {subtype} / {serial} ({model}) — DELETE")

    attr_results = []
    for av in attr_ids:
        try:
            writer.delete_attribute_value(av)
            attr_results.append({"id": av, "status": "ok"})
        except Exception as exc:  # noqa: BLE001
            attr_results.append({"id": av, "status": f"failed: {exc}"})
            if not args.json:
                print(f"  ⚠ attribute_value {av}: {exc}", file=sys.stderr)

    entity_err = None
    try:
        writer.delete_entity(dev)
    except Exception as exc:  # noqa: BLE001
        entity_err = str(exc)
        if not args.json:
            print(f"  ⚠ entity DELETE raised: {exc}", file=sys.stderr)

    # Definitive verdict: re-read. get_entity_history returns None on 404.
    gone = client.get_entity_history(dev) is None

    # --commit: audit-log a CONFIRMED deletion to the gps-tos-corrections repo.
    commit_info: Optional[Dict[str, Any]] = None
    if getattr(args, "commit", False):
        if gone:
            commit_info = _audit_log_device_deletion(
                dev,
                subtype=subtype,
                serial=serial,
                model=model,
                deleted_attribute_values=attr_ids,
                note=getattr(args, "note", None),
            )
        elif not args.json:
            print(
                "⚠ --commit: deletion not confirmed — no audit record written.",
                file=sys.stderr,
            )

    if args.json:
        print(
            _json.dumps(
                {
                    "id_entity": dev,
                    "subtype": subtype,
                    "serial": serial,
                    "dry_run": False,
                    "deleted": gone,
                    "entity_delete_error": entity_err,
                    "attr_results": attr_results,
                    "commit": commit_info,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    elif gone:
        print(f"  ✓ device {dev} deleted (re-read confirms it is gone).")
    else:
        print(
            f"  ✗ device {dev} STILL EXISTS after DELETE — the admin DELETE no-op'd.",
            file=sys.stderr,
        )
        print(
            "    Entity-delete is not effective on this backend; delete via the "
            "TOS web UI. See docs/architecture/dup-device-merge-scoping.md "
            "(Plan B).",
            file=sys.stderr,
        )
    return 0 if gone else 1


# Warehouse parents whose joins are dropped (not grafted) on a merge. id 4 =
# "B9 - Kjallari - Jörð", the GPS warehouse. Other warehouses exist for other
# teams (Verkstæði-Veður, Vagnhöfði id 10, …); a loser join to one of those is
# surfaced in the plan rather than silently grafted or dropped.
_GPS_WAREHOUSE_PARENTS = frozenset({4})


def _merge_date(value: Any) -> Optional[str]:
    """Date-only (``YYYY-MM-DD``) prefix of a TOS timestamp, for comparisons."""
    return str(value)[:10] if value else None


def _intervals_overlap(
    a_from: Optional[str],
    a_to: Optional[str],
    b_from: Optional[str],
    b_to: Optional[str],
) -> bool:
    """True if half-open [from, to) intervals intersect (None = open-ended)."""
    lo_a, hi_a = a_from or "0000-00-00", a_to or "9999-99-99"
    lo_b, hi_b = b_from or "0000-00-00", b_to or "9999-99-99"
    return lo_a < hi_b and lo_b < hi_a


def _purge_device_entity(
    writer,
    client,
    id_entity: int,
    *,
    join_ids: List[int],
    attr_ids: List[int],
) -> bool:
    """Delete a device's joins, attribute-values, then the entity row.

    The TOS admin API has no cascade, so dependent rows go first. Returns
    whether a re-read confirms the entity is gone (404). Used to purge a merge
    loser after its history has been grafted onto the survivor.
    """
    for jid in join_ids:
        try:
            writer.delete_entity_connection(jid)
        except Exception as exc:  # noqa: BLE001
            print(f"  ⚠ delete join {jid}: {exc}", file=sys.stderr)
    for av in attr_ids:
        try:
            writer.delete_attribute_value(av)
        except Exception as exc:  # noqa: BLE001
            print(f"  ⚠ delete attribute_value {av}: {exc}", file=sys.stderr)
    try:
        writer.delete_entity(id_entity)
    except Exception as exc:  # noqa: BLE001
        print(f"  ⚠ entity DELETE raised: {exc}", file=sys.stderr)
    return client.get_entity_history(id_entity) is None


def _audit_log_device_merge(record: Dict[str, Any]) -> Dict[str, Any]:
    """Append + commit an audit record for a confirmed device merge.

    Best-effort / non-fatal (the writes have already landed). Mirrors
    :func:`_audit_log_device_deletion`.
    """
    from datetime import datetime

    from .archive import tos_corrections_dir

    record = {"ts": datetime.now().isoformat(timespec="seconds"), **record}
    try:
        repo = tos_corrections_dir()
        log_path = _append_device_deletion_record(repo, record)
    except Exception as exc:  # noqa: BLE001
        print(f"⚠ --commit: could not write merge record: {exc}", file=sys.stderr)
        return {"logged": False, "error": str(exc)}
    committed = _git_commit_file(
        log_path,
        message=(
            f"deletions: merge dev {record.get('from_id')} into "
            f"{record.get('into_id')} ({record.get('serial')})"
        ),
    )
    return {"logged": True, "log": str(log_path), "committed": committed}


def _device_merge_main(args) -> int:
    """Handle ``tos device merge --from <L> --into <S> --at <date>``.

    Consolidate a duplicate-device pair (two entities, one serial) into the
    survivor ``S``: graft the loser ``L``'s station joins onto ``S`` (resolving
    the junction overlap at ``--at``), back-date ``S``'s identity attributes if
    needed, then delete ``L``. Dry-run by default.

    Safety: the merge is NOT atomic, so the loser deletion is **last and
    conditional** — survivor-side writes happen first, the survivor timeline is
    re-read and verified, and only then is ``L`` purged. A survivor-side failure
    aborts without touching ``L`` (no data lost; re-runnable). Refuses unless
    ``L``/``S`` share serial + subtype, and refuses if the projected survivor
    timeline still overlaps after the ``--at`` cutover.

    Exit codes: 0 merged / clean dry-run; 1 refused or survivor-verify abort or
    loser-delete no-op; 2 not found / bad args.
    """
    import json as _json

    from .api.tos_client import TOSClient
    from .api.tos_writer import TOSWriter

    def _open(attrs, code):
        return next(
            (
                a
                for a in (attrs or [])
                if a.get("code") == code and a.get("date_to") is None
            ),
            None,
        )

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    dry_run = not args.apply
    L, S, at = args.from_id, args.into_id, args.at

    client = TOSClient(base_url=base_url)

    def _fail(msg, code=2):
        if args.json:
            print(_json.dumps({"status": "error", "detail": msg}))
        else:
            print(msg, file=sys.stderr)
        return code

    if L == S:
        return _fail("--from and --into must be different entities")
    Lh = client.get_entity_history(L)
    if not Lh:
        return _fail(f"loser device {L}: not found")
    Sh = client.get_entity_history(S)
    if not Sh:
        return _fail(f"survivor device {S}: not found")

    Lattrs, Sattrs = Lh.get("attributes") or [], Sh.get("attributes") or []
    Lser = (_open(Lattrs, "serial_number") or {}).get("value")
    Sser = (_open(Sattrs, "serial_number") or {}).get("value")
    Lsub, Ssub = Lh.get("code_entity_subtype"), Sh.get("code_entity_subtype")

    # ---- guards (the same-serial guard is the whole point) ---------------
    refusals = []
    if Lsub != Ssub:
        refusals.append(f"subtype mismatch: L={Lsub} S={Ssub}")
    if not Lser or Lser != Sser:
        refusals.append(f"serial mismatch: L={Lser!r} S={Sser!r} (must be identical)")
    if Lsub not in _DEVICE_SUBTYPES and not args.force:
        refusals.append(f"subtype '{Lsub}' is not a device subtype; pass --force")
    if refusals:
        if args.json:
            print(_json.dumps({"status": "refused", "reasons": refusals}, indent=2))
        else:
            print(f"REFUSING to merge {L} → {S}:", file=sys.stderr)
            for r in refusals:
                print(f"    - {r}", file=sys.stderr)
        return 1

    Ljoins = client.get_parent_history(L)
    Sjoins = client.get_parent_history(S)
    L_join_ids = [j["id"] for j in Ljoins if j.get("id") is not None]
    L_attr_ids = [
        a.get("id_attribute_value") for a in Lattrs if a.get("id_attribute_value")
    ]

    # ---- partition L's joins: graft (real station legs) vs dropped -------
    graft, dropped = [], []
    for j in Ljoins:
        p = j.get("id_entity_parent")
        f, t = _merge_date(j.get("time_from")), _merge_date(j.get("time_to"))
        if p in _GPS_WAREHOUSE_PARENTS:
            dropped.append((j, "B9 warehouse"))
        elif f == t:
            dropped.append((j, "zero-duration"))
        else:
            graft.append(j)

    if graft and not at:
        return _fail(
            "--at <YYYY-MM-DD> is required: the loser has station joins to graft "
            "(the junction cutover date)."
        )

    # ---- project the survivor timeline after the cutover -----------------
    proj = []  # (from10, to10, label)
    s_closes = []  # (join_id, new_to)
    for j in Sjoins:
        f, t = _merge_date(j.get("time_from")), _merge_date(j.get("time_to"))
        if at and f < at and (t is None or t > at):  # straddles the cutover
            proj.append((f, at, f"S join {j.get('id')} → close at {at}"))
            s_closes.append((j.get("id"), at))
        else:
            proj.append((f, t, f"S join {j.get('id')} (kept)"))
    new_joins = []  # (parent, from, to)
    for j in graft:
        f, t = _merge_date(j.get("time_from")), _merge_date(j.get("time_to"))
        if f is None:  # a join always has time_from; skip if malformed
            dropped.append((j, "missing time_from"))
            continue
        p = j.get("id_entity_parent")
        nf = max(f, at) if at else f
        if t is not None and nf >= t:
            dropped.append((j, f"degenerate after cutover {at}"))
            continue
        proj.append((nf, t, f"graft parent {p} (from L join {j.get('id')})"))
        new_joins.append((p, nf, t))

    # overlap guard — the cutover must leave a clean timeline
    overlaps = []
    for i in range(len(proj)):
        for k in range(i + 1, len(proj)):
            if _intervals_overlap(proj[i][0], proj[i][1], proj[k][0], proj[k][1]):
                overlaps.append((proj[i], proj[k]))
    if overlaps:
        print(
            f"REFUSING merge {L} → {S}: projected survivor timeline still "
            f"overlaps after --at={at}:",
            file=sys.stderr,
        )
        for a, b in overlaps:
            print(
                f"    {a[2]} [{a[0]}..{a[1]}]  ⨯  {b[2]} [{b[0]}..{b[1]}]",
                file=sys.stderr,
            )
        print(
            "    Pick a different --at (the true station-to-station hand-off).",
            file=sys.stderr,
        )
        return 1

    # back-date S's identity attrs if a grafted leg predates them
    backdates = []  # (id_av, code, old_from, new_from)
    if new_joins:
        earliest = min(nf for (_p, nf, _t) in new_joins)
        for code in ("serial_number", "model"):
            av = _open(Sattrs, code)
            if av and _merge_date(av.get("date_from")) > earliest:
                backdates.append(
                    (
                        av.get("id_attribute_value"),
                        code,
                        _merge_date(av.get("date_from")),
                        earliest,
                    )
                )

    # ---- plan output (dry-run + apply both show it) ----------------------
    mode = "DRY-RUN" if dry_run else "MERGE"
    if not args.json:
        print(f"merge dev {L} → dev {S}  serial {Sser} ({Ssub})  --at {at} — {mode}")
        for j, why in dropped:
            print(
                f"  drop L join {j.get('id')} parent {j.get('id_entity_parent')} ({why})"
            )
        for jid, newto in s_closes:
            print(f"  close S join {jid} → time_to {newto}")
        for p, f, t in new_joins:
            print(f"  graft → S: join parent {p}  {f} → {t or 'open'}")
        for av, code, oldf, newf in backdates:
            print(f"  back-date S {code} (av {av}) {oldf} → {newf}")
        print(
            f"  THEN delete loser {L}: {len(L_join_ids)} join(s), "
            f"{len(L_attr_ids)} attr(s), entity"
        )

    if dry_run:
        if args.json:
            print(
                _json.dumps(
                    {
                        "status": "dry_run",
                        "from": L,
                        "into": S,
                        "at": at,
                        "serial": Sser,
                        "dropped": [(j.get("id"), why) for j, why in dropped],
                        "s_closes": s_closes,
                        "graft": new_joins,
                        "backdates": backdates,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print("(dry-run — nothing written; re-run with --apply)")
        return 0

    # ---- APPLY: survivor-side first, VERIFY, then delete loser LAST -------
    writer = TOSWriter(base_url=base_url, dry_run=False)
    survivor_ok = True
    for jid, newto in s_closes:
        try:
            writer.patch_entity_connection(jid, time_to=newto)
        except Exception as exc:  # noqa: BLE001
            survivor_ok = False
            print(f"  ⚠ close S join {jid}: {exc}", file=sys.stderr)
    for p, f, t in new_joins:
        try:
            writer.create_entity_connection(p, S, f, t)
        except Exception as exc:  # noqa: BLE001
            survivor_ok = False
            print(f"  ⚠ create S join (parent {p}): {exc}", file=sys.stderr)
    for av, code, _oldf, newf in backdates:
        try:
            writer.patch_attribute_value(av, date_from=newf)
        except Exception as exc:  # noqa: BLE001
            survivor_ok = False
            print(f"  ⚠ back-date S {code} (av {av}): {exc}", file=sys.stderr)

    # verify the survivor before touching the loser
    after = client.get_parent_history(S)
    want = {(p, f, t or None) for (p, f, t) in new_joins}
    have = {
        (
            j.get("id_entity_parent"),
            _merge_date(j.get("time_from")),
            _merge_date(j.get("time_to")),
        )
        for j in after
    }
    grafts_present = want.issubset(have)
    after_norm = [
        (_merge_date(j.get("time_from")), _merge_date(j.get("time_to"))) for j in after
    ]
    after_overlap = any(
        _intervals_overlap(
            after_norm[i][0], after_norm[i][1], after_norm[k][0], after_norm[k][1]
        )
        for i in range(len(after_norm))
        for k in range(i + 1, len(after_norm))
    )
    if not (survivor_ok and grafts_present and not after_overlap):
        print(
            f"✗ ABORT: survivor {S} did not verify "
            f"(writes_ok={survivor_ok} grafts_present={grafts_present} "
            f"overlap={after_overlap}) — loser {L} left UNTOUCHED. "
            "Inspect with `tos device show --id`; safe to re-run.",
            file=sys.stderr,
        )
        return 1

    # survivor verified → purge the loser (last, conditional)
    gone = _purge_device_entity(
        writer, client, L, join_ids=L_join_ids, attr_ids=L_attr_ids
    )

    commit_info = None
    if getattr(args, "commit", False) and gone:
        commit_info = _audit_log_device_merge(
            {
                "action": "device_merge",
                "from_id": L,
                "into_id": S,
                "at": at,
                "serial": Sser,
                "subtype": Ssub,
                "grafted_joins": [
                    {"parent": p, "from": f, "to": t} for p, f, t in new_joins
                ],
                "dropped_joins": [
                    {"join": j.get("id"), "reason": w} for j, w in dropped
                ],
                "s_closed_joins": [{"join": jid, "new_to": nt} for jid, nt in s_closes],
                "deleted_loser_joins": L_join_ids,
                "deleted_loser_attrs": L_attr_ids,
                "note": getattr(args, "note", None),
            }
        )

    if args.json:
        print(
            _json.dumps(
                {
                    "status": "merged" if gone else "loser_not_deleted",
                    "from": L,
                    "into": S,
                    "loser_deleted": gone,
                    "commit": commit_info,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    elif gone:
        print(f"  ✓ merged dev {L} into dev {S}; loser deleted (confirmed gone).")
    else:
        print(
            f"  ⚠ survivor updated, but loser {L} STILL EXISTS after delete "
            "(admin DELETE no-op'd) — finish by deleting it in the TOS web UI.",
            file=sys.stderr,
        )
    return 0 if gone else 1


def _device_main(argv, profile=None):
    """Handle ``tos device ...`` subcommands.

    Step 3 of the device-warehouse interface — adds a brand-new device entity
    (gnss_receiver, antenna, radome, monument) to TOS with strict input
    validation, owner allow-list checking, IGS model normalisation, and a
    duplicate-serial guard (bypassable with ``--force``). Defaults to dry-run.
    """
    from . import audit as audit_mod
    from . import device as device_helpers
    from .api.tos_writer import TOSWriter
    from .owners import OwnersCache

    p = argparse.ArgumentParser(
        prog="tos device",
        description="Manage TOS device entities (warehouse intake).",
    )
    sub = p.add_subparsers(dest="action", required=True)

    p_add = sub.add_parser("add", help="Add a new device entity to TOS.")
    p_add.add_argument(
        "--subtype",
        required=True,
        choices=device_helpers.VALID_SUBTYPES,
        help="Device subtype.",
    )
    p_add.add_argument("--serial", required=True, help="Device serial number.")
    p_add.add_argument(
        "--model",
        required=True,
        help="Equipment model. Normalised to IGS rcvr_ant.tab format.",
    )
    p_add.add_argument(
        "--owner",
        required=True,
        help="Owner label; must match an entry in the OwnersCache.",
    )
    p_add.add_argument("--location", required=True, help="Physical location.")
    p_add.add_argument(
        "--date-start",
        required=True,
        help="Start date for all attribute values (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS).",
    )
    p_add.add_argument("--firmware", help="Optional firmware_version attribute.")
    p_add.add_argument("--comment", help="Optional free-form comment attribute.")
    p_add.add_argument(
        "--galvos", help="Optional galvos (inventory/registration) number."
    )
    p_add.add_argument(
        "--force",
        action="store_true",
        help="Bypass the duplicate-serial guard from create_device.",
    )
    p_add.add_argument(
        "--no-dry-run",
        action="store_true",
        help="Commit the writes. Without this flag, payloads are logged only.",
    )
    p_add.add_argument(
        "--owners-cache",
        help="Override the owners cache path "
        "(default: ~/.config/tostools/owners.yaml).",
    )
    p_add.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_add.add_argument("--port", type=int, default=443)
    p_add.add_argument(
        "--json",
        action="store_true",
        help="Emit a structured JSON summary instead of plain text.",
    )
    p_add.add_argument(
        "--triage",
        type=Path,
        default=None,
        help=(
            "After successful device creation, substitute the returned "
            "id_entity into a triage file in-place. Requires --placeholder. "
            "No-op in dry-run (no real id_entity returned). Example: "
            "--triage savi.txt --placeholder POLARX2_3102_ID will replace "
            "every '<POLARX2_3102_ID>' in savi.txt with the new id."
        ),
    )
    p_add.add_argument(
        "--placeholder",
        help=(
            "Token name to substitute in the --triage file. The actual "
            "match is the angle-bracketed form '<TOKEN>'. Required when "
            "--triage is given."
        ),
    )
    p_add.add_argument(
        "--commit",
        action="store_true",
        help=(
            "After a live (--no-dry-run) creation, append a record to "
            "additions/device_additions.jsonl in the gps-tos-corrections repo "
            "and git-commit it (the audit trail for device creations, "
            "symmetric with deletions/). Best-effort; never fails the create."
        ),
    )
    p_add.add_argument(
        "--note",
        default=None,
        help="Free-text reason stored in the --commit creation record.",
    )

    p_show = sub.add_parser(
        "show",
        help=(
            "Display everything TOS knows about one device: current "
            "attribute values, full attribute history, full parent "
            "(location/station) history."
        ),
    )
    p_show.add_argument(
        "id_entity",
        nargs="?",
        type=int,
        help=(
            "Device id_entity. May also be supplied as --id (matches "
            "the `tos audit show` calling convention). Mutually "
            "exclusive with --serial."
        ),
    )
    # Separate dest so argparse doesn't clobber `--id N` with the
    # positional's default=None during parsing. Merged into id_entity
    # in the dispatch handler below.
    p_show.add_argument(
        "--id",
        dest="id_flag",
        type=int,
        default=None,
        help=(
            "Alternative to the positional id_entity. Equivalent — "
            "`tos device show 16099` and `tos device show --id 16099` "
            "do the same thing. Provided so the same `--id N` syntax "
            "works across `tos audit show`, `tos device show`, and "
            "the drill-hint output of `tos station show`."
        ),
    )
    p_show.add_argument(
        "--serial",
        help=(
            "Look up by serial_number instead of id_entity. Requires "
            "--subtype to disambiguate."
        ),
    )
    p_show.add_argument(
        "--subtype",
        help=(
            "Required with --serial. TOS subtype code (gnss_receiver, "
            "antenna, radome, monument, ...)."
        ),
    )
    p_show.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_show.add_argument("--port", type=int, default=443)
    p_show.add_argument(
        "--json",
        action="store_true",
        help="Emit the raw entity history + parent_history as JSON.",
    )
    section_group = p_show.add_mutually_exclusive_group()
    section_group.add_argument(
        "--list",
        dest="section_list",
        action="store_true",
        help=(
            "Print only the parent (location/station) history section. "
            "Mirrors the TOS web UI 'Saga staðsetningar tækis' panel."
        ),
    )
    section_group.add_argument(
        "--attributes",
        dest="section_attributes",
        action="store_true",
        help=(
            "Print only the currently-open attributes table. Mirrors the "
            "TOS web UI 'Eiginleikar' panel."
        ),
    )
    section_group.add_argument(
        "--attributes-history",
        dest="section_attributes_history",
        action="store_true",
        help=(
            "Print only the full attribute history (open + closed periods, "
            "with date_to and datatype columns). Mirrors the TOS web UI "
            "'Saga eiginda tækis' panel."
        ),
    )
    p_show.add_argument(
        "--highlight-since",
        type=int,
        default=None,
        metavar="ID_AV",
        help=(
            "Flag attribute_value / id_connection rows whose id is above "
            "this threshold with a bold-magenta ★ marker. TOS exposes no "
            "created_at, so the id_attribute_value sequence is the only "
            "soft signal of write-recency. Useful for spotting "
            "after-the-fact back-fills (which date_from alone cannot "
            "reveal). Reasonable thresholds: the 2014-10-17 fleet "
            "bulk-load sits at id_av ≈ 32000-35000; per-session writes "
            "land 5-10k higher each year. See CLAUDE.md 'Retrospective "
            "writes' section + memory project_tos_retrospective_writes_provenance_gap."
        ),
    )
    p_show.add_argument(
        "--no-visits",
        dest="no_visits",
        action="store_true",
        help=(
            "Suppress the Recent vitjanir section. Default-on; this device's "
            "vitjanir surface alongside the attribute / parent-history panels."
        ),
    )
    add_attribute_filter_arguments(p_show)

    p_list = sub.add_parser(
        "list",
        help=(
            "List devices currently joined to a station (by marker) or "
            "to a location (by name, e.g. warehouse). Mirrors the TOS web "
            "UI's per-station device panel."
        ),
    )
    parent_group = p_list.add_mutually_exclusive_group(required=True)
    parent_group.add_argument(
        "--station",
        help="Station marker (e.g. SAVI). Case-insensitive.",
    )
    parent_group.add_argument(
        "--location",
        help=(
            "Location name (e.g. 'B9 - Kjallari - Jörð' for the bench "
            "warehouse). Exact match, case-sensitive."
        ),
    )
    p_list.add_argument(
        "--all",
        action="store_true",
        help=(
            "Include closed (historical) joins. Default shows only "
            "currently-open joins (devices presently at the parent). "
            "Implicitly enabled by --date."
        ),
    )
    add_device_filter_arguments(p_list)
    p_list.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_list.add_argument("--port", type=int, default=443)
    p_list.add_argument(
        "--json",
        action="store_true",
        help="Emit the device rows as JSON instead of a rendered table.",
    )

    p_del = sub.add_parser(
        "delete",
        help="Permanently delete a JOINLESS device entity (e.g. a dup husk).",
        description=(
            "Delete a device entity row from TOS. Destructive and "
            "IRREVERSIBLE. Refuses unless the entity exists, is a device "
            "subtype, and has NO joins (open or closed) — a device that is "
            "still joined to any station/warehouse must have its joins "
            "removed first (it is not an orphan husk).\n\n"
            "Mechanism (the TOS admin API has no cascade): deletes the "
            "entity's attribute_value rows, then the entity row. After "
            "--apply it RE-READS the entity and fails loudly if it still "
            "exists (the admin DELETE family has a silent-no-op history).\n\n"
            "Dry-run by default; pass --apply to commit. Canonical use: "
            "reclaim a duplicate-device husk surfaced by "
            "`tos audit duplicate-serials`, after its real history has been "
            "consolidated onto the canonical entity."
        ),
        epilog=(
            "Examples:\n"
            "  tos device delete --id 21602            # dry-run (default)\n"
            "  tos device delete --id 21602 --apply    # commit the deletion\n"
            "  tos device delete --id 21602 --apply --commit \\\n"
            "      --note 'dup husk of 5046K71747'     # + audit-log to corrections repo\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_del.add_argument(
        "--id",
        dest="id_entity",
        type=int,
        required=True,
        help="The id_entity to delete (explicit id only — never resolved by "
        "serial, since serial search is unreliable).",
    )
    p_del.add_argument(
        "--apply",
        action="store_true",
        help="Commit the deletion. Without this flag, the plan is shown but "
        "nothing is deleted (safe default).",
    )
    p_del.add_argument(
        "--force",
        action="store_true",
        help="Bypass the device-subtype guard (allow deleting a non-device "
        "subtype). The no-joins guard is NOT bypassable.",
    )
    p_del.add_argument(
        "--commit",
        action="store_true",
        help="After a confirmed deletion (--apply), append an audit record to "
        "the gps-tos-corrections repo (deletions/device_deletions.jsonl) and "
        "git-commit it, so destructive deletes leave a trail. Best-effort / "
        "non-fatal; never pushes.",
    )
    p_del.add_argument(
        "--note",
        default=None,
        help="Free-text reason stored in the --commit audit record (e.g. "
        "'dup husk of 5046K71747, consolidated onto dev 4909').",
    )
    p_del.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_del.add_argument("--port", type=int, default=443)
    p_del.add_argument(
        "--json", action="store_true", help="Emit a structured JSON summary."
    )

    p_merge = sub.add_parser(
        "merge",
        help="Merge a duplicate-device pair (two entities, one serial) into one.",
        description=(
            "Consolidate a duplicate-device pair surfaced by "
            "`tos audit duplicate-serials` — two TOS entities that share one "
            "serial because a station→station move created a new entity "
            "instead of moving the existing one. Grafts the loser (--from)'s "
            "station joins onto the survivor (--into), resolving the junction "
            "overlap at --at, back-dates the survivor's identity attributes if "
            "a grafted leg predates them, then DELETES the loser.\n\n"
            "Destructive and IRREVERSIBLE (deletes the loser entity). Refuses "
            "unless both exist and share serial + subtype. The merge is not "
            "atomic, so the loser deletion is LAST and conditional: survivor-"
            "side writes happen first and are re-read/verified, and the loser "
            "is purged only if that verifies — a survivor-side failure aborts "
            "without touching the loser (no data lost, re-runnable). Refuses if "
            "the projected survivor timeline still overlaps after --at.\n\n"
            "Dry-run by default; --apply commits. Warehouse (B9) and zero-"
            "duration loser joins are dropped (logged in the plan). Explicit "
            "ids only — never resolves by serial."
        ),
        epilog=(
            "Examples:\n"
            "  tos device merge --from 16358 --into 4910 --at 2019-08-09\n"
            "  tos device merge --from 16358 --into 4910 --at 2019-08-09 --apply --commit \\\n"
            "      --note '5048K71916 HOTJ+BRTT dup'\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_merge.add_argument(
        "--from",
        dest="from_id",
        type=int,
        required=True,
        help="The loser id_entity (its station history is grafted onto --into, "
        "then it is deleted).",
    )
    p_merge.add_argument(
        "--into",
        dest="into_id",
        type=int,
        required=True,
        help="The survivor id_entity (kept; gains the loser's station legs).",
    )
    p_merge.add_argument(
        "--at",
        default=None,
        help="Cutover date YYYY-MM-DD — the station-to-station hand-off that "
        "resolves the junction overlap. Required when the loser has station "
        "joins.",
    )
    p_merge.add_argument(
        "--apply", action="store_true", help="Commit the merge (default dry-run)."
    )
    p_merge.add_argument(
        "--force",
        action="store_true",
        help="Bypass the device-subtype guard. Serial/overlap guards are NOT "
        "bypassable.",
    )
    p_merge.add_argument(
        "--commit",
        action="store_true",
        help="After a confirmed merge, append an audit record to the "
        "gps-tos-corrections repo and git-commit it. Best-effort; never pushes.",
    )
    p_merge.add_argument(
        "--note", default=None, help="Free-text reason stored in the --commit record."
    )
    p_merge.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_merge.add_argument("--port", type=int, default=443)
    p_merge.add_argument(
        "--json", action="store_true", help="Emit a structured JSON summary."
    )

    p_find = sub.add_parser(
        "find",
        help=(
            "Locate every device entity carrying a serial via the global "
            "join index (the dup-guard) — reports create/move/reopen bucket."
        ),
        description=(
            "Walk the global join index and report every TOS device entity "
            "whose open serial matches --serial, its current parent, and "
            "join count, then classify into the create-vs-move-vs-reopen "
            "bucket every reconstruction must gate on. Unlike `tos device "
            "show --serial`, this does NOT use basic_search (which returns "
            "None for serials that exist → silent duplicate-mint); it reads "
            "every parent's joins directly. A 'not found' result while any "
            "parent failed to read is reported INCONCLUSIVE, never 'safe to "
            "create'."
        ),
        epilog=(
            "Examples:\n"
            "  tos device find --serial 3070340 --subtype gnss_receiver\n"
            "  tos device find --serial 5048K71916 --json\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_find.add_argument("--serial", required=True, help="Device serial to locate.")
    p_find.add_argument(
        "--subtype",
        choices=sorted(set(audit_mod.SUBTYPE_ALIASES)),
        help=(
            "Restrict matches to a TOS subtype (short alias or canonical, "
            "e.g. 'receiver' / 'gnss_receiver'). Omit to match any subtype."
        ),
    )
    p_find.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_find.add_argument("--port", type=int, default=443)
    p_find.add_argument(
        "--json",
        action="store_true",
        help="Emit a structured JSON summary instead of plain text.",
    )
    p_find.add_argument(
        "--no-progress",
        action="store_true",
        help="Suppress the stderr fleet-walk progress line.",
    )

    args = p.parse_args(argv)
    if args.action == "find":
        return _device_find_main(args)
    if args.action == "merge":
        return _device_merge_main(args)
    if args.action == "delete":
        return _device_delete_main(args)
    if args.action == "show":
        # Merge --id (id_flag) into id_entity so the downstream lookup
        # logic stays single-source. --id wins when both forms appear,
        # matching argparse's last-wins convention for repeated flags.
        if getattr(args, "id_flag", None) is not None:
            args.id_entity = args.id_flag
        return _device_show_main(args)
    if args.action == "list":
        return _device_list_main(
            args,
            predicate=(profile.admits_station if profile is not None else None),
        )
    if args.action != "add":
        p.error(f"unknown action: {args.action}")
        return 2

    # ---- Input validation ------------------------------------------------
    try:
        date_start = device_helpers.normalize_date_start(args.date_start)
    except ValueError as e:
        print(f"Invalid --date-start: {e}", file=sys.stderr)
        return 2

    cache = OwnersCache(args.owners_cache) if args.owners_cache else OwnersCache()
    known_owners = cache.load()
    if args.owner not in known_owners:
        print(
            f"Unknown owner: {args.owner!r}. "
            f"Run 'tos owners list' to see allowed values, or "
            f"'tos owners list --refresh' if you recently added one in TOS.",
            file=sys.stderr,
        )
        return 2

    try:
        igs_model = device_helpers.validate_model(args.subtype, args.model)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2

    required = device_helpers.build_required_attributes(
        serial=args.serial,
        model=igs_model,
        owner=args.owner,
        date_start=date_start,
    )
    optional = device_helpers.iter_optional_attributes(
        firmware=args.firmware,
        comment=args.comment,
        galvos=args.galvos,
    )

    # ---- Writer setup ----------------------------------------------------
    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    dry_run = not args.no_dry_run
    writer = TOSWriter(base_url=base_url, dry_run=dry_run)

    # ---- Create entity ---------------------------------------------------
    try:
        response = writer.create_device(args.subtype, required, force=args.force)
    except ValueError as e:
        msg = str(e)
        if "already exists" in msg and not args.force:
            print(f"{msg}\nPass --force to add the duplicate anyway.", file=sys.stderr)
        else:
            print(msg, file=sys.stderr)
        return 1

    # In dry-run, response is a DryRunResult (no id_entity). In live mode,
    # response is the TOS API dict containing id_entity for the new entity.
    id_entity = None
    if isinstance(response, dict):
        id_entity = response.get("id_entity")

    # ---- Location join (parent area entity → child device) --------------
    # Replaces the old "location as a free-text attribute on the device"
    # approach; physical placement in TOS is conveyed via entity_connection.
    if dry_run or id_entity is None:
        if not args.json:
            print(
                f"DRY RUN: would resolve location {args.location!r} → entity_id "
                f"and create entity_connection(parent=<area>, "
                f"child={id_entity if id_entity is not None else '<new>'}, "
                f"time_from={date_start})"
            )
        connection_response = {"location": args.location, "dry_run": True}
    else:
        try:
            connection_response = writer.connect_device_to_location(
                id_device=id_entity,
                location_name=args.location,
                date_start=date_start,
            )
        except ValueError as e:
            print(
                f"Device created (id_entity={id_entity}) but location join failed: {e}",
                file=sys.stderr,
            )
            return 1

    # ---- Optional attributes --------------------------------------------
    upsert_responses = []
    for code, value in optional:
        if dry_run or id_entity is None:
            print(
                f"DRY RUN: would upsert {code}={value!r} "
                f"from {date_start} on id_entity="
                f"{id_entity if id_entity is not None else '<new entity>'}"
            )
            upsert_responses.append({"code": code, "value": value, "dry_run": True})
        else:
            r = writer.upsert_attribute_value(
                id_entity, code=code, value=value, date_from=date_start
            )
            upsert_responses.append({"code": code, "value": value, "response": r})

    # ---- Summary ---------------------------------------------------------
    if args.json:
        import json as _json

        payload = {
            "subtype": args.subtype,
            "serial": args.serial,
            "model": igs_model,
            "owner": args.owner,
            "location": args.location,
            "date_start": date_start,
            "id_entity": id_entity,
            "dry_run": dry_run,
            "required_attributes": required,
            "optional_attributes": [{"code": c, "value": v} for c, v in optional],
            "upsert_results": upsert_responses,
            "location_connection": connection_response,
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        suffix = " (dry-run)" if dry_run else ""
        id_str = id_entity if id_entity is not None else "<would be assigned>"
        print(f"Created {args.subtype} serial={args.serial} id_entity={id_str}{suffix}")
        if not dry_run and isinstance(connection_response, dict):
            conn_id = connection_response.get("id_connection")
            if conn_id is not None:
                print(
                    f"Connected to location {args.location!r} (connection id={conn_id})"
                )

    # ---- Triage-file substitution -------------------------------------------
    # Operator UX: paste the just-created id_entity into a waiting triage
    # file in one shot, so the device-add → triage-edit handoff is
    # deterministic instead of a copy-paste step. Two modes:
    #   1. --triage PATH --placeholder TOKEN  → auto-substitute in-place
    #   2. neither flag  → print a sed hint the operator can run themselves
    if args.triage is not None or args.placeholder is not None:
        if args.triage is None or args.placeholder is None:
            print(
                "--triage and --placeholder must be used together",
                file=sys.stderr,
            )
            return 2
    if dry_run or id_entity is None:
        if args.triage is not None and not args.json:
            print(
                f"Triage update skipped: dry-run / no real id_entity "
                f"returned (use --no-dry-run to substitute "
                f"<{args.placeholder}> in {args.triage}).",
                file=sys.stderr,
            )
    elif args.triage is not None and args.placeholder is not None:
        try:
            result = _substitute_id_in_triage(args.triage, args.placeholder, id_entity)
        except OSError as e:
            print(
                f"Could not read triage file {args.triage}: {e}",
                file=sys.stderr,
            )
            return 1
        if result["count"] == 0:
            print(
                f"Triage update: placeholder {result['token']!r} not found "
                f"in {args.triage} (no changes written).",
                file=sys.stderr,
            )
        elif not args.json:
            n = result["count"]
            print(
                f"Updated {args.triage}: {result['token']} → {id_entity} "
                f"({n} replacement{'s' if n != 1 else ''})"
            )
    elif id_entity is not None and not args.json:
        # Hint mode (always-on) — operator didn't pass --triage; nudge
        # them with a sed line they can paste if they're working with a
        # waiting triage file.
        print(
            f"\nTip: to drop this id into a triage file, run:\n"
            f"  sed -i 's/<TOKEN>/{id_entity}/g' <triage-file>\n"
            f"(or pass --triage <file> --placeholder TOKEN to do it in one "
            f"shot next time)"
        )

    # ---- Creation audit log (gps-tos-corrections) ----------------------------
    # Symmetric with `tos device delete --commit`: record the creation in the
    # corrections repo so additions leave a trail like deletions do.
    if getattr(args, "commit", False) and not dry_run and id_entity is not None:
        audit = audit_log_device_creation(
            id_entity,
            subtype=args.subtype,
            serial=args.serial,
            model=igs_model,
            location=args.location,
            date_start=date_start,
            source="tos device add",
            note=getattr(args, "note", None),
        )
        if audit.get("logged") and not args.json:
            print(f"--commit: creation logged → {audit.get('log')}")
    return 0


def _audit_verify_from_rinex_main(args, client) -> int:
    """Handle ``tos audit verify-from-rinex --station X``.

    Thin CLI handler: delegates data collection to
    :func:`audit_verify_from_rinex.audit_station_verify_from_rinex`,
    then renders the report either as rich tables or as JSON.

    Exit codes:
      0 = clean (no brand transitions, no gaps, no actionable verdicts)
      1 = discrepancies surfaced (caller should review)
      2 = lookup / usage error (archive root missing, no timeline)
    """
    import json as _json

    from . import audit_verify_from_rinex as avfr_mod

    try:
        report = avfr_mod.audit_station_verify_from_rinex(
            client,
            args.station,
            archive_root=args.archive_root,
            min_gap_days=args.min_gap_days,
            # _gate_audit_station already resolved the marker; without this
            # the audit re-resolved it through an UNGATED path and reached
            # the right SOHO entity only by basic_search ordering luck.
            **(
                {"id_entity": args.id_entity}
                if getattr(args, "id_entity", None) is not None
                else {}
            ),
        )
    except FileNotFoundError as e:
        print(str(e), file=sys.stderr)
        return 2

    if report.timeline_count == 0:
        print(
            f"No archived data for station {args.station!r} under "
            f"{report.archive_root}",
            file=sys.stderr,
        )
        return 2

    if args.json:
        payload = {
            "station": report.station,
            "archive_root": str(report.archive_root),
            "timeline_count": report.timeline_count,
            "first": report.first_day,
            "last": report.last_day,
            "brand_runs": [
                {
                    "family": r.family,
                    "from": r.start.isoformat(),
                    "to": r.end.isoformat(),
                    "days": r.days,
                    "rinex_only_days": r.rinex_only_days,
                    "ambiguous": r.ambiguous,
                }
                for r in report.brand_runs
            ],
            "brand_transitions": [
                {
                    "date_before": t.date_before.isoformat(),
                    "date_after": t.date_after.isoformat(),
                    "family_before": t.family_before,
                    "family_after": t.family_after,
                }
                for t in report.brand_transitions
            ],
            "data_gaps": [
                {
                    "from": g.last_day_with_data.isoformat(),
                    "to": g.next_day_with_data.isoformat(),
                    "duration_days": g.duration_days,
                }
                for g in report.data_gaps
            ],
            "rinex_only_spans": [
                {
                    "from": s.start.isoformat(),
                    "to": s.end.isoformat(),
                    "days": s.days,
                }
                for s in report.rinex_only_spans
            ],
            "tos_receivers": [
                {
                    "id_entity": r.id_entity,
                    "serial": r.serial,
                    "model": r.model,
                    "time_from": r.time_from,
                    "time_to": r.time_to,
                    "id_connection": r.id_connection,
                    "expected_family": r.expected_family,
                    "status": r.status,
                    "detail": r.detail,
                }
                for r in report.receivers
            ],
            "current_receiver": (
                {
                    "status": report.current_receiver.status,
                    "detail": report.current_receiver.detail,
                    "rinex_type": report.current_receiver.rinex_type,
                    "rinex_serial": report.current_receiver.rinex_serial,
                    "rinex_firmware": report.current_receiver.rinex_firmware,
                    "rinex_install_date": report.current_receiver.rinex_install_date,
                    "tos_type": report.current_receiver.tos_type,
                    "tos_serial": report.current_receiver.tos_serial,
                    "tos_firmware": report.current_receiver.tos_firmware,
                    "tos_time_from": report.current_receiver.tos_time_from,
                    "suggested_command": report.current_receiver.suggested_command,
                }
                if report.current_receiver is not None
                else None
            ),
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 1 if report.has_findings else 0

    _print_rinex_audit_report(report, min_gap_days=args.min_gap_days)
    return 1 if report.has_findings else 0


def _print_rinex_audit_report(report, *, min_gap_days: float) -> None:
    """Render a :class:`StationRinexReport` as rich tables.

    Mirrors the byte-stable output of the pre-Phase-3 inline
    implementation: archive header, brand timeline table, brand
    transitions, data gaps, RINEX-only spans, TOS receiver joins
    cross-reference, and the bottom "Suggested ACTION lines" block.
    """
    from rich.console import Console
    from rich.table import Table

    console = Console()
    console.print(
        f"Station [bold]{report.station}[/bold] vs archive at "
        f"[cyan]{report.archive_root}[/cyan]"
    )
    console.print(
        f"  archived days: [bold]{report.timeline_count}[/bold]  |  "
        f"first: {report.first_day}  |  last: {report.last_day}"
    )

    if report.brand_runs:
        console.print()
        t_runs = Table(
            title=(
                "Archive brand timeline "
                "(rinex-only days absorbed into surrounding brand)"
            )
        )
        t_runs.add_column("family")
        t_runs.add_column("from")
        t_runs.add_column("to")
        t_runs.add_column("days", justify="right")
        t_runs.add_column("rinex-only inside", justify="right")
        for r in report.brand_runs:
            family_label = (
                f"[yellow]{r.family} (ambiguous)[/yellow]" if r.ambiguous else r.family
            )
            rinex_cell = str(r.rinex_only_days) if r.rinex_only_days else ""
            t_runs.add_row(
                family_label,
                str(r.start),
                str(r.end),
                str(r.days),
                rinex_cell,
            )
        console.print(t_runs)

    if report.brand_transitions:
        console.print()
        t_trans = Table(title="Brand transitions (real receiver swaps per archive)")
        t_trans.add_column("date_before")
        t_trans.add_column("family_before")
        t_trans.add_column("date_after")
        t_trans.add_column("family_after")
        for t in report.brand_transitions:
            t_trans.add_row(
                str(t.date_before),
                t.family_before,
                f"[yellow]{t.date_after}[/yellow]",
                f"[yellow]{t.family_after}[/yellow]",
            )
        console.print(t_trans)

    if report.data_gaps:
        console.print()
        t_gaps = Table(title=f"Data gaps ≥{min_gap_days} days")
        t_gaps.add_column("last day with data")
        t_gaps.add_column("next day with data")
        t_gaps.add_column("duration (days)", justify="right")
        for g in report.data_gaps:
            t_gaps.add_row(
                str(g.last_day_with_data),
                str(g.next_day_with_data),
                str(g.duration_days),
            )
        console.print(t_gaps)

    if report.rinex_only_spans:
        console.print()
        t_ronly = Table(
            title="RINEX-only spans (raw missing — possible data-loss windows)"
        )
        t_ronly.add_column("from")
        t_ronly.add_column("to")
        t_ronly.add_column("days", justify="right")
        for s in report.rinex_only_spans:
            t_ronly.add_row(str(s.start), str(s.end), str(s.days))
        console.print(t_ronly)

    if report.receivers:
        console.print()
        t_tos = Table(title="TOS receiver joins (all, incl. closed)")
        t_tos.add_column("id_entity", justify="right")
        t_tos.add_column("serial")
        t_tos.add_column("model")
        t_tos.add_column("time_from")
        t_tos.add_column("time_to")
        t_tos.add_column("verdict")
        _VERDICT_STYLE = {
            "ok": "green",
            "no_archive_coverage": "yellow",
            "unmapped_model": "dim",
            "rinex_only": "yellow",
            "late_start": "red",
            "early_end": "red",
            "join_too_wide": "red",
            "wrong_brand": "red",
        }
        for r in report.receivers:
            style = _VERDICT_STYLE.get(r.status, "white")
            verdict_text = f"[{style}]{r.status}[/{style}]: {r.detail}"
            t_tos.add_row(
                str(r.id_entity),
                str(r.serial or "?"),
                str(r.model or "?"),
                r.time_from or "?",
                r.time_to or "—",
                verdict_text,
            )
        console.print(t_tos)

        if report.suggested_actions:
            console.print()
            console.print(
                "[bold]Suggested ACTION lines for triage[/bold] "
                "(paste into a triage file then `tos audit apply`):"
            )
            for line in report.suggested_actions:
                console.print(f"  {line}")

    cr = report.current_receiver
    if cr is not None and cr.status != "ok":
        console.print()
        _CR_STYLE = {
            "type_mismatch": "red",
            "serial_mismatch": "red",
            "firmware_drift": "yellow",
            "no_open_join": "yellow",
            "no_rinex_receiver": "dim",
        }
        style = _CR_STYLE.get(cr.status, "white")
        console.print(
            f"[bold]Current receiver[/bold] (archive header vs TOS open join): "
            f"[{style}]{cr.status}[/{style}] — {cr.detail}"
        )
        if cr.suggested_command:
            console.print(
                "  Suggested fix — run MANUALLY after reviewing the date "
                "(RINEX install date is a proxy):"
            )
            console.print(f"    {cr.suggested_command}")


def _station_main(argv, profile=None):
    """Handle ``tos station <verb> <STN>`` — top-level station orchestration.

    Verbs:

      ``triage``  Run all audits + emit a single combined ACTION-style
                  triage file consumable by ``tos audit apply``. All
                  ACTION lines are commented out by default — operator
                  opts in via uncomment + edit.

      ``verify``  Re-run all audits as a pass/fail oracle. Exits 0 if
                  clean (no findings), 1 if findings remain, 2 if any
                  audit failed. Closes the ``apply → verify`` loop.

      ``show``    Display the station's current TOS state: identity,
                  open attribute periods, currently-joined child
                  devices. ``--all`` adds attribute history + closed
                  joins; ``--device`` delegates to ``tos device list``.

    Exit codes: 0 on success / clean, 1 on findings / lookup miss,
    2 on audit failure or usage error.
    """
    from pathlib import Path

    p = argparse.ArgumentParser(
        prog="tos station",
        description=(
            "Top-level station orchestration. Aggregates the individual "
            "audit verbs into single-command workflows.\n\n"
            "Verbs:\n"
            "  triage <STATION>    Run all audits + emit a combined "
            "triage file (commented ACTIONs)\n"
            "  verify <STATION>    Re-run audits; exit 0 clean / 1 "
            "findings / 2 failure\n"
            "  show <STATION>      Identity + open attributes + "
            "joined devices (--all adds history)\n\n"
            "Example workflow:\n"
            "  tos station triage HEDI                # generates "
            "hedi/hedi_audit_<DATE>.txt\n"
            "  $EDITOR <file>                         # uncomment / fill "
            "<FILL> placeholders\n"
            "  tos audit apply <file>                 # dry-run\n"
            "  tos audit apply <file> --apply         # commit\n"
            "  tos station verify HEDI                # confirm clean"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="verb", required=True)

    p_tri = sub.add_parser(
        "triage",
        help=(
            "Run all audits on a station + emit a single combined "
            "triage file. Suggested ACTION lines are commented out by "
            "default — operator opts in."
        ),
    )
    p_tri.add_argument("station", help="Station marker (e.g. HEDI) or name.")
    p_tri.add_argument(
        "--out",
        type=Path,
        default=None,
        help=(
            "Output path for the triage file. Default: "
            "<station>/<station>_audit_<YYYYMMDD>.txt "
            "(per-station subdirectory under the repo's `data/` "
            "convention)."
        ),
    )
    p_tri.add_argument(
        "--stdout",
        action="store_true",
        help="Print the triage file to stdout instead of writing to disk.",
    )
    p_tri.add_argument(
        "--include-closed",
        action="store_true",
        help=(
            "Also audit CLOSED-join (historical / decommissioned) devices, "
            "not just the currently-open ones. A retired receiver or antenna "
            "still appears in IGS site-log sections and in every RINEX header "
            "recorded while it was installed, so its missing attributes matter "
            "too. Applies to the missing-attributes audit."
        ),
    )
    _add_archive_arguments(p_tri)
    _add_coverage_arguments(p_tri)

    p_ver = sub.add_parser(
        "verify",
        help=(
            "Re-run all audits as a pass/fail oracle. Exits 0 clean, "
            "1 findings remain, 2 audit failure."
        ),
        description=(
            "Run every available audit (missing-attributes, "
            "attribute-dates) against the station and aggregate the "
            "pass/fail signal. Unlike `tos station triage`, this writes "
            "nothing to disk — it's the verify half of the "
            "apply → verify loop.\n\n"
            "Exit codes:\n"
            "  0  clean   — every audit ran and reported no violations\n"
            "  1  findings — at least one audit has surviving violations\n"
            "  2  failure  — at least one audit raised (e.g. TOS\n"
            "                lookup error, malformed catalog). Distinct\n"
            "                from `findings` so cron / CI can tell\n"
            "                'station needs work' from 'oracle broken'."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_ver.add_argument("station", help="Station marker (e.g. HEDI) or name.")
    p_ver.add_argument(
        "--suppressions",
        type=Path,
        default=None,
        help=(
            "Override the suppression file path. Each audit consults its "
            "own filename (attribute_dates.txt / missing_attributes.txt) "
            "in this directory if given."
        ),
    )
    p_ver.add_argument(
        "--no-suppressions",
        action="store_true",
        help=(
            "Bypass the per-audit SUPPRESS files entirely. Every rule "
            "hit is reported — useful to verify what a stale SUPPRESS "
            "line is hiding."
        ),
    )
    p_ver.add_argument(
        "--catalog",
        type=Path,
        default=None,
        help="Override the attribute-codes catalog path.",
    )
    p_ver.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_ver.add_argument(
        "--verbose",
        action="store_true",
        help=(
            "Pass --verbose through to the per-audit pretty-printers "
            "(SUPPRESS hints, anchor sources, silenced entries)."
        ),
    )
    p_ver.add_argument(
        "--include-closed",
        action="store_true",
        help=(
            "Also audit CLOSED-join (historical / decommissioned) devices, "
            "not just the currently-open ones. A retired receiver or antenna "
            "still appears in IGS site-log sections and in every RINEX header "
            "recorded while it was installed, so its missing attributes matter "
            "too. Applies to the missing-attributes audit."
        ),
    )
    _add_archive_arguments(p_ver)
    _add_coverage_arguments(p_ver)

    p_show = sub.add_parser(
        "show",
        help=(
            "Show a station's current TOS state: identity, open attribute "
            "periods, currently-joined child devices."
        ),
        description=(
            "Read-only station inspection. Modes:\n\n"
            "  (default)    identity + open attribute periods + "
            "currently-joined children + contacts\n"
            "  --all        adds closed attribute periods, a separate "
            "Past-devices table (closed joins), and a Device-attribute-"
            "history table (closed periods on currently-joined devices — "
            "firmware upgrades, status flips, etc.)\n"
            "  --attributes only the attribute periods (open by default; "
            "open + closed with --all). Suppresses joined-devices, "
            "contacts, and the drill hint.\n"
            "  --device     delegate to `tos device list --station "
            "<STN>` — convenience pass-through"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_show.add_argument("station", help="Station marker (e.g. HEDI) or name.")
    p_show.add_argument(
        "--all",
        dest="show_all",
        action="store_true",
        help=(
            "Include attribute history (closed periods), closed joins, "
            "and per-device closed attribute history. Without this flag "
            "only currently-open state is shown."
        ),
    )
    # --attributes and --device are mutually exclusive view modes:
    # one prints only attributes, the other delegates entirely to
    # `tos device list`.
    mode_group = p_show.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--attributes",
        dest="attributes_only",
        action="store_true",
        help=(
            "Only show the attribute periods (open by default; open + "
            "closed with --all). Suppresses joined-devices, contacts, "
            "and the drill hint. Mirrors `tos device show --attributes`."
        ),
    )
    mode_group.add_argument(
        "--device",
        dest="device_mode",
        action="store_true",
        help=(
            "Delegate to `tos device list --station <STN>`. With --all, "
            "passes --all through (closed joins included). Other show "
            "flags are ignored in this mode."
        ),
    )
    p_show.add_argument(
        "--no-visits",
        dest="no_visits",
        action="store_true",
        help=(
            "Suppress the Recent vitjanir section (aggregated from the "
            "station + currently-joined devices). Default-on."
        ),
    )
    p_show.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_show.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_show.add_argument("--port", type=int, default=443)

    p_rcv = sub.add_parser(
        "receivers",
        help=(
            "Reconstruct the receiver/firmware history from the RINEX archive "
            "(works on rinex-only spans the brand audit reads as ambiguous). "
            "Report-only — proposes install dates for TOS correction."
        ),
        description=(
            "Read the RINEX `REC # / TYPE / VERS` headers across the cold "
            "archive and print the receiver/firmware timeline: each segment's "
            "date span + type / serial / firmware. The most recent segment's "
            "start is the current-install-date proxy for `cfg replace-receiver` "
            "/ `reconcile --push-tos`. Unlike the brand audit (raw-extension "
            "based), this identifies the receiver even where only RINEX was "
            "archived. RINEX dates are a strong proxy, not gospel — review "
            "before writing TOS."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_rcv.add_argument("station", help="Station marker (e.g. OLKE).")
    p_rcv.add_argument(
        "--rate", default="15s_24hr", help="Archive rate dir (default: 15s_24hr)."
    )
    p_rcv.add_argument(
        "--json", action="store_true", help="Emit JSON instead of a table."
    )
    _add_archive_arguments(p_rcv)

    _add_station_set_parser(sub)
    _add_station_describe_parser(sub)
    _add_station_add_parser(sub)

    args = p.parse_args(argv)

    # The GPS gate, derived once. `tos` passes no profile and therefore no
    # predicate, which is what keeps its behaviour byte-identical; `tosGPS`
    # passes gps_profile(). Same seam as `_search_main(profile=...)` and
    # `_visit_main(profile=None)` already use.
    predicate = profile.admits_station if profile is not None else None

    if args.verb == "triage":
        return _station_triage_main(args, predicate=predicate)
    if args.verb == "verify":
        return _station_verify_main(args, predicate=predicate)
    if args.verb == "show":
        return _station_show_main(args, predicate=predicate)
    if args.verb == "receivers":
        return _station_receivers_main(args, predicate=predicate)
    if args.verb == "set":
        # A WRITE. Gated for the same reason the reads are, only more so:
        # writing the right value to the wrong station is the worst outcome
        # available here, not the most tolerable one.
        return _station_set_main(args, predicate=predicate)
    if args.verb == "describe":
        return _station_describe_main(args, predicate=predicate)
    if args.verb == "add":
        # The PROFILE, not the predicate: `station add` does not resolve an
        # existing station, it creates one, so what it needs from the profile
        # is the subtype to stamp — and the domain for its duplicate check
        # follows from that. See _station_add_main.
        return _station_add_main(args, profile=profile)

    return 2


def _instant(value: str) -> str:
    """``YYYY-MM-DD`` or ``YYYY-MM-DDTHH:MM:SS``: the time is kept unless it is
    midnight (a legacy ``"1993-06-08 00:00"`` stays a bare date).

    Cutting every date to the day put a new station's plate and fracture
    spacing at 00:00, hours BEFORE its own date_start (SVHC 2026-12-10:
    station 14:34:12, attributes 00:00:00).
    """
    from datetime import datetime as _dt

    v = value.strip().replace(" ", "T")
    if len(v) <= 10:
        return v
    try:
        d = _dt.fromisoformat(v)
    except ValueError:
        return v[:10]
    if (d.hour, d.minute, d.second) == (0, 0, 0):
        return d.date().isoformat()
    return d.replace(tzinfo=None, microsecond=0).isoformat()


def _station_date_start(client, station_id: int) -> Optional[str]:
    """The station's ``date_start`` (see :func:`_instant`), or None."""
    hist = client.get_entity_history(station_id) or {}
    for a in hist.get("attributes") or []:
        if a.get("code") == "date_start":
            v = (a.get("value") or "").strip()
            if v:
                return _instant(v)
    return None


def _station_set_attribute(
    *,
    station: str,
    code: str,
    value: str,
    date: Optional[str],
    client,
    writer,
    predicate=None,
) -> int:
    """Write one station attribute (idempotent), defaulting the date to
    the station's ``date_start``. Returns an exit code.

    An existing OPEN value with identical content is a no-op; a different
    open value is PATCHed in place; an absent code is ADDed open.
    """
    station_id = _resolve_parent_id(client, station_marker=station, predicate=predicate)
    if station_id is None:
        print(f"tos station: no station with marker {station!r}", file=sys.stderr)
        return 2

    date = date or _station_date_start(client, station_id) or "now"
    if date != "now":
        date = _instant(date)

    existing = writer.get_attribute_values(station_id, code)
    open_row = next((a for a in existing if not a.get("date_to")), None)

    if open_row is not None and str(open_row.get("value") or "") == value:
        print(
            f"no-op: {station} {code} already {value!r} "
            f"(open since {(open_row.get('date_from') or '')[:10]})"
        )
        return 0

    if open_row is not None:
        id_av = open_row.get("id_attribute_value")
        if id_av is None:
            print(
                f"tos station: existing {code} row on {station} has no "
                "id_attribute_value (partial payload)",
                file=sys.stderr,
            )
            return 2
        if writer.dry_run:
            print(
                f"DRY RUN: would PATCH {code} on {station} "
                f"(id_entity={station_id}) value → {value!r}"
            )
        else:
            writer.patch_attribute_value(int(id_av), value=value)
            print(f"PATCHed {code}={value!r} on {station} (id_entity={station_id})")
        return 0

    if writer.dry_run:
        print(
            f"DRY RUN: would add {code}={value!r} on {station} "
            f"(id_entity={station_id}, date_from={date})"
        )
    else:
        writer.add_attribute_value(station_id, code, value, date)
        print(
            f"added {code}={value!r} on {station} (id_entity={station_id}, date_from={date})"
        )
    return 0


def _add_station_set_parser(sub) -> None:
    """Register ``tos station set <STN> <code> <value>`` — write one attribute."""
    p_set = sub.add_parser(
        "set",
        help="Write one station attribute (e.g. 'tos station set AUST description '…'').",
        description=(
            "Write a single station attribute. Dates from the station's "
            "``date_start`` by default (--date overrides). Idempotent: an "
            "existing open value with the same content is a no-op; a "
            "different open value is patched in place. Dry-run by default."
        ),
    )
    p_set.add_argument("station", help="Station marker (e.g. AUST).")
    p_set.add_argument(
        "code", help="Attribute code (e.g. description, inscription, note)."
    )
    p_set.add_argument(
        "value", help="Attribute value (quote it if it contains spaces)."
    )
    _add_station_write_arguments(p_set)


def _add_station_describe_parser(sub) -> None:
    """Register ``tos station describe <STN>`` — sugar for ``set description``."""
    p_desc = sub.add_parser(
        "describe",
        help="Write a station's description (sugar for 'set description').",
        description=(
            "Write the station ``description`` attribute from --text, --file, "
            "or stdin. Dates from the station's ``date_start`` by default."
        ),
    )
    p_desc.add_argument("station", help="Station marker (e.g. AUST).")
    p_desc.add_argument(
        "--text",
        dest="text",
        default=None,
        help="Description text (inline).",
    )
    p_desc.add_argument(
        "--file",
        dest="file",
        default=None,
        help="Read the description from a UTF-8 text file.",
    )
    _add_station_write_arguments(p_desc)


def _add_station_write_arguments(p) -> None:
    """Shared --date / --no-dry-run / --server / --port flags for station writes."""
    p.add_argument(
        "--date",
        default=None,
        metavar="YYYY-MM-DD[THH:MM:SS]",
        help="Date the value from; a time is kept (default: the station's "
        "date_start, with its time).",
    )
    p.add_argument(
        "--no-dry-run",
        action="store_true",
        help="Commit the write (default is dry-run).",
    )
    p.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p.add_argument("--port", type=int, default=443)


def _station_set_main(args, *, predicate=None) -> int:
    """``tos station set <STN> <code> <value>`` — write one station attribute."""
    from .api.tos_client import TOSClient
    from .api.tos_writer import TOSWriter

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    client = TOSClient(base_url=base_url)
    writer = TOSWriter(base_url=base_url, dry_run=not args.no_dry_run)
    return _station_set_attribute(
        station=args.station,
        code=args.code,
        value=args.value,
        date=args.date,
        client=client,
        writer=writer,
        predicate=predicate,
    )


def _station_describe_main(args, *, predicate=None) -> int:
    """``tos station describe <STN>`` — write the ``description`` attribute."""
    from .api.tos_client import TOSClient
    from .api.tos_writer import TOSWriter

    if args.file:
        try:
            value = Path(args.file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"tos station describe: {exc}", file=sys.stderr)
            return 2
    elif args.text is not None:
        value = args.text
    else:
        value = sys.stdin.read().strip()

    if not value:
        print(
            "tos station describe: empty description — pass --text, --file, "
            "or pipe text on stdin",
            file=sys.stderr,
        )
        return 2

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    client = TOSClient(base_url=base_url)
    writer = TOSWriter(base_url=base_url, dry_run=not args.no_dry_run)
    return _station_set_attribute(
        station=args.station,
        code="description",
        value=value,
        date=args.date,
        client=client,
        writer=writer,
        predicate=predicate,
    )


def _add_station_add_parser(sub) -> None:
    """Register ``tos station add`` — create a geophysical station + site-join.

    Creates the ``geophysical`` station shell (required attributes from the
    catalog, operator-overridable defaults), find-or-creates its ``land`` site
    (see :mod:`tostools.location`), and joins the two. Devices are added
    afterwards via ``tos device add`` + ``create-join`` (station-shell only —
    see docs/architecture/station-location-add.md).
    """
    p_add = sub.add_parser(
        "add",
        help=(
            "Create a geophysical station (shell) + find-or-create its land "
            "site + join them. Dry-run by default."
        ),
        description=(
            "Create a new GPS station entity and attach it to its land site.\n\n"
            "Must-provide attributes (no catalog default): --marker, --name, "
            "--lat, --lon, --altitude, --date-start, --continuity.\n"
            "Required under `tos`: --subtype — the geophysical domain holds "
            "'GPS stöð', 'SIL stöð', 'DOAS' and 'Multigas', so it is not "
            "guessed. `tosGPS station add` supplies 'GPS stöð' for you.\n"
            "Catalog-defaulted (override if needed): --operational-class, "
            "--geological-characteristic, --is-near-fault-zones, "
            "--bedrock-condition, --bedrock-type, --in-network-epos.\n\n"
            "Location: by default the site is found-or-created by name "
            "(--name); the station's own coordinates seed a new site. Use "
            "--location-id to attach to a specific existing site, or "
            "--create-location to require a fresh one."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # --- must-provide (no catalog default) ---
    p_add.add_argument(
        "--marker", required=True, help="4-char RINEX marker, e.g. HEDI."
    )
    p_add.add_argument(
        "--name", required=True, help="Station name, e.g. 'Héðinshöfði'."
    )
    p_add.add_argument("--lat", required=True, help="Latitude, decimal degrees.")
    p_add.add_argument("--lon", required=True, help="Longitude, decimal degrees.")
    p_add.add_argument("--altitude", required=True, help="Altitude, metres.")
    p_add.add_argument(
        "--date-start",
        required=True,
        help="Station start date (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS); the "
        "date_from for every attribute and the site join.",
    )
    p_add.add_argument(
        "--continuity",
        required=True,
        help="Measurement continuity, e.g. 'continuous' or 'campaign'.",
    )
    # --- catalog-defaulted (override only) ---
    p_add.add_argument(
        "--subtype",
        default=None,
        help=(
            "Station kind — REQUIRED under `tos`. The geophysical domain holds "
            "several: 'GPS stöð', 'SIL stöð', 'DOAS', 'Multigas'. `tosGPS` "
            "supplies 'GPS stöð' automatically, so pass this only with `tos`."
        ),
    )
    p_add.add_argument(
        "--operational-class", default=None, help="Operational class (default: 'B')."
    )
    p_add.add_argument(
        "--geological-characteristic",
        default=None,
        help="Geological characteristic (default: 'bedrock').",
    )
    p_add.add_argument(
        "--is-near-fault-zones",
        default=None,
        help="Near fault zones (default: 'yes').",
    )
    p_add.add_argument(
        "--bedrock-condition",
        default=None,
        help="Bedrock condition (default: 'weathered').",
    )
    p_add.add_argument(
        "--bedrock-type", default=None, help="Bedrock type (default: 'igneous')."
    )
    p_add.add_argument(
        "--in-network-epos", default=None, help="In EPOS network (default: 'nei')."
    )
    # --- location resolution (find-or-create) ---
    loc_group = p_add.add_mutually_exclusive_group()
    loc_group.add_argument(
        "--location-id",
        type=int,
        default=None,
        help="Attach to this existing `land` site id_entity (must be a land "
        "entity). Skips find-or-create.",
    )
    loc_group.add_argument(
        "--location-name",
        default=None,
        help="Site name to find-or-create (default: --name).",
    )
    p_add.add_argument(
        "--create-location",
        action="store_true",
        help="Require a FRESH site: error if a site with the resolved name "
        "already exists (instead of reusing it).",
    )
    # --- common ---
    p_add.add_argument(
        "--force",
        action="store_true",
        help=(
            "Create the station even though a station of the SAME domain "
            "already carries this marker. Rarely right: the result is a real "
            "within-domain duplicate, which makes every marker lookup "
            "ambiguous. Warns in detail before proceeding."
        ),
    )
    p_add.add_argument(
        "--no-dry-run",
        action="store_true",
        help="Commit the writes. Without this flag, payloads are logged only.",
    )
    p_add.add_argument(
        "--json", action="store_true", help="Emit a structured JSON summary."
    )
    p_add.add_argument(
        "--triage",
        type=Path,
        default=None,
        help="Substitute the new station id_entity into a triage file "
        "in-place (requires --placeholder).",
    )
    p_add.add_argument(
        "--placeholder",
        help="Token name to substitute in --triage (matched as '<TOKEN>'). "
        "Required when --triage is given.",
    )
    p_add.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_add.add_argument("--port", type=int, default=443)


def _station_triage_main(args, *, predicate=None) -> int:
    """Generate and write a combined triage file for one station."""
    from .api.tos_client import TOSClient
    from .station_triage import (
        default_triage_path,
        format_station_triage,
        generate_station_triage,
    )

    client = TOSClient()
    # Resolve station.info HERE so the combined triage gets the same field-record
    # oracle as `tos audit missing-attributes`. Without this the station triage
    # never consulted it and every suggested antenna height became <FILL_VALUE>.
    from .standards.gamit_station_info import resolve_for_audit

    _si, _si_note = resolve_for_audit(getattr(args, "station_info", None))
    ok, _gated_id = _gated_station_id(client, args.station, predicate)
    if not ok:
        return 2
    report = generate_station_triage(
        args.station,
        client=client,
        predicate=predicate,
        id_entity=_gated_id,
        with_archive=getattr(args, "with_archive", False),
        archive_root=getattr(args, "archive_root", None),
        min_gap_days=getattr(args, "archive_min_gap_days", 30.0),
        with_coverage=getattr(args, "with_coverage", False),
        coverage_since=getattr(args, "coverage_since", None),
        coverage_window_days=getattr(args, "coverage_window_days", 7),
        include_closed=getattr(args, "include_closed", False),
        station_info_path=(_si.path if _si is not None else None),
        station_info_note=_si_note,
    )
    if _si is None and _si_note:
        print(f"⚠️  {_si_note}", file=sys.stderr)
    elif _si is not None:
        print(
            f"{'⚠️  ' if _si.is_snapshot else ''}station.info: {_si.describe()}",
            file=sys.stderr,
        )
    rendered = format_station_triage(report)

    if args.stdout:
        print(rendered, end="")
        return 0

    # Land in the gps-tos-corrections repo — the canonical, versioned home for
    # triage files — NOT the current working directory. `default_triage_path`
    # falls back to CWD when given no base_dir, which meant running this from a
    # sibling checkout scattered `data/triage/<stn>/` trees into whatever repo
    # you happened to be standing in (it left an untracked `data/` in the
    # receivers working tree). The fleet path already resolved
    # `tos_corrections_dir()`; this is the single-station path catching up so
    # both write to the same place.
    if args.out:
        out_path = Path(args.out)
    else:
        from .archive import tos_corrections_dir

        out_path = default_triage_path(args.station, base_dir=tos_corrections_dir())
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")

    print(
        f"Wrote triage file: {out_path}\n"
        f"  station_id: {report.station_id}\n"
        f"  findings:   {report.total_findings}\n"
        f"\n"
        f"Next:\n"
        f"  $EDITOR {out_path}\n"
        f"  tos audit apply {out_path}            # dry-run\n"
        f"  tos audit apply {out_path} --apply    # commit"
    )
    return 0


def _station_receivers_main(args, *, predicate=None) -> int:
    """`tos station receivers <STN>` — RINEX-header receiver/firmware timeline."""
    from .receiver_timeline import build_receiver_timeline, current_install

    station = args.station.upper()
    if predicate is not None:
        # Archive-only verb — it never reads TOS otherwise. This lookup
        # exists so a non-GPS marker is not answered with "no archived RINEX
        # found", which is true but says nothing. It honours --server/--port
        # like every other TOS read here; the previous bare TOSClient()
        # ignored them, and on an unreachable TOS returned None and let the
        # verb proceed ungated.
        from .api.tos_client import TOSClient

        _scheme = "https" if getattr(args, "port", 443) == 443 else "http"
        _base = (
            f"{_scheme}://{args.server}:{getattr(args, 'port', 443)}/tos/internal"
            if getattr(args, "server", None)
            else None
        )
        _client = TOSClient(base_url=_base) if _base else TOSClient()
        if (
            _resolve_parent_id(_client, station_marker=station, predicate=predicate)
            is None
        ):
            print(
                f"tos station: no GPS station with marker {station!r}",
                file=sys.stderr,
            )
            return 1
    timeline = build_receiver_timeline(
        station,
        root=getattr(args, "archive_root", None),
        rate=getattr(args, "rate", "15s_24hr"),
    )
    if not timeline:
        print(f"{station}: no archived RINEX found")
        return 1

    if getattr(args, "json", False):
        import json

        print(
            json.dumps(
                [
                    {
                        "start": s.start.isoformat(),
                        "end": s.end.isoformat(),
                        "type": s.header.rtype,
                        "serial": s.header.serial,
                        "firmware": s.header.firmware,
                    }
                    for s in timeline
                ],
                indent=2,
            )
        )
        return 0

    print(f"=== {station} receiver history (from RINEX headers) ===")
    for s in timeline:
        print(
            f"  {s.start.isoformat()} .. {s.end.isoformat()}  "
            f"{(s.header.rtype or '?'):<16} "
            f"sn={(s.header.serial or '?'):<14} fw={s.header.firmware or '?'}"
        )
    cur = current_install(timeline)
    if cur:
        print(
            f"\ncurrent: {cur.header.rtype} (sn {cur.header.serial}) — "
            f"archive install-date proxy {cur.start.isoformat()}. "
            "Review before any TOS write (cfg replace-receiver / reconcile --push-tos)."
        )
    return 0


def _station_verify_main(args, *, predicate=None) -> int:
    """Run every audit against a station; exit 0 clean / 1 findings / 2 failure.

    Reuses :func:`generate_station_triage` as the aggregator — the same
    sub-report objects (with ``notes`` for failures) feed both the
    triage renderer and this oracle. Output reuses the per-audit
    pretty-printers in pretty mode and the per-audit ``_to_dict``
    serializers in JSON mode.
    """
    import json as _json

    from .api.tos_client import TOSClient
    from .station_triage import generate_station_triage

    client = TOSClient()
    ok, _gated_id = _gated_station_id(client, args.station, predicate)
    if not ok:
        return 2
    report = generate_station_triage(
        args.station,
        client=client,
        predicate=predicate,
        id_entity=_gated_id,
        use_suppressions=not args.no_suppressions,
        suppressions_path=args.suppressions,
        catalog_path=args.catalog,
        with_archive=getattr(args, "with_archive", False),
        archive_root=getattr(args, "archive_root", None),
        min_gap_days=getattr(args, "archive_min_gap_days", 30.0),
        with_coverage=getattr(args, "with_coverage", False),
        coverage_since=getattr(args, "coverage_since", None),
        coverage_window_days=getattr(args, "coverage_window_days", 7),
        include_closed=getattr(args, "include_closed", False),
    )

    # Status + exit code from the canonical oracle definitions —
    # same mapping as `tos fleet status` so the two verbs cannot
    # drift on what "clean" / "findings" / "failed" mean.
    from .station_triage import (
        STATUS_EXIT_CODE,
        STATUS_MARK,
        classify_station_triage,
    )

    status = classify_station_triage(report)
    exit_code = STATUS_EXIT_CODE[status]

    if args.json:
        audits_payload: Dict[str, Any] = {
            "missing_attributes": (
                _missing_attributes_report_to_dict(report.missing)
                if report.missing is not None
                else None
            ),
            "attribute_dates": (
                _attribute_date_report_to_dict(report.dates)
                if report.dates is not None
                else None
            ),
        }
        if getattr(args, "with_archive", False):
            # Only surface the slot when the operator opted in — keeps
            # the default payload shape unchanged.
            audits_payload["verify_from_rinex"] = (
                _rinex_report_to_dict(report.rinex)
                if report.rinex is not None
                else None
            )
        payload: Dict[str, Any] = {
            "station": report.station,
            "station_id": report.station_id,
            "status": status,
            "exit_code": exit_code,
            "audits": audits_payload,
            "device_conflicts": list(report.device_conflicts),
            "notes": list(report.notes),
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
        return exit_code

    # ---- Pretty text output ----
    marker = STATUS_MARK[status]
    summary_bits: List[str] = []
    if report.missing is not None:
        summary_bits.append(
            f"missing-attributes: {len(report.missing.violations)} violation(s)"
        )
    else:
        summary_bits.append("missing-attributes: (failed)")
    if report.dates is not None:
        summary_bits.append(
            f"attribute-dates: {len(report.dates.violations)} violation(s)"
        )
    else:
        summary_bits.append("attribute-dates: (failed)")
    if getattr(args, "with_archive", False):
        if report.rinex is not None:
            summary_bits.append(
                f"verify-from-rinex: {report.rinex.finding_count} finding(s)"
            )
        else:
            summary_bits.append("verify-from-rinex: (failed)")
    summary_bits.append(
        f"device-conflicts: {len(report.device_conflicts)} duplicate open singular"
    )

    print(
        f"VERIFY {report.station} (id_entity={report.station_id}): "
        f"{marker} {status} — {report.total_findings} finding(s)"
    )
    for bit in summary_bits:
        print(f"  {bit}")

    if report.device_conflicts:
        print()
        print("Device-graph conflicts (invalid TOS state):")
        for c in report.device_conflicts:
            print(f"  ✗ {c}")

    if report.notes:
        print()
        print("Audit failures:")
        for note in report.notes:
            print(f"  ‽ {note}")

    if report.missing is not None and report.missing.violations:
        print()
        _print_missing_attributes_report(report.missing, verbose=args.verbose)
    if report.dates is not None and report.dates.violations:
        print()
        _print_attribute_date_report(report.dates, verbose=args.verbose)
    if report.rinex is not None and report.rinex.has_findings:
        print()
        _print_rinex_audit_report(
            report.rinex,
            min_gap_days=getattr(args, "archive_min_gap_days", 30.0),
        )

    return exit_code


def _rinex_report_to_dict(report) -> Dict[str, Any]:
    """JSON-serializable view of a :class:`StationRinexReport`.

    Mirrors the shape ``tos audit verify-from-rinex --json`` emits, so
    consumers of ``tos station verify --with-archive --json`` see a
    familiar payload nested under ``audits.verify_from_rinex``.
    """
    return {
        "station": report.station,
        "station_id": report.station_id,
        "archive_root": str(report.archive_root),
        "timeline_count": report.timeline_count,
        "first": report.first_day,
        "last": report.last_day,
        "brand_transitions": [
            {
                "date_before": t.date_before.isoformat(),
                "date_after": t.date_after.isoformat(),
                "family_before": t.family_before,
                "family_after": t.family_after,
            }
            for t in report.brand_transitions
        ],
        "data_gaps": [
            {
                "from": g.last_day_with_data.isoformat(),
                "to": g.next_day_with_data.isoformat(),
                "duration_days": g.duration_days,
            }
            for g in report.data_gaps
        ],
        "tos_receivers": [
            {
                "id_entity": r.id_entity,
                "serial": r.serial,
                "model": r.model,
                "time_from": r.time_from,
                "time_to": r.time_to,
                "status": r.status,
                "detail": r.detail,
            }
            for r in report.receivers
        ],
        "suggested_actions": list(report.suggested_actions),
        "current_receiver": (
            {
                "status": report.current_receiver.status,
                "detail": report.current_receiver.detail,
                "rinex_type": report.current_receiver.rinex_type,
                "rinex_serial": report.current_receiver.rinex_serial,
                "rinex_firmware": report.current_receiver.rinex_firmware,
                "rinex_install_date": report.current_receiver.rinex_install_date,
                "tos_type": report.current_receiver.tos_type,
                "tos_serial": report.current_receiver.tos_serial,
                "tos_firmware": report.current_receiver.tos_firmware,
                "tos_time_from": report.current_receiver.tos_time_from,
                "suggested_command": report.current_receiver.suggested_command,
            }
            if report.current_receiver is not None
            else None
        ),
    }


def _station_show_main(args, *, predicate=None) -> int:
    """Display a station's current TOS state.

    Default view: identity + open attribute periods + currently-joined
    children. ``--all`` extends to attribute history + closed joins.
    ``--device`` short-circuits to ``tos device list --station <STN>``.
    """
    import json as _json
    from types import SimpleNamespace

    from rich.console import Console

    from .api.tos_client import TOSClient
    from .devices import open_attribute

    # --device delegates straight to the device-list handler. Build the
    # namespace it expects (matches the parser in `tos device list`).
    if args.device_mode:
        delegated = SimpleNamespace(
            station=args.station,
            location=None,
            all=args.show_all,
            date=None,
            subtype=None,
            model=None,
            status=None,
            serial=None,
            json=args.json,
            server=args.server,
            port=args.port,
        )
        # The predicate rides along: `station show VLFS --device` used to
        # print zero devices and exit 0 — the vacuous pass, on the very verb
        # the gate is supposed to cover.
        return _device_list_main(delegated, predicate=predicate)

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    client = TOSClient(base_url=base_url)

    station_id = _resolve_parent_id(
        client, station_marker=args.station, predicate=predicate
    )
    if station_id is None:
        print(
            f"No station found for marker {args.station!r}",
            file=sys.stderr,
        )
        return 1

    history = client.get_entity_history(station_id)
    if not history:
        print(
            f"Station id_entity={station_id} returned no history payload",
            file=sys.stderr,
        )
        return 1

    station_name = open_attribute(history, "name")
    marker = open_attribute(history, "marker")
    include_closed = args.show_all
    attributes_only = getattr(args, "attributes_only", False)

    # In attributes-only mode we skip the child-device enumeration
    # entirely (one HTTP per child × <up to 10 children>) since
    # nothing downstream uses it. Saves real time on a slow link.
    children_rows: List[Dict[str, Any]] = []
    child_histories: Dict[int, Dict[str, Any]] = {}
    open_rows: List[Dict[str, Any]] = []
    closed_rows: List[Dict[str, Any]] = []
    contacts: List[Dict[str, Any]] = []

    if not attributes_only:
        children_conns = history.get("children_connections") or []
        if not include_closed:
            active_conns = [c for c in children_conns if c.get("time_to") is None]
        else:
            active_conns = children_conns

        for conn in active_conns:
            child_id_raw = conn.get("id_entity_child")
            if child_id_raw is None:
                continue
            try:
                child_id = int(child_id_raw)
            except (TypeError, ValueError):
                continue
            child = client.get_entity_history(child_id) or {}
            child_histories[child_id] = child
            children_rows.append(
                {
                    "id_entity": child_id,
                    "subtype": child.get("code_entity_subtype") or "?",
                    "serial": open_attribute(child, "serial_number") or "?",
                    "model": open_attribute(child, "model") or "?",
                    "status": open_attribute(child, "status") or "—",
                    "time_from": conn.get("time_from") or "?",
                    "time_to": conn.get("time_to"),
                    "id_connection": conn.get("id_entity_connection") or conn.get("id"),
                }
            )

        open_rows = sorted(
            (r for r in children_rows if r["time_to"] is None),
            key=_device_row_sort_key,
        )
        closed_rows = sorted(
            (r for r in children_rows if r["time_to"] is not None),
            key=_device_row_sort_key,
        )

        # Station contacts (owner / operator / point-of-contact). The
        # endpoint returns an empty list when none are mapped, which the
        # renderer surfaces as a single-line "(none)" placeholder.
        try:
            contacts = client.get_contacts(station_id) or []
        except Exception as exc:  # noqa: BLE001
            print(
                f"warning: get_contacts({station_id}) failed: {exc}",
                file=sys.stderr,
            )
            contacts = []

    # Aggregate vitjanir from the station + currently-joined devices.
    # Forward-compatible with Phase C (lifecycle tracker): when device-
    # attached vitjanir start landing on GPS receivers / antennas, they
    # surface here automatically without an additional roundtrip beyond
    # the per-child loop already done above. Each row gets a
    # ``__source_label`` field so the renderer can show attribution
    # ("station HEDI" vs "device 4830 (gnss_receiver)").
    aggregated_visits: List[Dict[str, Any]] = []
    no_visits = bool(getattr(args, "no_visits", False))
    if not attributes_only and not no_visits:
        try:
            station_visits = client.list_maintenance_visits(station_id) or []
        except Exception as exc:  # noqa: BLE001
            print(
                f"warning: list_maintenance_visits({station_id}) failed: {exc}",
                file=sys.stderr,
            )
            station_visits = []
        station_label_compact = marker or station_name or f"id={station_id}"
        for v in station_visits:
            v_copy = dict(v)
            v_copy["__source_label"] = f"station {station_label_compact}"
            v_copy["__source_kind"] = "station"
            v_copy["__source_id"] = station_id
            aggregated_visits.append(v_copy)
        # Currently-joined children only — closed joins' visits are out
        # of scope for the "what's going on at this station now" view.
        for row in open_rows:
            child_id = row["id_entity"]
            try:
                child_visits = client.list_maintenance_visits(child_id) or []
            except Exception as exc:  # noqa: BLE001
                print(
                    f"warning: list_maintenance_visits({child_id}) failed: {exc}",
                    file=sys.stderr,
                )
                child_visits = []
            child_label = f"device {child_id} ({row['subtype']})"
            for v in child_visits:
                v_copy = dict(v)
                v_copy["__source_label"] = child_label
                v_copy["__source_kind"] = "device"
                v_copy["__source_id"] = child_id
                aggregated_visits.append(v_copy)

    if args.json:
        payload = {
            "id_entity": station_id,
            "marker": marker,
            "name": station_name,
            "subtype": history.get("code_entity_subtype"),
            "include_closed": include_closed,
            "attributes_only": attributes_only,
            "history": history if include_closed else None,
            "children": children_rows,
            "children_open": open_rows,
            "children_closed": closed_rows if include_closed else [],
            "contacts": contacts,
            "visits": aggregated_visits,
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    console = Console()
    _render_station_show_header(console, history, station_id)

    console.print()
    _render_show_open_attributes(
        console,
        history,
        args=None,
        priority_codes=_STATION_ATTRIBUTE_DISPLAY_ORDER,
        colorize_values=True,
    )

    if include_closed:
        console.print()
        _render_show_attribute_history(
            console,
            history,
            args=None,
            closed_only=True,
            priority_codes=_STATION_ATTRIBUTE_DISPLAY_ORDER,
            colorize_values=True,
        )

    # --attributes short-circuits everything below: no devices, no
    # contacts, no drill hint. Operator opted into a focused view.
    if attributes_only:
        return 0

    parent_label = marker or station_name or str(station_id)

    console.print()
    _render_joined_devices_table(
        console,
        open_rows,
        title=f"Joined devices — {len(open_rows)} open join(s) at {parent_label}",
        empty_note="(no currently-open joins)",
    )

    if include_closed:
        console.print()
        _render_joined_devices_table(
            console,
            closed_rows,
            title=(
                f"Past devices — {len(closed_rows)} closed join(s) at {parent_label}"
            ),
            empty_note="(no closed joins)",
        )

        # Per-currently-joined-device closed attribute periods.
        # Surfaces firmware bumps, status transitions, and any other
        # attribute history that affected the station while a given
        # device was deployed — the operational "what changed?" view.
        console.print()
        _render_device_attribute_history(console, open_rows, child_histories)

    console.print()
    _render_station_contacts(console, contacts)

    if not no_visits:
        visible_visits, hidden = _trim_visits_for_show(
            aggregated_visits, show_all=include_closed
        )
        console.print()
        console.print(
            f"Recent vitjanir — {len(visible_visits)} record(s) "
            f"(aggregated from station + {len(open_rows)} joined device(s))"
        )
        if hidden:
            console.print(
                f"  [dim]({hidden} more closed — use --all to see them)[/dim]"
            )
        _render_visits_table(
            console,
            visible_visits,
            title="",
            source_label_col="source",
        )
        if aggregated_visits:
            sample_id = visible_visits[0].get("id") if visible_visits else None
            if sample_id:
                console.print(
                    f"[dim]Drill: tos visit show {sample_id}  |  "
                    f"tos visit list --station {args.station}[/dim]"
                )

    console.print()
    _render_show_drill_hint(
        console,
        station=args.station,
        open_rows=open_rows,
        contacts=contacts,
        history=history,
    )

    return 0


def _render_station_contacts(
    console,
    contacts: List[Dict[str, Any]],
) -> None:
    """Render station contacts (owner / operator / point-of-contact).

    Sources rows from :meth:`TOSClient.get_contacts` (one HTTP per
    station). Shape per row: ``role``, ``role_is``, ``name``,
    ``organization``, ``phone_primary``, ``address``,
    ``per_time_from`` / ``per_time_to``. We surface the bare minimum
    operationally useful subset; the JSON payload still carries the
    full row dict for automation.

    The role column is colour-coded by ``role`` so owner / operator /
    contact pop visually — useful in IGS site-log handover context
    where the owner agency drives the publication permissions.
    """
    from rich.table import Table

    title = f"Contacts — {len(contacts)} record(s)"
    if not contacts:
        console.print(title)
        console.print("  (no contacts mapped)")
        return

    # Stable display order: owner first, then operator, then
    # everything else. Within each role group, sort by
    # per_time_from ascending so the contact timeline reads
    # chronologically.
    role_priority = {"owner": 0, "operator": 1}

    def _key(row: Dict[str, Any]) -> tuple:
        return (
            role_priority.get((row.get("role") or "").lower(), 99),
            row.get("per_time_from") or "",
        )

    ordered = sorted(contacts, key=_key)
    role_style = {"owner": "bold cyan", "operator": "bold green"}

    table = Table(title=title)
    table.add_column("id", justify="right")
    table.add_column("role")
    table.add_column("name / organization")
    table.add_column("phone")
    table.add_column("address")
    table.add_column("since")
    table.add_column("until")
    for c in ordered:
        role = (c.get("role") or "").lower()
        role_label = c.get("role_is") or c.get("role") or "?"
        style = role_style.get(role)
        role_cell = f"[{style}]{role_label}[/{style}]" if style else role_label
        name = c.get("name") or c.get("organization") or "?"
        phone = c.get("phone_primary") or "—"
        address = c.get("address") or "—"
        since = (c.get("per_time_from") or "")[:10] or "?"
        until_raw = c.get("per_time_to")
        until = until_raw[:10] if until_raw else "—"
        # id_contact is the canonical entity id (drilling target via
        # /entity/<id>); id_contact_entity_relationship is the join
        # row's id. Surface id_contact since it's the more useful
        # value for further inspection.
        table.add_row(
            _color_id(c.get("id_contact")),
            role_cell,
            name,
            phone,
            address,
            since,
            until,
        )
    console.print(table)


def _render_joined_devices_table(
    console,
    rows: List[Dict[str, Any]],
    *,
    title: str,
    empty_note: str,
) -> None:
    """Render one joined-devices table. Shared by open / closed sections."""
    from rich.table import Table

    if not rows:
        console.print(title)
        console.print(f"  {empty_note}")
        return

    table = Table(title=title)
    table.add_column("id", justify="right")
    table.add_column("subtype")
    table.add_column("serial")
    table.add_column("model")
    table.add_column("status")
    table.add_column("since")
    table.add_column("until")
    table.add_column("conn", justify="right")
    for r in rows:
        tf = str(r["time_from"])[:19]
        tt = str(r["time_to"])[:19] if r["time_to"] else "—"
        table.add_row(
            _color_id(r["id_entity"]),
            _color_subtype(r["subtype"]),
            str(r["serial"]),
            str(r["model"]),
            _color_status(r["status"]),
            _color_date(tf),
            _color_date(tt) if r["time_to"] else "—",
            _color_id(r["id_connection"]),
        )
    console.print(table)


def _render_device_attribute_history(
    console,
    open_rows: List[Dict[str, Any]],
    child_histories: Dict[int, Dict[str, Any]],
) -> None:
    """Render closed attribute periods for currently-joined devices.

    Surfaces operationally relevant device-side history (firmware
    upgrades, status transitions, identity rewrites) for each of the
    station's currently-joined children. Combined into one table sorted
    by device id then date_from so a firmware-bump sequence reads
    chronologically.
    """
    from rich.table import Table

    from .devices import attribute_periods

    table = Table(
        title=("Device attribute history (closed periods on currently-joined devices)")
    )
    table.add_column("id", justify="right")
    table.add_column("subtype")
    table.add_column("code")
    table.add_column("value")
    table.add_column("date_from")
    table.add_column("date_to")
    table.add_column("id_attribute_value", justify="right")

    rows_added = 0
    for child in open_rows:
        child_id = child["id_entity"]
        history = child_histories.get(child_id)
        if not history:
            continue
        by_code = attribute_periods(history)
        # Flatten then filter to closed periods only; sort by date_from
        # so per-code transitions (firmware_version 4.85 → 5.10 → 6.00)
        # read chronologically.
        closed: List[tuple[str, Dict[str, Any]]] = []
        for code, periods in by_code.items():
            for p in periods:
                if p.get("date_to") is not None:
                    closed.append((code, p))
        closed.sort(key=lambda kp: (kp[1].get("date_from") or "", kp[0]))
        for code, p in closed:
            value = p.get("value")
            rendered_value = (
                _color_status(value)
                if code == "status"
                else (str(value) if value is not None else "—")
            )
            table.add_row(
                _color_id(child_id),
                _color_subtype(child["subtype"]),
                code,
                rendered_value,
                _color_date(p.get("date_from")),
                _color_date(p.get("date_to")),
                _color_id(p.get("id_attribute_value")),
            )
            rows_added += 1

    if rows_added == 0:
        console.print(
            "Device attribute history (closed periods on currently-joined "
            "devices): (none)"
        )
        return
    console.print(table)


def _pick_example_attribute(history: Optional[Dict[str, Any]]):
    """One representative ``attribute_value`` row to advertise, or ``None``.

    Prefers a CLOSED period, newest first. That is where ``tos attribute
    show`` earns its keep: the open-attributes table above already shows
    today's value, while a closed period is the one whose boundaries the
    summary views round to days — and two periods of one attribute inside a
    single day are indistinguishable until you read them at full precision.
    Falls back to an open period so the hint still appears on a station that
    has never been edited.
    """
    if not history:
        return None
    from .devices import attribute_periods as _periods

    try:
        by_code = _periods(history)
    except Exception:  # noqa: BLE001 - a hint must never sink the render
        return None

    closed, open_ = [], []
    for code, periods in by_code.items():
        for period in periods:
            if not period.get("id_attribute_value"):
                continue
            (closed if period.get("date_to") else open_).append((code, period))
    if closed:
        return max(closed, key=lambda cp: cp[1].get("date_from") or "")
    return open_[0] if open_ else None


def _render_show_drill_hint(
    console,
    *,
    station: str,
    open_rows: List[Dict[str, Any]],
    contacts: Optional[List[Dict[str, Any]]] = None,
    history: Optional[Dict[str, Any]] = None,
) -> None:
    """Print a tail block suggesting how to drill into a child device.

    Picks one representative device id per subtype seen in
    ``open_rows`` so the suggested ``tos device show --id N`` lines
    are copy-pasteable against the very station that was just
    rendered. Order: gnss_receiver, antenna, monument — typically the
    GPS quartet the operator cares about most.

    ``contacts`` (optional) supplies the rows from the Contacts
    section. When at least one contact is present, the hint includes
    a ``tos contact show --id N`` line referencing the first contact's
    ``id_contact`` (a different namespace from id_entity).
    """
    # Map subtype → first open device row of that subtype (preserves
    # encounter order from open_rows). Lets us pick one example per
    # subtype without dragging the whole list into the hint.
    by_subtype: Dict[str, Dict[str, Any]] = {}
    for r in open_rows:
        by_subtype.setdefault(r["subtype"], r)

    ordered: List[Dict[str, Any]] = []
    for sub in _DEVICE_SUBTYPE_DISPLAY_ORDER:
        if sub in by_subtype:
            ordered.append(by_subtype[sub])
    # Anything else (digitizer, sim_card, ...) tacked on after the
    # GPS quartet, in encounter order.
    for sub, row in by_subtype.items():
        if sub not in _DEVICE_SUBTYPE_DISPLAY_ORDER:
            ordered.append(row)

    console.print("[bold]Drill deeper:[/bold]")
    if ordered:
        example = ordered[0]
        example_id = example["id_entity"]
        example_subtype = example["subtype"]
        example_label = f"  # {example_subtype} {example['serial']}"
        console.print(f"  tos device show --id {example_id}{example_label}")
        console.print(
            f"  tos device show --id {example_id} --attributes-history "
            "  # firmware + status transitions"
        )
        console.print(
            f"  tos audit timeline {example_id}"
            "                   # complete join chronology"
        )
        if len(ordered) > 1:
            other_ids = ", ".join(str(r["id_entity"]) for r in ordered[1:])
            console.print(f"  # other open devices: {other_ids}")
    if contacts:
        first_id_contact = contacts[0].get("id_contact")
        if first_id_contact is not None:
            console.print(
                f"  tos contact show --id {first_id_contact}"
                "             # contact entity (different namespace from id_entity)"
            )
    example_attr = _pick_example_attribute(history)
    if example_attr is not None:
        code, period = example_attr
        console.print(
            f"  tos attribute show {period['id_attribute_value']}"
            f"             # one '{code}' period, boundaries at FULL precision"
        )
    console.print(
        f"  tos station verify {station}"
        "                # re-run audits as pass/fail oracle"
    )
    console.print(
        f"  tos station triage {station}"
        "                # emit combined triage file (commented ACTIONs)"
    )


def _render_station_show_header(
    console, history: Dict[str, Any], station_id: int
) -> None:
    """One-line station identity summary mirroring `_render_show_header`."""
    from .devices import open_attribute

    subtype = history.get("code_entity_subtype") or "?"
    marker = open_attribute(history, "marker") or "?"
    name = open_attribute(history, "name") or "?"
    status = open_attribute(history, "status")
    console.print(
        f"Station id={_color_id(station_id)}  subtype={subtype}  "
        f"marker [bold]{marker}[/bold]  name [bold]{name}[/bold]  "
        f"status {_color_status(status)}"
    )


def _compile_text_pattern(pattern: str):
    """Compile a user-supplied filter string into a regex matcher.

    Three input styles, detected in this order:

    1. Contains glob meta (``*`` / ``?``) but no other regex specials
       → translated via :func:`fnmatch.translate` so users can type
       ``*veður*`` without escaping anything.
    2. Compiles as a regex → used directly. Lets advanced operators
       write things like ``veður|vega`` or ``\\bIMO\\b``.
    3. Compile failure → escaped to a literal substring search.

    Always case-insensitive (TOS names mix Icelandic + English; ergo
    operators rarely care about case). Returns a compiled
    ``re.Pattern`` whose ``.search`` is the match predicate.
    """
    import fnmatch
    import re

    # Glob style — `*` and `?` are unambiguously globs when no other
    # regex metacharacters appear.
    has_glob = "*" in pattern or "?" in pattern
    other_regex_meta = set(".+|()[]{}^$\\") & set(pattern)
    if has_glob and not other_regex_meta:
        # fnmatch.translate emits a regex anchored with `\Z`; strip
        # the anchors so .search() can match anywhere.
        regex = fnmatch.translate(pattern)
        # Translated form looks like "(?s:.*veður.*)\\Z" — drop the
        # trailing anchor so we get substring semantics consistent
        # with the plain-text path.
        regex = regex.replace(r"\Z", "").replace(r"\\Z", "")
        return re.compile(regex, re.IGNORECASE)

    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(pattern), re.IGNORECASE)


def _add_archive_arguments(parser) -> None:
    """Attach the cold-archive opt-in flags to a subparser.

    Shared between ``tos station triage`` and ``tos station verify``
    so both surface the verify-from-rinex audit identically. Off by
    default since the cold-archive mount isn't always available
    (offline / laptop workflows). When ``--with-archive`` is set,
    archive-root resolution falls back through:
      ``--archive-root`` flag → ``$TOSTOOLS_ARCHIVE_ROOT`` →
      ``receivers.cfg`` [archive_paths] → mount probe → error.
    """
    parser.add_argument(
        "--with-archive",
        action="store_true",
        help=(
            "Also run `tos audit verify-from-rinex` against the cold "
            "RINEX archive. Surfaces brand transitions, data gaps, and "
            "TOS-vs-archive join disagreements. Off by default — archive "
            "access isn't always available."
        ),
    )
    parser.add_argument(
        "--archive-root",
        type=Path,
        default=None,
        help=(
            "Override the cold-archive root path. Defaults to the "
            "$TOSTOOLS_ARCHIVE_ROOT env var, then the [archive_paths] "
            "section of receivers.cfg, then a mount probe."
        ),
    )
    parser.add_argument(
        "--archive-min-gap-days",
        type=float,
        default=30.0,
        metavar="DAYS",
        help=(
            "Minimum gap duration to flag (default: 30). Below ~7 the "
            "report fills with date-rounding noise."
        ),
    )


def _add_coverage_arguments(parser) -> None:
    """Attach the visit-coverage opt-in flags to a subparser.

    Shared between ``tos station triage`` / ``tos station verify`` /
    ``tos fleet`` so the audit surfaces identically across all three.
    Off by default — pre-vitjun-era stations have huge gaps and the
    first run would overwhelm operators before they've used
    ``add-visit`` enough to establish a baseline.
    """
    parser.add_argument(
        "--with-coverage",
        action="store_true",
        help=(
            "Also run `tos audit visit-coverage` — flag equipment-change "
            "events with no vitjun within ±N days. Off by default. "
            "Phase D of the vitjanir CLI expansion; expect a noisy first "
            "run on pre-vitjun-era stations."
        ),
    )
    parser.add_argument(
        "--coverage-since",
        default=None,
        metavar="DATE",
        help=(
            "Earliest event date the visit-coverage audit considers "
            "(YYYY-MM-DD). Defaults to today minus 2 years."
        ),
    )
    parser.add_argument(
        "--coverage-window-days",
        dest="coverage_window_days",
        type=int,
        default=7,
        metavar="DAYS",
        help=(
            "±N-day window around each event for vitjun coverage "
            "(default: 7). Wider = fewer false positives, more silent "
            "drift."
        ),
    )


def _add_contact_filter_arguments(parser) -> None:
    """Attach the standard ``--name`` / ``--email`` filter flags to a
    subparser.

    Shared between ``tos contact list`` and ``tos contact show`` so
    pattern semantics stay identical: plain text = case-insensitive
    substring, ``*`` / ``?`` = glob, full regex also accepted. Rows
    missing the filtered field are excluded when that filter is set.
    """
    parser.add_argument(
        "--name",
        default=None,
        metavar="PATTERN",
        help=(
            "Filter by name / organization. Plain text = case-"
            "insensitive substring (`veður` matches `Veðurstofa "
            "Íslands`). Glob characters `*` and `?` are honoured "
            "(`*stof*` matches the same). Full regex syntax is "
            "accepted (`veður|vega`, `\\bIMO\\b`)."
        ),
    )
    parser.add_argument(
        "--email",
        default=None,
        metavar="PATTERN",
        help=(
            "Filter by email. Same matching rules as --name: "
            "substring / glob / regex, case-insensitive. Rows with "
            "no email value are excluded when this filter is set."
        ),
    )


def _filter_contacts(
    contacts: List[Dict[str, Any]],
    *,
    name: Optional[str] = None,
    email: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Apply --name / --email filters to a contact row list.

    Filters are AND'd. ``name`` matches against ``name`` or
    ``organization`` (whichever has content). ``email`` matches
    against the ``email`` field. Rows missing the relevant field are
    excluded when that filter is set — "no value" can't match a
    pattern. Order preserved.
    """
    name_re = _compile_text_pattern(name) if name else None
    email_re = _compile_text_pattern(email) if email else None
    out: List[Dict[str, Any]] = []
    for c in contacts:
        if name_re is not None:
            candidate = c.get("name") or c.get("organization") or ""
            if not name_re.search(str(candidate)):
                continue
        if email_re is not None:
            value = c.get("email") or ""
            if not email_re.search(str(value)):
                continue
        out.append(c)
    return out


def _station_add_main(args, *, profile=None) -> int:
    """Create a geophysical station shell + find-or-create its land site + join.

    Station-shell only (devices added afterwards via ``tos device add`` +
    ``create-join``). See docs/architecture/station-location-add.md.
    """
    from . import location as location_helpers
    from . import station as station_helpers
    from .api.tos_writer import TOSWriter

    # The DOMAIN being created. `tos` must say which; `tosGPS` says it by
    # being tosGPS.
    #
    # The entity type is fixed at `geophysical` because that is the only
    # domain the attribute catalog describes: `tos_required_for` names
    # `geophysical` for all nine required codes and nothing for the other
    # disciplines, so there is no required-attribute set to build a
    # meteorological or hydrological station from. Making the entity type a
    # flag before that data exists would offer a choice that cannot work.
    #
    # The SUBTYPE is a real choice today, and silently defaulting it was a
    # bug: `geophysical` holds 'GPS stöð', 'SIL stöð', 'DOAS' and 'Multigas',
    # so `tos station add` without --subtype stamped 'GPS stöð' on whatever
    # was being created. A SIL station added with `tos` came out labelled GPS.
    entity_type = station_helpers.STATION_SUBTYPE
    effective_subtype = args.subtype or (
        profile.subtype if profile is not None else None
    )
    if not effective_subtype:
        print(
            f"tos station add: --subtype is required. The {entity_type} domain "
            f"holds several station kinds ('GPS stöð', 'SIL stöð', 'DOAS', "
            f"'Multigas'), and guessing one would mislabel the station. "
            f"`tosGPS station add` supplies 'GPS stöð' for you.",
            file=sys.stderr,
        )
        return 2

    # Validate the subtype against the vocabulary the fleet actually uses.
    #
    # TOS does not constrain this attribute — `/admin_attribute_rows` gives it
    # `python_constraint: ".*"` and `autocomplete: true`, so the web UI
    # completes from existing values and the fleet's 17 distinct values ARE
    # the vocabulary. A mistyped subtype is therefore accepted silently and
    # permanently, and creates a station every GPS verb then treats as NOT
    # FOUND: the station filter is lenient about an ABSENT subtype, never a
    # wrong one.
    #
    # Matching folds Icelandic diacritics, so a terminal or keyboard without
    # the Icelandic layout can type 'GPS stod' and get 'GPS stöð'.
    requested_subtype = effective_subtype
    effective_subtype = station_helpers.resolve_station_subtype(requested_subtype)
    if effective_subtype is None:
        # Not in the offline floor — ask the live fleet before refusing, in
        # case a new subtype has been introduced since. One bulk call, and
        # only ever on this unhappy path, so the common case costs nothing.
        vocabulary = station_helpers.KNOWN_STATION_SUBTYPES
        try:
            from .api.tos_client import TOSClient

            _scheme = "https" if args.port == 443 else "http"
            observed = station_helpers.observed_station_subtypes(
                TOSClient(
                    base_url=(f"{_scheme}://{args.server}:{args.port}/tos/internal")
                )
            )
            if observed:
                vocabulary = observed
        except Exception:  # noqa: BLE001 — a failed lookup must not block
            # Deliberately silent: the floor list is already a good answer,
            # and a network warning here would only distract from the real
            # message, which is "that subtype is not one we use".
            pass
        effective_subtype = station_helpers.resolve_station_subtype(
            requested_subtype, vocabulary
        )
    if effective_subtype is None:
        print(
            f"tos station add: unknown --subtype {requested_subtype!r}. "
            f"Known {entity_type} station kinds are: "
            f"{', '.join(repr(v) for v in station_helpers.KNOWN_STATION_SUBTYPES)}. "
            f"Icelandic characters are optional — 'GPS stod' resolves to "
            f"'GPS stöð'. If this really is a new kind of station, add it in "
            f"the TOS web UI first so the spelling is agreed.",
            file=sys.stderr,
        )
        return 2
    if effective_subtype != requested_subtype:
        print(
            f"--subtype {requested_subtype!r} → {effective_subtype!r}",
            file=sys.stderr,
        )

    # ---- Validate + shape station attributes -----------------------------
    try:
        date_start = station_helpers.normalize_date_start(args.date_start)
    except ValueError as e:
        print(f"Invalid --date-start: {e}", file=sys.stderr)
        return 2

    provided = {
        "marker": args.marker,
        "name": args.name,
        "lat": args.lat,
        "lon": args.lon,
        "altitude": args.altitude,
        "continuity": args.continuity,
        # The resolved value, not the raw flag — under `tosGPS` the flag is
        # unset and the profile supplies it.
        "subtype": effective_subtype,
        "operational_class": args.operational_class,
        "geological_characteristic": args.geological_characteristic,
        "is_near_fault_zones": args.is_near_fault_zones,
        "bedrock_condition": args.bedrock_condition,
        "bedrock_type": args.bedrock_type,
        "in_network_epos": args.in_network_epos,
    }
    try:
        station_attrs = station_helpers.build_required_station_attributes(
            provided=provided, date_start=date_start
        )
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2

    if (args.triage is not None) != (args.placeholder is not None):
        print("--triage and --placeholder must be used together", file=sys.stderr)
        return 2

    # ---- Writer setup ----------------------------------------------------
    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    dry_run = not args.no_dry_run
    writer = TOSWriter(base_url=base_url, dry_run=dry_run)

    # ---- Pre-flight: duplicate-marker guard ------------------------------
    # Scoped to the DOMAIN this call is creating, which the call itself
    # defines: this verb always creates a `geophysical` station, and
    # `--subtype` names the station kind (catalog default 'GPS stöð'). A
    # marker is a duplicate only INSIDE one domain — cross-discipline sharing
    # is normal in this fleet, and `AUST`, `HLFJ`, `HOFN`, `KVSK` and `SOHO`
    # all do it today.
    #
    # Unscoped, this guard refused work it had no business refusing:
    # `station add BRST` was blocked by entity 646, the Berustaðir weather
    # station, which carries marker `brst` — while BRST itself is Brest,
    # France, with no TOS entity at all.
    #
    # Deriving the filter from the arguments rather than from a threaded
    # profile is what makes `tos` and `tosGPS` agree here without either
    # having to know about the other.
    #
    # `--force` deliberately does NOT override this any more. A real
    # within-domain duplicate is a mistake every time, and the land site this
    # verb creates on the way through is not deletable, so "add it anyway"
    # was an option with no good use and one very bad one.
    clash_filter = domain_predicate((entity_type,), effective_subtype)
    existing_marker_id = writer.find_station_by_marker(
        args.marker, predicate=clash_filter
    )
    if existing_marker_id is not None and not args.force:
        print(
            f"A {entity_type} station with marker {args.marker!r} and subtype "
            f"{effective_subtype!r} already exists "
            f"(id_entity={existing_marker_id}). Pick a different marker, or "
            f"correct the existing station instead of adding a second one. "
            f"Pass --force to add anyway (see the warning it prints).",
            file=sys.stderr,
        )
        return 1
    if existing_marker_id is not None:
        # --force is kept for the case nobody has thought of yet, but it must
        # not be quiet. The consequence is specific and worth spelling out:
        # with TWO stations admitted on one marker, every marker lookup
        # becomes ambiguous — `select_station` raises AmbiguousStation rather
        # than guess, so `tosGPS station verify`, `device list --station` and
        # `receivers cfg` all REFUSE on this marker afterwards, not just this
        # verb.
        print(
            f"⚠️  --force: a {entity_type} station with marker "
            f"{args.marker!r} and subtype {effective_subtype!r} ALREADY "
            f"EXISTS (id_entity={existing_marker_id}). Adding a second one.",
            file=sys.stderr,
        )
        print(
            "    Consequence: two stations of the same domain on one marker. "
            "Every marker-based lookup then refuses as AMBIGUOUS — "
            "`tosGPS station verify/triage`, `device list --station`, and the "
            "`receivers cfg` verbs — until one of them is corrected.",
            file=sys.stderr,
        )
        print(
            "    The `land` site this verb may create on the way through is "
            "NOT deletable in TOS.",
            file=sys.stderr,
        )

    # ---- Resolve the land site (find-or-create) --------------------------
    site_id, site_reused, rc = _resolve_station_site(
        writer, args, date_start, location_helpers
    )
    if rc is not None:
        return rc

    # ---- Create the station entity ---------------------------------------
    try:
        response = writer.create_entity(station_helpers.STATION_SUBTYPE, station_attrs)
    except Exception as e:  # noqa: BLE001 — a just-minted site may be orphaned
        msg = f"Station create failed: {e}."
        if not site_reused and site_id is not None:
            # A fresh `land` site was minted moments ago and TOS has no
            # entity-delete — flag the orphan so the operator reuses it.
            msg += (
                f" NOTE: a new `land` site (id_entity={site_id}) was just "
                f"created and CANNOT be deleted — reuse it on retry with "
                f"--location-id {site_id}."
            )
        print(msg, file=sys.stderr)
        return 1
    station_id = response.get("id_entity") if isinstance(response, dict) else None
    if not args.json:
        suffix = " (dry-run)" if dry_run else ""
        id_str = station_id if station_id is not None else "<would be assigned>"
        print(
            f"Created station marker={args.marker!r} subtype=geophysical "
            f"id_entity={id_str}{suffix}"
        )

    # ---- Join station under the site -------------------------------------
    join_response: Any
    if dry_run or station_id is None or site_id is None:
        if not args.json:
            print(
                f"  Would join station (child={station_id or '<new>'}) under "
                f"site (parent={site_id or '<new>'}) at time_from={date_start}."
            )
        join_response = {"dry_run": True, "parent": site_id, "child": station_id}
    else:
        try:
            join_response = writer.create_entity_connection(
                id_parent=site_id, id_child=station_id, time_from=date_start
            )
        except Exception as e:  # noqa: BLE001 — surface the orphaned station id
            print(
                f"Station created (id_entity={station_id}) but the join to "
                f"site {site_id} failed: {e}. Re-run the join manually "
                f"(ACTION {station_id} create-join {site_id} {args.date_start}).",
                file=sys.stderr,
            )
            return 1

    # ---- Triage handoff (station id) + JSON ------------------------------
    _location_triage_handoff(args, station_id)

    if args.json:
        import json as _json

        print(
            _json.dumps(
                {
                    "marker": args.marker,
                    "name": args.name,
                    "station_id": station_id,
                    "site_id": site_id,
                    "site_reused": site_reused,
                    "dry_run": dry_run,
                    "date_start": date_start,
                    "attributes": station_attrs,
                    "join": join_response,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0


def _resolve_station_site(writer, args, date_start, location_helpers):
    """Resolve the land site for a station add — find-or-create.

    Returns ``(site_id, site_reused, rc)``. When ``rc`` is not ``None`` the
    caller should return it immediately (an error). ``site_id`` is ``None``
    only when a fresh site is minted in dry-run (no real id yet).
    """
    # Explicit existing site by id.
    if args.location_id is not None:
        history = writer.get_entity_history(args.location_id)
        subtype = history.get("code_entity_subtype") if history else None
        if subtype != location_helpers.LOCATION_SUBTYPE:
            print(
                f"--location-id {args.location_id} is not a `land` site "
                f"(code_entity_subtype={subtype!r}). Pass the id of a land "
                f"location.",
                file=sys.stderr,
            )
            return None, False, 2
        if not args.json:
            print(f"Attaching to existing site id_entity={args.location_id}.")
            _print_location_children(
                location_helpers.summarize_location_children(writer, args.location_id)
            )
            _print_site_power(writer, args.location_id)
        return args.location_id, True, None

    # Resolve by name (default: the station's own name).
    site_name = args.location_name or args.name
    found = writer.find_land_location_by_name(site_name)

    if found is not None:
        if args.create_location:
            print(
                f"--create-location was given but a `land` site named "
                f"{site_name!r} already exists (id_entity={found}). Drop "
                f"--create-location to reuse it, or pick another name.",
                file=sys.stderr,
            )
            return None, False, 2
        if not args.json:
            print(
                f"Site {site_name!r} already exists (id_entity={found}) — "
                f"attaching the new station to it."
            )
            _print_location_children(
                location_helpers.summarize_location_children(writer, found)
            )
            _print_site_power(writer, found)
        return found, True, None

    # No site → auto-mint from the station's name + coordinates.
    try:
        site_attrs = location_helpers.build_location_attributes(
            name=site_name,
            lat=args.lat,
            lon=args.lon,
            altitude=args.altitude,
            date_start=date_start,
        )
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return None, False, 2

    dry_run = not args.no_dry_run
    if not args.json:
        print(
            f"No existing `land` site named {site_name!r} — creating one from "
            f"the station's coordinates. NOTE: a `land` entity is NOT "
            f"deletable in TOS; this write is irreversible once committed.",
            file=sys.stderr,
        )
    response = writer.create_entity(location_helpers.LOCATION_SUBTYPE, site_attrs)
    site_id = response.get("id_entity") if isinstance(response, dict) else None
    if not args.json:
        suffix = " (dry-run)" if dry_run else ""
        id_str = site_id if site_id is not None else "<would be assigned>"
        print(f"Created land site {site_name!r} id_entity={id_str}{suffix}")
    return site_id, False, None


def _location_main(argv):
    """Handle ``tos location <verb>`` subcommands.

    A "location" in TOS is a ``land`` site entity — the required parent of any
    land station. Today the only verb is ``add`` (find-or-create a site);
    inspection verbs may follow. Find-or-create is **idempotent**: a site that
    already exists (commonly because a SIL seismic station is already there)
    is reused and its attached stations shown, not duplicated.
    """
    p = argparse.ArgumentParser(
        prog="tos location",
        description="Manage TOS `land` site (location) entities.",
    )
    sub = p.add_subparsers(dest="action", required=True)

    p_add = sub.add_parser(
        "add",
        help="Find-or-create a `land` site (idempotent; dry-run by default).",
    )
    p_add.add_argument("--name", required=True, help="Site name, e.g. 'Héðinshöfði'.")
    p_add.add_argument("--lat", required=True, help="Latitude, decimal degrees.")
    p_add.add_argument("--lon", required=True, help="Longitude, decimal degrees.")
    p_add.add_argument("--altitude", required=True, help="Altitude, metres.")
    p_add.add_argument(
        "--date-start",
        required=True,
        help="date_from for every site attribute (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS).",
    )
    p_add.add_argument("--lon-isn93", help="Optional ISN93 easting.")
    p_add.add_argument("--lat-isn93", help="Optional ISN93 northing.")
    p_add.add_argument("--identifier", help="Optional site identifier.")
    p_add.add_argument("--notes", help="Optional free-text notes.")
    p_add.add_argument(
        "--force",
        action="store_true",
        help="Create a NEW site even if one with this name already exists "
        "(bypasses the idempotent reuse guard — rarely wanted).",
    )
    p_add.add_argument(
        "--no-dry-run",
        action="store_true",
        help="Commit the write. Without this flag, the payload is logged only.",
    )
    p_add.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_add.add_argument("--port", type=int, default=443)
    p_add.add_argument(
        "--json",
        action="store_true",
        help="Emit a structured JSON summary instead of plain text.",
    )
    p_add.add_argument(
        "--triage",
        type=Path,
        default=None,
        help="Substitute the site's id_entity into a triage file in-place "
        "(requires --placeholder). Works for both a freshly-created site "
        "and a reused existing one — so the id flows into a waiting "
        "`tos station add --location-id` line.",
    )
    p_add.add_argument(
        "--placeholder",
        help="Token name to substitute in --triage (matched as '<TOKEN>'). "
        "Required when --triage is given.",
    )

    args = p.parse_args(argv)
    if args.action != "add":
        p.error(f"unknown action: {args.action}")
        return 2
    return _location_add_main(args)


def _location_add_main(args) -> int:
    """Find-or-create a ``land`` site. Idempotent reuse is the common path."""
    from . import location as location_helpers
    from .api.tos_writer import TOSWriter

    # ---- Input validation ------------------------------------------------
    try:
        date_start = location_helpers.normalize_date_start(args.date_start)
    except ValueError as e:
        print(f"Invalid --date-start: {e}", file=sys.stderr)
        return 2
    try:
        attributes = location_helpers.build_location_attributes(
            name=args.name,
            lat=args.lat,
            lon=args.lon,
            altitude=args.altitude,
            date_start=date_start,
            lon_isn93=args.lon_isn93,
            lat_isn93=args.lat_isn93,
            identifier=args.identifier,
            notes=args.notes,
        )
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2

    if (args.triage is not None) != (args.placeholder is not None):
        print("--triage and --placeholder must be used together", file=sys.stderr)
        return 2

    # ---- Writer setup ----------------------------------------------------
    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    dry_run = not args.no_dry_run
    writer = TOSWriter(base_url=base_url, dry_run=dry_run)

    # ---- Pre-flight: find-or-create (idempotent reuse) -------------------
    existing_id = writer.find_land_location_by_name(args.name)
    reused = existing_id is not None and not args.force

    if existing_id is not None:
        children = location_helpers.summarize_location_children(writer, existing_id)
        if reused:
            if not args.json:
                print(
                    f"Location {args.name!r} already exists "
                    f"(id_entity={existing_id}) — reusing, not creating a "
                    f"duplicate."
                )
                _print_location_children(children)
                _print_site_power(writer, existing_id)
                print(
                    "\nUse this id as the parent for a new station:\n"
                    f"  tos station add --location-id {existing_id} ..."
                )
            id_entity = existing_id
        else:
            # --force: create a duplicate anyway. Warn loudly.
            print(
                f"WARNING: a site named {args.name!r} already exists "
                f"(id_entity={existing_id}); --force will create a SECOND, "
                f"duplicate `land` entity.",
                file=sys.stderr,
            )
            _print_location_children(children)
            _print_site_power(writer, existing_id)
            id_entity = _create_land_site(writer, attributes, dry_run, args)
    else:
        # No EXACT-name match. The reuse guard is case-sensitive and does not
        # normalise whitespace, so a site stored under a slightly different
        # spelling (e.g. an existing SIL stöð) would NOT be found and we'd
        # mint a duplicate. Make the operator look before committing.
        if not args.json:
            print(
                f"No existing `land` site found with the exact name "
                f"{args.name!r}.\n"
                f"  NOTE: the match is exact + case-sensitive. If a SIL or "
                f"other station may already\n"
                f"  be at this site under a slightly different spelling, "
                f"check first — e.g.:\n"
                f"    tos audit station {args.name!r}\n"
                f"  A created `land` entity is NOT deletable in TOS (no "
                f"delete endpoint), so this\n"
                f"  write is irreversible once committed with --no-dry-run.",
                file=sys.stderr,
            )
        id_entity = _create_land_site(writer, attributes, dry_run, args)

    # ---- Triage handoff (works for reused AND created ids) ---------------
    _location_triage_handoff(args, id_entity)

    # ---- JSON summary ----------------------------------------------------
    if args.json:
        import json as _json

        print(
            _json.dumps(
                {
                    "name": args.name,
                    "id_entity": id_entity,
                    "reused_existing": reused,
                    "dry_run": dry_run,
                    "date_start": date_start,
                    "attributes": attributes,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0


def _create_land_site(writer, attributes, dry_run, args) -> "int | None":
    """POST a new ``land`` entity; return its id_entity (None in dry-run)."""
    from .location import LOCATION_SUBTYPE

    response = writer.create_entity(LOCATION_SUBTYPE, attributes)
    id_entity = response.get("id_entity") if isinstance(response, dict) else None
    if not args.json:
        suffix = " (dry-run)" if dry_run else ""
        id_str = id_entity if id_entity is not None else "<would be assigned>"
        print(f"Created land site {args.name!r} id_entity={id_str}{suffix}")
    return id_entity


def _print_location_children(children) -> None:
    """Render the stations/devices already attached to a site."""
    if not children:
        print("  (no stations currently attached)")
        return
    print("  Currently attached:")
    for c in children:
        label = c.get("subtype") or c.get("code_entity_subtype") or "?"
        name = c.get("name") or ""
        print(
            f"    - {label:10} id={c['id_entity']:<7} {name}  "
            f"(since {c.get('time_from')})"
        )


def _print_site_power(writer, land_id) -> None:
    """Surface the power already present at a site (shared-power model, W1).

    Aggregates power devices across the colocated stations so an operator
    reusing a site sees the existing supply and does not add a duplicate. See
    ``docs/architecture/shared-power-model.md``.
    """
    from .power import summarize_site_power

    rows = summarize_site_power(writer, land_id)
    if not rows:
        print("  Site power: none modelled yet (neither on the site nor its stations).")
        return
    print("  Site power (shared across colocated stations — don't duplicate):")
    for r in rows:
        if r.get("on_station") is None:
            where = "on the site"
        else:
            where = f"on {r.get('on_station_name') or 'station'} ({r['on_station']})"
        model = r.get("model") or ""
        tied = "  [sensor-tied]" if r.get("sensor_tied") else ""
        print(
            f"    - {r['subtype']:22} id={r['id_entity']:<7} {model:14} {where}{tied}"
        )


def _location_triage_handoff(args, id_entity) -> None:
    """Substitute the site id into a waiting triage file, or print a hint.

    Mirrors ``tos device add``. A reused (already-existing) site has a real id
    even in dry-run, so substitution runs for it; a freshly-created site only
    has an id in live mode (``id_entity is None`` until ``--no-dry-run``).
    """
    if args.triage is None:
        if id_entity is not None and not args.json:
            print(
                f"\nTip: to drop this id into a triage file, run:\n"
                f"  sed -i 's/<TOKEN>/{id_entity}/g' <triage-file>\n"
                f"(or pass --triage <file> --placeholder TOKEN to do it in one "
                f"shot)"
            )
        return
    if id_entity is None:
        if not args.json:
            print(
                f"Triage update skipped: no real id_entity yet (dry-run "
                f"create). Re-run with --no-dry-run to substitute "
                f"<{args.placeholder}> in {args.triage}.",
                file=sys.stderr,
            )
        return
    try:
        result = _substitute_id_in_triage(args.triage, args.placeholder, id_entity)
    except OSError as e:
        print(f"Could not read triage file {args.triage}: {e}", file=sys.stderr)
        return
    if result["count"] == 0:
        print(
            f"Triage update: placeholder {result['token']!r} not found in "
            f"{args.triage} (no changes written).",
            file=sys.stderr,
        )
    elif not args.json:
        n = result["count"]
        print(
            f"Updated {args.triage}: {result['token']} → {id_entity} "
            f"({n} replacement{'s' if n != 1 else ''})"
        )


def _attribute_main(argv):
    """Handle ``tos attribute <verb>`` — see :mod:`tostools.cli_attribute`.

    A module-level thunk rather than an inline import at the dispatch site:
    ``tosGPS``'s ``_PLAIN_ALIASES`` resolves handlers with
    ``getattr(tos, name)``, so a verb that exists only inside ``main()`` is
    unreachable from ``tosGPS`` — which ``test_gps_profile`` catches.
    """
    from .cli_attribute import main as _main

    return _main(argv)


def _contact_main(argv, profile=None):
    """Handle ``tos contact <verb>`` subcommands.

    Contacts live in their own id namespace (``id_contact``), distinct
    from device / station entities (``id_entity``). The Contacts table
    in ``tos station show`` surfaces ``id_contact`` values, and this
    subcommand is the canonical drill-down for them.

    Verbs:

      ``show --id N``        Fetch one contact by id_contact. Wraps
                             ``GET /contact/{id_contact}/``.
      ``list --station S``   Mirror the Contacts section from
                             ``tos station show`` (current contacts
                             for one station).

    Exit codes: 0 on success, 1 on lookup miss, 2 on usage error.
    """
    import json as _json

    from .api.tos_client import TOSClient

    p = argparse.ArgumentParser(
        prog="tos contact",
        description=(
            "Inspect TOS contact records. Contacts are entities in "
            "their own right (id_contact namespace), distinct from "
            "stations / devices (id_entity namespace) — the cyan "
            "`id` column in `tos station show`'s Contacts table is "
            "the value to pass here.\n\n"
            "Verbs:\n"
            "  show --id N         One contact record (owner / "
            "operator / point-of-contact).\n"
            "  list --station S    Contacts currently mapped to "
            "station S — same data as the embedded Contacts section "
            "in `tos station show`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="verb", required=True)

    p_show = sub.add_parser(
        "show",
        help=(
            "Display one contact in detail. Look up by --id, or by "
            "--name / --email filters (must resolve to a unique match)."
        ),
        description=(
            "Detail view for a single contact. One of --id, --name, "
            "or --email is required. With filters:\n\n"
            "  * 1 match  → full detail, same as --id\n"
            "  * many     → compact list of matches + 'use --id N' hint\n"
            "  * 0        → exit 1\n\n"
            "Filter pattern semantics match `tos contact list`: "
            "plain text = case-insensitive substring; `*` / `?` are "
            "glob wildcards; full regex syntax is also accepted."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_show.add_argument(
        "--id",
        dest="id_contact",
        type=int,
        default=None,
        help=(
            "Contact's id_contact (cyan column in `tos station show`). "
            "Mutually exclusive with --name / --email — id is the "
            "exact-match path."
        ),
    )
    _add_contact_filter_arguments(p_show)
    p_show.add_argument(
        "--json", action="store_true", help="Emit raw JSON instead of pretty."
    )
    p_show.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_show.add_argument("--port", type=int, default=443)

    p_list = sub.add_parser(
        "list",
        help="List contacts. With --station: contacts for that station only.",
        description=(
            "List contact records. Two modes:\n\n"
            "  (default)        every contact in TOS — compact "
            "id / name / phone / email table.\n"
            "  --station S      contacts mapped to station S only "
            "(same data as the embedded Contacts section in "
            "`tos station show`).\n\n"
            "Both modes accept --name / --email filters and --json."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_list.add_argument(
        "--station",
        default=None,
        help=(
            "Optional station marker (e.g. HEDI) or display name. "
            "When omitted, every contact in TOS is listed."
        ),
    )
    _add_contact_filter_arguments(p_list)
    p_list.add_argument(
        "--json", action="store_true", help="Emit raw JSON instead of pretty."
    )
    p_list.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_list.add_argument("--port", type=int, default=443)

    # ---- Write verbs (dry-run default; mirror tos visit add) -----------
    p_patch = sub.add_parser(
        "patch-relationship",
        help="Correct a contact↔station relationship's period or role.",
        description=(
            "Edit the time_from / time_to / role of one contact↔station "
            "relationship row (id_contact_entity_relationship). Primary "
            "use: backdate a time_from that is a TOS-migration artifact "
            "(the relationship row was created when the contact was "
            "loaded into the new TOS, not when ownership actually "
            "started).\n\n"
            "Dry-run by default — the payload is logged but not sent. "
            "--no-dry-run commits (needs TOS credentials).\n\n"
            "The id_rel is the 'id' from the raw relationship row — get "
            "it from `tos contact list --station S --json` "
            "(id_contact_entity_relationship field)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_patch.add_argument(
        "id_rel",
        type=int,
        help="The relationship row id (id_contact_entity_relationship).",
    )
    p_patch.add_argument(
        "--time-from",
        dest="time_from",
        default=None,
        help="New time_from (YYYY-MM-DD). The migration-artifact fix.",
    )
    p_patch.add_argument(
        "--time-to",
        dest="time_to",
        default=None,
        help="New time_to (YYYY-MM-DD), or empty to leave open.",
    )
    p_patch.add_argument(
        "--role",
        default=None,
        help="New role string (owner / operator / ...).",
    )
    p_patch.add_argument(
        "--no-dry-run",
        dest="no_dry_run",
        action="store_true",
        help="Commit the write. Default: dry-run (payload logged only).",
    )
    p_patch.add_argument(
        "--commit",
        action="store_true",
        help="After a live (--no-dry-run) write, append an audit record to the "
        "gps-tos-corrections repo and git-commit it (best-effort; never pushes).",
    )
    p_patch.add_argument("--json", action="store_true", help="Structured output.")
    p_patch.add_argument("--server", default="vi-api.vedur.is")
    p_patch.add_argument("--port", type=int, default=443)

    p_assign = sub.add_parser(
        "assign",
        help="Assign a contact to a station (open a new relationship).",
        description=(
            "Create a new contact↔station relationship (POST "
            "/contact_joins). Dry-run by default; --no-dry-run commits."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_assign.add_argument(
        "--station", required=True, help="Station marker (e.g. HEDI) or name."
    )
    p_assign.add_argument(
        "--contact",
        dest="id_contact",
        type=int,
        required=True,
        help="The contact entity id (from `tos contact list`).",
    )
    p_assign.add_argument(
        "--role",
        required=True,
        help="Role string (owner / operator / ...).",
    )
    p_assign.add_argument(
        "--from",
        dest="time_from",
        required=True,
        help="Relationship start (YYYY-MM-DD).",
    )
    p_assign.add_argument(
        "--no-dry-run",
        dest="no_dry_run",
        action="store_true",
        help="Commit the write. Default: dry-run.",
    )
    p_assign.add_argument(
        "--commit",
        action="store_true",
        help="After a live (--no-dry-run) write, append an audit record to the "
        "gps-tos-corrections repo and git-commit it (best-effort; never pushes).",
    )
    p_assign.add_argument("--json", action="store_true", help="Structured output.")
    p_assign.add_argument("--server", default="vi-api.vedur.is")
    p_assign.add_argument("--port", type=int, default=443)

    p_remove = sub.add_parser(
        "remove",
        help="Delete a contact↔station relationship (destructive).",
        description=(
            "Permanently delete one relationship row (DELETE "
            "/admin_contact_entity_relationship_row/{id}). Erases "
            "history — to END a valid relationship prefer "
            "`patch-relationship <id> --time-to <date>`. Dry-run by "
            "default; --no-dry-run commits."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_remove.add_argument(
        "id_rel",
        type=int,
        help="The relationship row id (id_contact_entity_relationship).",
    )
    p_remove.add_argument(
        "--no-dry-run",
        dest="no_dry_run",
        action="store_true",
        help="Commit the delete. Default: dry-run.",
    )
    p_remove.add_argument(
        "--commit",
        action="store_true",
        help="After a live (--no-dry-run) delete, append an audit record to the "
        "gps-tos-corrections repo and git-commit it (best-effort; never pushes).",
    )
    p_remove.add_argument("--json", action="store_true", help="Structured output.")
    p_remove.add_argument("--server", default="vi-api.vedur.is")
    p_remove.add_argument("--port", type=int, default=443)

    def _add_contact_entity_field_args(parser) -> None:
        """Shared writable-field flags for `create` / `patch-entity`."""
        parser.add_argument("--organization", default=None)
        parser.add_argument("--job-title", dest="job_title", default=None)
        parser.add_argument("--phone", dest="phone_primary", default=None)
        parser.add_argument("--phone2", dest="phone_secondary", default=None)
        parser.add_argument("--phone3", dest="phone_tertiary", default=None)
        parser.add_argument("--email", default=None)
        parser.add_argument("--address", default=None)
        parser.add_argument("--comment", default=None)
        parser.add_argument(
            "--start-date", dest="start_date", default=None, help="YYYY-MM-DD"
        )
        parser.add_argument(
            "--end-date", dest="end_date", default=None, help="YYYY-MM-DD (deactivate)"
        )
        parser.add_argument(
            "--ssid", default=None, help="Kennitala / org registration number."
        )

    p_create = sub.add_parser(
        "create",
        help="Create a new contact entity (person / organisation).",
        description=(
            "Create a new contact in TOS (POST /contacts). Returns the "
            "new id_contact, which you then map to a station with "
            "`tos contact assign`. Dry-run by default; --no-dry-run "
            "commits.\n\n"
            "NOTE: there is no contact-delete endpoint — a created "
            "contact cannot be removed, only deactivated via "
            "--end-date. The POST body is inferred from the GET entity "
            "shape; verify the first real creation with `tos contact "
            "show --id <new_id>`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_create.add_argument("--name", required=True, help="Contact name (required).")
    _add_contact_entity_field_args(p_create)
    p_create.add_argument(
        "--no-dry-run",
        dest="no_dry_run",
        action="store_true",
        help="Commit the create. Default: dry-run.",
    )
    p_create.add_argument(
        "--commit",
        action="store_true",
        help="After a live (--no-dry-run) create, append an audit record to the "
        "gps-tos-corrections repo and git-commit it (best-effort; never pushes).",
    )
    p_create.add_argument("--json", action="store_true", help="Structured output.")
    p_create.add_argument("--server", default="vi-api.vedur.is")
    p_create.add_argument("--port", type=int, default=443)

    p_patch_entity = sub.add_parser(
        "patch-entity",
        help="Edit a contact entity's details (FLEET-GLOBAL — affects all stations).",
        description=(
            "Edit a contact entity in place (PUT /contact/{id}/). "
            "GET-merge-PUT: unchanged fields are preserved.\n\n"
            "⚠ FLEET-GLOBAL: one contact serves many stations, so a "
            "phone/address/name change propagates everywhere it's "
            "mapped. This is NOT a per-station correction (for that, "
            "use patch-relationship). Dry-run by default; --no-dry-run "
            "commits."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_patch_entity.add_argument("id_contact", type=int, help="The contact entity id.")
    p_patch_entity.add_argument("--name", default=None, help="New name.")
    _add_contact_entity_field_args(p_patch_entity)
    p_patch_entity.add_argument(
        "--no-dry-run",
        dest="no_dry_run",
        action="store_true",
        help="Commit the edit. Default: dry-run.",
    )
    p_patch_entity.add_argument(
        "--commit",
        action="store_true",
        help="After a live (--no-dry-run) edit, append an audit record to the "
        "gps-tos-corrections repo and git-commit it (best-effort; never pushes).",
    )
    p_patch_entity.add_argument(
        "--json", action="store_true", help="Structured output."
    )
    p_patch_entity.add_argument("--server", default="vi-api.vedur.is")
    p_patch_entity.add_argument("--port", type=int, default=443)

    args = p.parse_args(argv)

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    client = TOSClient(base_url=base_url)

    if args.verb == "show":
        # Three input styles: --id (exact), --name / --email (filtered).
        # Reject the empty case explicitly so the operator sees a
        # clearer message than argparse's generic "required" error.
        if args.id_contact is None and args.name is None and args.email is None:
            print(
                "tos contact show: one of --id, --name, --email is required",
                file=sys.stderr,
            )
            return 2

        # --id path: single exact lookup via /contact/{id}/. Filters
        # are ignored when --id is given (id is the unambiguous key).
        if args.id_contact is not None:
            contact = client.get_contact(args.id_contact)
            if not contact:
                print(
                    f"No contact found for id_contact={args.id_contact}",
                    file=sys.stderr,
                )
                return 1
            if args.json:
                print(_json.dumps(contact, ensure_ascii=False, indent=2))
                return 0
            _render_contact_record(contact)
            return 0

        # Filter path: pull the full fleet list, apply name/email.
        # Resolve by count:
        #   1 match  → render full detail (same as --id)
        #   many     → render compact list + hint to drill via --id
        #   0        → exit 1 with the clearest message we can manage
        all_contacts = client.list_all_contacts() or []
        matches = _filter_contacts(all_contacts, name=args.name, email=args.email)
        if not matches:
            criteria = []
            if args.name:
                criteria.append(f"--name {args.name!r}")
            if args.email:
                criteria.append(f"--email {args.email!r}")
            print(
                f"No contact matches: {' '.join(criteria)}",
                file=sys.stderr,
            )
            return 1
        if len(matches) == 1:
            contact = matches[0]
            if args.json:
                print(_json.dumps(contact, ensure_ascii=False, indent=2))
                return 0
            _render_contact_record(contact)
            return 0

        # Multiple matches — surface the candidate list so the
        # operator can pick by id. Same compact renderer as `list`.
        if args.json:
            print(_json.dumps({"contacts": matches}, ensure_ascii=False, indent=2))
            return 0
        from rich.console import Console

        console = Console()
        _render_all_contacts_table(console, matches)
        first_id = matches[0].get("id") or matches[0].get("id_contact")
        console.print()
        console.print(
            f"[yellow]{len(matches)} matches — narrow the filter or pick "
            f"one with[/yellow]:  tos contact show --id {first_id}"
        )
        return 0

    if args.verb == "list":
        # Two modes: --station S (per-station relationships) vs no
        # filter (every contact in TOS). Different endpoints, different
        # row shapes — the renderers below diverge accordingly.
        # --name / --email are AND'd onto either mode.
        if args.station is None:
            contacts = client.list_all_contacts() or []
            contacts = _filter_contacts(contacts, name=args.name, email=args.email)
            if args.json:
                print(_json.dumps({"contacts": contacts}, ensure_ascii=False, indent=2))
                return 0
            from rich.console import Console

            console = Console()
            _render_all_contacts_table(console, contacts)
            return 0

        station_id = _resolve_parent_id(
            client,
            station_marker=args.station,
            predicate=(profile.admits_station if profile is not None else None),
        )
        if station_id is None:
            print(
                f"No station found for marker {args.station!r}",
                file=sys.stderr,
            )
            return 1
        contacts = client.get_contacts(station_id) or []
        contacts = _filter_contacts(contacts, name=args.name, email=args.email)
        if args.json:
            payload = {
                "station": args.station,
                "id_entity": station_id,
                "contacts": contacts,
            }
            print(_json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        from rich.console import Console

        console = Console()
        _render_station_contacts(console, contacts)
        return 0

    if args.verb in (
        "patch-relationship",
        "assign",
        "remove",
        "create",
        "patch-entity",
    ):
        return _contact_write_main(
            args,
            base_url,
            predicate=(profile.admits_station if profile is not None else None),
        )

    return 2


def _contact_write_main(args, base_url: str, *, predicate=None) -> int:
    """Handle the contact write verbs (relationship + entity).

    Split out from :func:`_contact_main` so the read path stays on the
    unauthenticated client. All verbs are dry-run by default
    (``--no-dry-run`` commits), mirroring ``tos visit add`` /
    ``tos device add``.
    """
    import json as _json

    from .api.tos_writer import TOSWriter

    dry_run = not args.no_dry_run
    writer = TOSWriter(base_url=base_url, dry_run=dry_run)

    # --commit records the write in the gps-tos-corrections repo, but only a LIVE
    # write is worth recording — warn if paired with a dry-run (it's a no-op then).
    if dry_run and getattr(args, "commit", False):
        print(
            "note: --commit has no effect without --no-dry-run (dry-run makes no "
            "TOS change to record)",
            file=sys.stderr,
        )

    # ---- Contact-entity verbs (create / patch-entity) ------------------
    _ENTITY_FIELDS = (
        "organization",
        "job_title",
        "phone_primary",
        "phone_secondary",
        "phone_tertiary",
        "email",
        "address",
        "comment",
        "start_date",
        "end_date",
        "ssid",
    )

    if args.verb == "create":
        fields = {
            f: getattr(args, f) for f in _ENTITY_FIELDS if getattr(args, f) is not None
        }
        try:
            result = writer.create_contact(name=args.name, **fields)
        except ValueError as exc:
            print(f"create failed: {exc}", file=sys.stderr)
            return 1
        new_id = result.get("id") if isinstance(result, dict) else None
        suffix = " (dry-run)" if dry_run else ""
        if args.json:
            print(
                _json.dumps(
                    {
                        "verb": "create",
                        "name": args.name,
                        "fields": fields,
                        "dry_run": dry_run,
                        "id_contact": new_id,
                        "result": str(result),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            id_str = new_id if new_id else "<would be assigned>"
            print(f"Created contact id_contact={id_str} name={args.name!r}{suffix}")
            if not dry_run and isinstance(new_id, int):
                print(
                    f"Next: tos contact assign --station S --contact {new_id} "
                    "--role owner --from DATE"
                )
        if not dry_run and getattr(args, "commit", False) and isinstance(new_id, int):
            _audit_log_contact_change(
                action="contact_create",
                subdir="additions",
                filename="contact_additions.jsonl",
                record={"id_contact": new_id, "name": args.name, "fields": fields},
                commit_msg=f"additions: create contact {new_id} ({args.name})",
            )
        return 0

    if args.verb == "patch-entity":
        fields = {}
        if args.name is not None:
            fields["name"] = args.name
        for f in _ENTITY_FIELDS:
            v = getattr(args, f)
            if v is not None:
                fields[f] = v
        if not fields:
            print(
                "tos contact patch-entity: at least one field flag is required",
                file=sys.stderr,
            )
            return 2
        try:
            result = writer.patch_contact(args.id_contact, **fields)
        except ValueError as exc:
            print(f"patch-entity failed: {exc}", file=sys.stderr)
            return 1
        suffix = " (dry-run)" if dry_run else ""
        if args.json:
            print(
                _json.dumps(
                    {
                        "verb": "patch-entity",
                        "id_contact": args.id_contact,
                        "changes": fields,
                        "dry_run": dry_run,
                        "result": str(result),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            changed = ", ".join(f"{k}={v}" for k, v in fields.items())
            print(
                f"Patched contact {args.id_contact} (FLEET-GLOBAL): {changed}{suffix}"
            )
        if not dry_run and getattr(args, "commit", False):
            _audit_log_contact_change(
                action="contact_patch",
                subdir="corrections",
                filename="contact_changes.jsonl",
                record={"id_contact": args.id_contact, "changes": fields},
                commit_msg=f"corrections: patch contact {args.id_contact}",
            )
        return 0

    if args.verb == "assign":
        # Resolve the station marker → id_entity (the relationship's
        # entity side). The contact id is supplied directly.
        from .api.tos_client import TOSClient

        client = TOSClient(base_url=base_url)
        id_entity = _resolve_parent_id(
            client,
            station_marker=args.station,
            predicate=predicate,
        )
        if id_entity is None:
            print(f"No station found for marker {args.station!r}", file=sys.stderr)
            return 1
        try:
            result = writer.create_contact_relationship(
                args.id_contact,
                id_entity,
                args.role,
                args.time_from,
            )
        except ValueError as exc:
            print(f"assign failed: {exc}", file=sys.stderr)
            return 1
        suffix = " (dry-run)" if dry_run else ""
        if args.json:
            print(
                _json.dumps(
                    {
                        "verb": "assign",
                        "id_contact": args.id_contact,
                        "id_entity": id_entity,
                        "role": args.role,
                        "time_from": args.time_from,
                        "dry_run": dry_run,
                        "result": str(result),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(
                f"Assigned contact {args.id_contact} → station {args.station} "
                f"(id_entity={id_entity}) role={args.role!r} "
                f"from {args.time_from}{suffix}"
            )
        if not dry_run and getattr(args, "commit", False):
            _audit_log_contact_change(
                action="contact_assign",
                subdir="additions",
                filename="contact_relationship_additions.jsonl",
                record={
                    "id_contact": args.id_contact,
                    "id_entity": id_entity,
                    "station": args.station,
                    "role": args.role,
                    "time_from": args.time_from,
                },
                commit_msg=(
                    f"additions: assign contact {args.id_contact} → "
                    f"{args.station} ({args.role})"
                ),
            )
        return 0

    if args.verb == "patch-relationship":
        if args.time_from is None and args.time_to is None and args.role is None:
            print(
                "tos contact patch-relationship: at least one of "
                "--time-from / --time-to / --role is required",
                file=sys.stderr,
            )
            return 2
        kwargs: Dict[str, Any] = {}
        if args.time_from is not None:
            kwargs["time_from"] = args.time_from
        if args.time_to is not None:
            kwargs["time_to"] = args.time_to
        if args.role is not None:
            kwargs["role"] = args.role
        try:
            result = writer.patch_contact_relationship(args.id_rel, **kwargs)
        except ValueError as exc:
            print(f"patch-relationship failed: {exc}", file=sys.stderr)
            return 1
        suffix = " (dry-run)" if dry_run else ""
        if args.json:
            print(
                _json.dumps(
                    {
                        "verb": "patch-relationship",
                        "id_rel": args.id_rel,
                        "changes": kwargs,
                        "dry_run": dry_run,
                        "result": str(result),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            changes = ", ".join(f"{k}={v}" for k, v in kwargs.items())
            print(f"Patched relationship {args.id_rel}: {changes}{suffix}")
        if not dry_run and getattr(args, "commit", False):
            _audit_log_contact_change(
                action="contact_relationship_patch",
                subdir="corrections",
                filename="contact_relationship_changes.jsonl",
                record={"id_rel": args.id_rel, "changes": kwargs},
                commit_msg=f"corrections: patch relationship {args.id_rel}",
            )
        return 0

    if args.verb == "remove":
        # Capture the row before deleting so --commit can record what was removed
        # (the delete erases it — a bare id would be an opaque audit trail).
        pre = None
        if not dry_run and getattr(args, "commit", False):
            pre = writer.get_contact_relationship(args.id_rel)
        try:
            result = writer.delete_contact_relationship(args.id_rel)
        except ValueError as exc:
            print(f"remove failed: {exc}", file=sys.stderr)
            return 1
        suffix = " (dry-run)" if dry_run else ""
        if args.json:
            print(
                _json.dumps(
                    {
                        "verb": "remove",
                        "id_rel": args.id_rel,
                        "dry_run": dry_run,
                        "result": str(result),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"Removed relationship {args.id_rel}{suffix}")
        if not dry_run and getattr(args, "commit", False):
            _audit_log_contact_change(
                action="contact_relationship_delete",
                subdir="deletions",
                filename="contact_relationship_deletions.jsonl",
                record={"id_rel": args.id_rel, "deleted": pre},
                commit_msg=f"deletions: remove relationship {args.id_rel}",
            )
        return 0

    return 2


def _render_all_contacts_table(
    console,
    contacts: List[Dict[str, Any]],
) -> None:
    """Render the full TOS contact list (the `list` verb sans
    ``--station``).

    Different shape from :func:`_render_station_contacts`: rows here
    come from ``/contact/`` directly (the contact entity, not a
    relationship), so there is no role / per-station period to show.
    Compact columns — id, name/organization, phone, email, start_date,
    end_date — sized for fleet inspection.

    Rows are sorted by id_contact ascending so the listing is
    deterministic; operators usually pipe to grep / less anyway.
    """
    from rich.table import Table

    title = f"All TOS contacts — {len(contacts)} record(s)"
    if not contacts:
        console.print(title)
        console.print("  (no contacts returned)")
        return

    rows = sorted(contacts, key=lambda c: c.get("id") or c.get("id_contact") or 0)

    table = Table(title=title)
    table.add_column("id", justify="right")
    table.add_column("name / organization")
    table.add_column("phone")
    table.add_column("email")
    table.add_column("start_date")
    table.add_column("end_date")
    for c in rows:
        id_contact = c.get("id") or c.get("id_contact")
        name = c.get("name") or c.get("organization") or "?"
        phone = c.get("phone_primary") or "—"
        email = c.get("email") or "—"
        start = (c.get("start_date") or "")[:10] or "?"
        end_raw = c.get("end_date")
        end = end_raw[:10] if end_raw else "—"
        table.add_row(
            _color_id(id_contact),
            name,
            phone,
            email,
            _color_date(start) if start != "?" else "?",
            _color_date(end) if end != "—" else "—",
        )
    console.print(table)


def _render_contact_record(contact: Dict[str, Any]) -> None:
    """Pretty-print one contact record (the `show` verb's output).

    The ``/contact/{id}/`` endpoint returns the *contact entity* itself
    — name / address / phones / email — without per-station role
    (role lives on the ``entity_contacts/{id_entity}/`` relationship
    rows). Rendered as one (field, value) pair per row so long
    values (address, comment) read clearly.
    """
    from rich.console import Console
    from rich.table import Table

    console = Console()
    # The endpoint exposes the contact's id as `id` (not `id_contact`).
    id_contact = contact.get("id") or contact.get("id_contact")
    name = contact.get("name") or contact.get("organization") or "?"
    console.print(f"Contact id={_color_id(id_contact)}  name [bold]{name}[/bold]")

    # Field list matches the actual `/contact/{id}/` payload schema.
    # Role / role_is are intentionally omitted — they're per-station
    # relationship data, exposed by `tos contact list --station S`.
    fields = [
        ("organization", contact.get("organization")),
        ("name", contact.get("name")),
        ("job_title", contact.get("job_title")),
        ("phone_primary", contact.get("phone_primary")),
        ("phone_secondary", contact.get("phone_secondary")),
        ("phone_tertiary", contact.get("phone_tertiary")),
        ("email", contact.get("email")),
        ("address", contact.get("address")),
        ("comment", contact.get("comment")),
        ("start_date", contact.get("start_date")),
        ("end_date", contact.get("end_date")),
        ("ssid", contact.get("ssid")),
    ]
    table = Table(title="Contact attributes")
    table.add_column("field")
    table.add_column("value")
    for label, value in fields:
        if value in (None, ""):
            rendered = "—"
        else:
            rendered = f"[{_STATION_VALUE_COLOR}]{value}[/{_STATION_VALUE_COLOR}]"
        table.add_row(label, rendered)
    console.print(table)


def _visit_main(argv, profile=None):
    """Handle ``tos visit <verb>`` subcommands.

    Vitjun (visit / maintenance) records live on an entity, alongside
    its attribute-value periods and entity-connection joins. The schema
    is generic on ``id_entity`` — both stations and devices can have
    them, though in current GPS data every vitjun is station-attached
    (device-attached vitjanir today are exclusively on meteorological
    sensors).

    Verbs:

      ``list --station S | --device <id> | --entity <id> [filters]``
                            Listing for one entity. Standard filter set
                            (--type, --reason, --since, --participants,
                            --open / --completed).
      ``show <id_maintenance>``
                            One vitjun's full detail, including the
                            ``maintenance_attribute_values`` rows.
      ``add --station S | --device <id> | --entity <id>
              --start DATE [--end DATE] [--type {on_site,remote}]
              [--participants EMAIL ...] [--reason CODE ...]
              [--work TEXT] [--comment TEXT] [--remaining TEXT]
              [--no-completed] [--no-dry-run]``
                            Create a new vitjun. Dry-run by default;
                            ``--no-dry-run`` commits.
      ``remove <id_maintenance> [--no-dry-run] [--commit]``
                            Permanently delete a vitjun created by
                            mistake. Shows the record first; dry-run by
                            default; ``--commit`` records the deleted row
                            in gps-tos-corrections ``deletions/``.

    Exit codes: 0 success, 1 lookup miss / no records / writer error,
    2 usage error.
    """
    import json as _json

    from .api.tos_client import TOSClient
    from .api.tos_writer import TOSWriter

    p = argparse.ArgumentParser(
        prog="tos visit",
        description=(
            "Inspect TOS vitjun (visit / maintenance) records. Vitjanir "
            "are entity-attached temporal records (id_maintenance "
            "namespace) — every visit hangs off an id_entity (station "
            "or device).\n\n"
            "Verbs:\n"
            "  list --station S        Vitjanir attached to station S.\n"
            "  list --device <id>      Vitjanir attached to a device by id_entity.\n"
            "  list --entity <id>      Escape hatch — any entity by id_entity.\n"
            "  show <id_maintenance>   One vitjun's full detail.\n"
            "  add ...                 Create a new vitjun (dry-run by default).\n"
            "  remove <id_maintenance> Delete a vitjun made by mistake (dry-run by default).\n"
            "  search --work TEXT      Fleet-wide free-text search.\n\n"
            "List accepts the standard visit-filter set: --type, "
            "--reason (repeatable), --since DATE, --participants SUBSTR, "
            "--open / --completed.\n\n"
            "TIP: for a FLEET cross-check, the visit.* selectors in "
            "'tos search' are the primary form —\n"
            "  tos search --epos 'visit.all ~ \"TOS reviewed\"'   # onboarded\n"
            "  tos search --epos 'visit.all !~ \"TOS reviewed\"'  # still to do\n"
            "'tos visit search' lists the matching VISIT rows (id + date) "
            "for drill-down.\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="verb", required=True)

    p_list = sub.add_parser(
        "list",
        help="List vitjanir attached to one entity (station / device).",
        description=(
            "List vitjun records for one entity. Exactly one of "
            "--station, --device, --entity is required.\n\n"
            "Default sort: start_time descending (most recent first). "
            "Use --json for machine-readable output, or pass the "
            "standard visit-filter set to narrow the listing."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    target_group = p_list.add_mutually_exclusive_group(required=True)
    target_group.add_argument(
        "--station",
        default=None,
        help="Station marker (e.g. HEDI) or display name. Primary affordance.",
    )
    target_group.add_argument(
        "--device",
        dest="device_id",
        type=int,
        default=None,
        help=(
            "Device id_entity. Useful for meteorological sensors and "
            "(eventually) device-lifecycle vitjanir on GPS receivers."
        ),
    )
    target_group.add_argument(
        "--entity",
        dest="entity_id",
        type=int,
        default=None,
        help=(
            "Escape hatch — any id_entity directly. Bypasses station/"
            "device naming entirely."
        ),
    )
    add_visit_filter_arguments(p_list)
    p_list.add_argument(
        "--json", action="store_true", help="Emit raw JSON instead of pretty."
    )
    p_list.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_list.add_argument("--port", type=int, default=443)

    p_show = sub.add_parser(
        "show",
        help="Show one vitjun's full detail by id_maintenance.",
        description=(
            "Display all fields for one vitjun, including the "
            "maintenance_attribute_values rows (with each row's "
            "id_maintenance_attribute_value — needed by the writer for "
            "updates). Use the id from `tos visit list`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_show.add_argument(
        "id_maintenance",
        type=int,
        help="The vitjun's id_maintenance (column 'id' in `tos visit list`).",
    )
    p_show.add_argument(
        "--json", action="store_true", help="Emit raw JSON instead of pretty."
    )
    p_show.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_show.add_argument("--port", type=int, default=443)

    p_add = sub.add_parser(
        "add",
        help="Create a new vitjun on an entity (station / device).",
        description=(
            "Create a new vitjun (visit / maintenance record). Three-call "
            "flow: POST /maintenances/id_entity/<id> → GET to discover "
            "auto-seeded attribute-value rows → PUT to fill them in.\n\n"
            "Dry-run by default — payloads are logged but not sent. Pass "
            "--no-dry-run to commit (requires TOS credentials: "
            "TOS_USERNAME/TOS_PASSWORD env vars, or the [tos] section in "
            "~/.config/database.cfg, or an interactive prompt).\n\n"
            "Target: --station S (resolves marker → id_entity), "
            "--device <id> (direct id_entity, semantically a device), "
            "--entity <id> (escape hatch — any id_entity)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_target_group = p_add.add_mutually_exclusive_group(required=True)
    add_target_group.add_argument(
        "--station",
        default=None,
        help="Station marker (e.g. HEDI) or display name. Primary affordance.",
    )
    add_target_group.add_argument(
        "--device",
        dest="device_id",
        type=int,
        default=None,
        help="Device id_entity. Device-attached vitjun (lifecycle tracker use).",
    )
    add_target_group.add_argument(
        "--entity",
        dest="entity_id",
        type=int,
        default=None,
        help="Escape hatch — any id_entity directly.",
    )
    p_add.add_argument(
        "--start",
        required=True,
        help=(
            "Visit start. ISO datetime or YYYY-MM-DD (promoted to "
            "midnight), or a token: 'now' (today, UTC) / 'start' "
            "(entity earliest_known). Example: --start 2026-05-30 or "
            "--start now."
        ),
    )
    p_add.add_argument(
        "--end",
        default=None,
        help=(
            "Visit end. Defaults to --start (instantaneous visit). "
            "Same date / datetime format or token ('now' / 'start') "
            "as --start."
        ),
    )
    p_add.add_argument(
        "--type",
        dest="visit_type",
        choices=["on_site", "remote"],
        default="on_site",
        help="on_site (Staðarvitjun, default) or remote (Fjarvitjun).",
    )
    p_add.add_argument(
        "--participants",
        action="append",
        dest="participants",
        default=None,
        metavar="EMAIL",
        help=(
            "Participant email (e.g. bgo@vedur.is). Repeatable; joined "
            "comma-separated for TOS. TOS resolves to "
            "participants_names on read."
        ),
    )
    p_add.add_argument(
        "--reason",
        action="append",
        dest="reasons",
        choices=sorted(MAINTENANCE_REASON_CODES),
        help=(
            "Reason code (change / repairs / inspection / improvements "
            "/ other). Repeatable; multiple reasons can be true on one "
            "vitjun."
        ),
    )
    p_add.add_argument(
        "--work",
        default=None,
        help='Free-text "Framkvæmt" / "Vinna" description.',
    )
    p_add.add_argument(
        "--comment",
        default=None,
        help='Free-text "Athugasemdir".',
    )
    p_add.add_argument(
        "--remaining",
        default=None,
        help='Free-text "Útistandandi" outstanding work.',
    )
    p_add.add_argument(
        "--no-completed",
        dest="no_completed",
        action="store_true",
        help=(
            "Mark the visit as open (completed=False). Use for long-"
            "running repairs / ongoing investigations. Default: closed."
        ),
    )
    p_add.add_argument(
        "--no-dry-run",
        dest="no_dry_run",
        action="store_true",
        help=(
            "Actually commit the writes. Without this flag, payloads "
            "are logged only (dry-run, default — matches `tos device add`)."
        ),
    )
    p_add.add_argument(
        "--json", action="store_true", help="Emit structured JSON summary."
    )
    p_add.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_add.add_argument("--port", type=int, default=443)

    p_remove = sub.add_parser(
        "remove",
        help="Permanently delete a vitjun created by mistake (dry-run by default).",
        description=(
            "Delete one vitjun by id_maintenance (DELETE "
            "/admin_maintenance_row/{id}, admin access). The record is read "
            "and shown first; an unknown id exits 1 without a write.\n\n"
            "Deletion erases the history. For a visit that really happened, "
            "correct it instead of deleting it.\n\n"
            "Dry-run by default; --no-dry-run deletes. --commit (with "
            "--no-dry-run) appends the deleted record to "
            "deletions/visit_deletions.jsonl in gps-tos-corrections and "
            "git-commits it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_remove.add_argument(
        "id_maintenance",
        type=int,
        help="The vitjun's id_maintenance (column 'id' in `tos visit list`).",
    )
    p_remove.add_argument(
        "--no-dry-run",
        dest="no_dry_run",
        action="store_true",
        help="Actually delete. Without this flag nothing is sent (dry-run).",
    )
    p_remove.add_argument(
        "--commit",
        action="store_true",
        help=(
            "After a live delete, record the deleted vitjun in the "
            "gps-tos-corrections repo (deletions/visit_deletions.jsonl) and "
            "git-commit it. Best-effort; never fails the delete."
        ),
    )
    p_remove.add_argument(
        "--json", action="store_true", help="Emit structured JSON summary."
    )
    p_remove.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_remove.add_argument("--port", type=int, default=443)

    p_search = sub.add_parser(
        "search",
        help="Fleet-wide free-text search across every station's vitjanir",
        description=(
            "Search the vitjanir (visit / maintenance) of every station in "
            "the domain by free text on the work field — the fleet-level "
            "complement to `tos visit list --station S`, which only sees "
            "one station.\n\n"
            "Use case: cross-check EPOS onboarding. The onboarding pipeline "
            "records a standard remote vitjun whose work starts 'TOS "
            "reviewed…', so\n"
            "  tos visit search --epos --work 'TOS reviewed' --missing\n"
            "lists exactly the EPOS stations still to onboard. Without "
            "--missing it lists the stations that HAVE a match.\n\n"
            "--work and --type are optional and AND-ed; with neither, any "
            "visit matches (so --missing means 'stations with no visits "
            "at all').\n\n"
            "TIP: for a station-level YES/NO cross-check, the visit.* "
            "selectors in 'tos search' are the primary form —\n"
            "  tos search --epos 'visit.all ~ \"TOS reviewed\"'   # onboarded\n"
            "  tos search --epos 'visit.all !~ \"TOS reviewed\"'  # still to do\n"
            "This verb lists the matching VISIT rows (id + date) instead, "
            "for drill-down."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_search.add_argument(
        "--work",
        default=None,
        help="Case-insensitive substring match on the visit work field.",
    )
    p_search.add_argument(
        "--type",
        dest="visit_type",
        choices=["on_site", "remote"],
        default=None,
        help="Restrict to a visit type (on_site / remote).",
    )
    p_search.add_argument(
        "expressions",
        nargs="*",
        metavar="EXPRESSION",
        help=(
            "Station-attribute predicate 'code OP value' (OP = != ~ !~), "
            "repeatable, AND-ed — the SAME scope language as 'tos search', "
            "so any cross-check can be narrowed to a station subset: "
            "'subtype = GPS stöð', 'marker ~ HVE*', 'station_status != "
            "discontinued', etc."
        ),
    )
    p_search.add_argument(
        "--epos",
        action="store_true",
        help="Sugar for 'in_network_epos = true'.",
    )
    p_search.add_argument(
        "--no-epos",
        action="store_true",
        help="Sugar for 'in_network_epos != true' (absent also counts).",
    )
    p_search.add_argument(
        "--active-gps",
        action="store_true",
        help="Sugar for the operational IMO GNSS fleet (same as tos search).",
    )
    p_search.add_argument(
        "--discontinued",
        action="store_true",
        help="Sugar for 'date_end != null' (station has an end date).",
    )
    p_search.add_argument(
        "--continuous",
        action="store_true",
        help="Sugar for 'continuity = continuous'.",
    )
    p_search.add_argument(
        "--campaign",
        action="store_true",
        help="Sugar for 'continuity = campaign'.",
    )
    p_search.add_argument(
        "--no-ice",
        action="store_true",
        help="Sugar for 'geological_characteristic != ice'.",
    )
    p_search.add_argument(
        "--domain",
        default="geophysical",
        help="Station domain to search (default: geophysical).",
    )
    p_search.add_argument(
        "--missing",
        action="store_true",
        help="Report stations WITHOUT a matching visit instead of with one.",
    )
    p_search.add_argument(
        "--markers-only",
        action="store_true",
        help="Print one 4-char marker per line (pipe/xargs friendly).",
    )
    p_search.add_argument(
        "--json", action="store_true", help="Emit a structured JSON payload."
    )
    p_search.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_search.add_argument("--port", type=int, default=443)

    args = p.parse_args(argv)

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    client = TOSClient(base_url=base_url)

    if args.verb == "list":
        # Resolve the target entity. Three input styles:
        #   --station S      → marker / display-name resolution
        #   --device <id>    → direct id_entity (no resolution)
        #   --entity <id>    → direct id_entity (no resolution)
        # Device vs entity is semantic only — both feed the same
        # endpoint. The split exists so `--device` reads naturally on
        # the operator's eye for the eventual lifecycle-tracker use case.
        if args.station is not None:
            id_entity = _resolve_parent_id(
                client,
                station_marker=args.station,
                predicate=(profile.admits_station if profile is not None else None),
            )
            if id_entity is None:
                print(
                    f"No station found for marker {args.station!r}",
                    file=sys.stderr,
                )
                return 1
            target_label = args.station
            target_kind = "station"
        elif args.device_id is not None:
            id_entity = args.device_id
            target_label = f"device {id_entity}"
            target_kind = "device"
        else:
            id_entity = args.entity_id
            target_label = f"entity {id_entity}"
            target_kind = "entity"

        rows = client.list_maintenance_visits(id_entity)
        rows = apply_visit_filters(rows, args)
        # Most recent first — operators usually want the latest visit
        # at the top, drilling backwards in time.
        rows = sorted(rows, key=lambda r: r.get("start_time") or "", reverse=True)

        if args.json:
            payload = {
                "target_kind": target_kind,
                "target_label": target_label,
                "id_entity": id_entity,
                "visits": rows,
            }
            print(_json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        from rich.console import Console

        console = Console()
        _render_visits_table(
            console,
            rows,
            title=f"Vitjanir — {len(rows)} record(s) for {target_label}",
        )
        if rows:
            console.print()
            sample_id = rows[0].get("id")
            console.print(f"[dim]Drill: tos visit show {sample_id}[/dim]")
        return 0

    if args.verb == "show":
        visit = client.get_maintenance_visit(args.id_maintenance)
        if not visit:
            print(
                f"No vitjun found for id_maintenance={args.id_maintenance}",
                file=sys.stderr,
            )
            return 1
        if args.json:
            print(_json.dumps(visit, ensure_ascii=False, indent=2))
            return 0
        from rich.console import Console

        console = Console()
        _render_visit_detail(console, visit)
        return 0

    if args.verb == "add":
        # Resolve target via the same three-way affordance as `list`.
        if args.station is not None:
            id_entity = _resolve_parent_id(
                client,
                station_marker=args.station,
                predicate=(profile.admits_station if profile is not None else None),
            )
            if id_entity is None:
                print(
                    f"No station found for marker {args.station!r}",
                    file=sys.stderr,
                )
                return 1
            target_label = f"station {args.station}"
        elif args.device_id is not None:
            id_entity = args.device_id
            target_label = f"device {id_entity}"
        else:
            id_entity = args.entity_id
            target_label = f"entity {id_entity}"

        # Writer setup. Dry-run by default — matches `tos device add`.
        dry_run = not args.no_dry_run
        writer = TOSWriter(base_url=base_url, dry_run=dry_run)

        # Participants: TOS expects comma-joined emails. CLI accepts
        # repeatable --participants for ergonomics.
        participants_str = ",".join(args.participants) if args.participants else ""

        # Resolve symbolic date tokens the same way the apply ACTION
        # verbs do — `now` → today (UTC), `start` → the entity's
        # earliest_known. Non-token strings pass through unchanged, so
        # `--start 2026-07-14` and full ISO datetimes are unaffected.
        # Without this, `--start now` reaches TOS raw → 422 (too short).
        start_resolved, err = _resolve_date_token(args.start, id_entity, writer)
        if err is not None:
            print(f"--start: {err}", file=sys.stderr)
            return 1
        end_resolved = args.end
        if args.end is not None:
            end_resolved, err = _resolve_date_token(args.end, id_entity, writer)
            if err is not None:
                print(f"--end: {err}", file=sys.stderr)
                return 1

        # Dry-run preview before invoking the writer — surfaces what
        # would be POSTed even when the writer's own log is muted.
        if dry_run and not args.json:
            print(
                f"DRY RUN: would add vitjun on {target_label} (id_entity={id_entity})"
            )
            print(f"         start_time      = {start_resolved}")
            print(f"         end_time        = {end_resolved or start_resolved}")
            print(f"         maintenance_type= {args.visit_type}")
            print(
                f"         reasons         = "
                f"{','.join(args.reasons) if args.reasons else '(none)'}"
            )
            print(f"         participants    = {participants_str or '(none)'}")
            print(f"         work            = {args.work or '(none)'}")
            print(f"         comment         = {args.comment or '(none)'}")
            print(f"         remaining       = {args.remaining or '(none)'}")
            print(f"         completed       = {not args.no_completed}")
            print()

        # The writer can only detect an unstorable reason AFTER the POST, when
        # TOS reveals which reason rows it seeded — too late for a dry run to
        # help. These two are already documented (MAINTENANCE_REASON_DISPLAY)
        # as unused in the GPS fleet, and live TOS seeds no row for them, so
        # flag them here, while the operator can still change the command.
        _unstorable = sorted(set(args.reasons or []) & {"inspection", "other"})
        if _unstorable and not args.json:
            print(
                f"⚠️  reason {', '.join(_unstorable)}: TOS seeds no attribute row "
                f"for this on GPS station vitjanir, so it will NOT be stored "
                f"(the vitjun itself and its work/comment text are unaffected). "
                f"Stored reasons are: change, repairs, improvements.",
                file=sys.stderr,
            )

        # Writer validates reason codes + maintenance_type + dates;
        # surface ValueError as exit 1 with the writer's message.
        try:
            result = writer.add_maintenance_visit(
                id_entity,
                start_time=start_resolved,
                end_time=end_resolved,
                maintenance_type=args.visit_type,
                participants=participants_str,
                reasons=args.reasons,
                work=args.work,
                comment=args.comment,
                remaining=args.remaining,
                completed=not args.no_completed,
            )
        except ValueError as exc:
            print(f"add_maintenance_visit failed: {exc}", file=sys.stderr)
            return 1

        new_id = result.get("id_maintenance")
        if args.json:
            payload = {
                "id_entity": id_entity,
                "target": target_label,
                "dry_run": dry_run,
                "id_maintenance": new_id,
                "params": {
                    "start_time": start_resolved,
                    "end_time": end_resolved or start_resolved,
                    "maintenance_type": args.visit_type,
                    "participants": participants_str,
                    "reasons": args.reasons or [],
                    "work": args.work,
                    "comment": args.comment,
                    "remaining": args.remaining,
                    "completed": not args.no_completed,
                },
                "result": result,
            }
            print(_json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return 0

        suffix = " (dry-run)" if dry_run else ""
        id_str = new_id if new_id else "<would be assigned>"
        print(f"Created vitjun id_maintenance={id_str} on {target_label}{suffix}")
        if not dry_run and isinstance(new_id, int):
            print(f"Drill: tos visit show {new_id}")
        return 0

    if args.verb == "remove":
        return _visit_remove_main(args, client, base_url)

    if args.verb == "search":
        return _visit_search_main(args, profile)

    return 2


def _visit_remove_main(args, client, base_url: str) -> int:
    """``tos visit remove <id>``: delete one vitjun, showing it first.

    The record is read before anything else, so an unknown id (a typo)
    exits 1 with no write, and the operator sees what the id points at
    before confirming with ``--no-dry-run``. The same pre-read is what
    ``--commit`` records: the delete erases the row, so a bare id would
    be an opaque audit trail.
    """
    import json as _json

    import requests

    from .api.tos_writer import TOSWriter

    dry_run = not args.no_dry_run
    if dry_run and args.commit:
        print(
            "note: --commit has no effect without --no-dry-run (dry-run makes no "
            "TOS change to record)",
            file=sys.stderr,
        )

    visit = client.get_maintenance_visit(args.id_maintenance)
    if not visit:
        print(
            f"No vitjun found for id_maintenance={args.id_maintenance}; "
            "nothing removed",
            file=sys.stderr,
        )
        return 1

    # work and the owning entity live on the attribute-value rows, as in
    # _render_visit_detail; the visit itself carries neither
    av_rows = visit.get("maintenance_attribute_values") or []
    work = next(
        (str(a.get("value") or "") for a in av_rows if a.get("code") == "work"), ""
    )
    entity = next((a.get("id_entity") for a in av_rows if a.get("id_entity")), "?")
    summary = (
        f"id={args.id_maintenance} entity={entity} "
        f"start={(visit.get('start_time') or '?')[:10]} "
        f"type={visit.get('maintenance_type') or '-'} "
        f"work={(work or '-')[:60]!r}"
    )

    # A dry-run needs no writer: the record is already read (no login), and
    # TOSWriter logs in even when it only logs the request.
    result: Any = "dry-run: nothing sent"
    if not dry_run:
        writer = TOSWriter(base_url=base_url, dry_run=False)
        try:
            result = writer.delete_maintenance(args.id_maintenance)
        except (ValueError, requests.RequestException) as exc:
            # a timeout at login or at the DELETE: say so in one line; the
            # visit may or may not be gone, so point at the check
            print(
                f"remove failed: {exc}\n"
                f"check with: tos visit show {args.id_maintenance}",
                file=sys.stderr,
            )
            return 1

    if args.json:
        print(
            _json.dumps(
                {
                    "verb": "remove",
                    "id_maintenance": args.id_maintenance,
                    "dry_run": dry_run,
                    "visit": visit,
                    "result": str(result),
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
    elif dry_run:
        print(f"Would remove vitjun {summary} (dry-run; --no-dry-run deletes)")
    else:
        print(f"Removed vitjun {summary}")

    if not dry_run and args.commit:
        _audit_log_contact_change(
            action="visit_delete",
            subdir="deletions",
            filename="visit_deletions.jsonl",
            record={"id_maintenance": args.id_maintenance, "deleted": visit},
            commit_msg=f"deletions: remove vitjun {args.id_maintenance}",
        )
    return 0


def _visit_search_main(args, profile=None) -> int:
    """Fleet-wide free-text search of vitjanir (``tos visit search``).

    Fetches every station in the geophysical domain (one bulk call), then
    per station lists its visits and filters on ``--work`` (case-insensitive
    substring) and ``--type``. ``--missing`` inverts the report to the
    stations WITHOUT a match — the cross-check for 'which stations are
    still to onboard' (``--epos --work 'TOS reviewed' --missing``).

    ``profile`` (a :class:`search_selectors.Profile`) pins the scope to one
    discipline, exactly as ``tos search`` does — ``tosGPS visit search``
    narrows to ``subtype = GPS stöð`` and refuses attributes the GPS group
    does not curate, because a fleet-wide visit query is precisely the
    unconstrained behaviour a profile exists to narrow.
    """
    import json as _json

    from rich.console import Console
    from rich.table import Table

    from . import search as search_mod
    from .api.tos_client import TOSClient

    _prog = f"tos{profile.name}" if profile else "tos"

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    client = TOSClient(base_url=base_url)

    try:
        fleet = search_mod.fetch_fleet(client, domain=args.domain)
    except Exception as exc:  # noqa: BLE001
        print(f"{_prog} visit search: fleet fetch failed: {exc}", file=sys.stderr)
        return 1

    # Scope by the same predicate language as `tos search` — positional
    # expressions plus the shared sugar flags (--epos/--active-gps/...).
    predicates = []
    try:
        for expr in args.expressions:
            for part in search_mod.split_expression_list(expr):
                predicates.append(search_mod.parse_expression(part))
    except ValueError as exc:
        print(f"{_prog} visit search: {exc}", file=sys.stderr)
        return 2

    # ---- Profile gate + subtype pin (mirror _search_main) ---------------
    if profile is not None:
        offenders = [p for p in predicates if not profile.allows(p.namespace, p.code)]
        if offenders:
            for p in offenders:
                print(
                    f"{_prog} visit search: "
                    f"{_profile_reject(profile, p.namespace, p.code, p.selector, verb='visit search')}",
                    file=sys.stderr,
                )
            return 2
        explicit = [p for p in predicates if p.code == "subtype"]
        conflicting = [
            p
            for p in explicit
            if search_mod.norm_value(p.value) != search_mod.norm_value(profile.subtype)
            or p.op != "="
        ]
        if conflicting:
            print(
                f"{_prog} visit search: tos{profile.name} is pinned to "
                f"'subtype = {profile.subtype}' — drop "
                f"{conflicting[0].describe()!r}, or use plain 'tos visit "
                f"search' to query other station types.",
                file=sys.stderr,
            )
            return 2
        if not explicit:
            predicates.insert(0, search_mod.Predicate("subtype", "=", profile.subtype))

    predicates.extend(search_mod.sugar_predicates(args))
    if predicates:
        fleet = search_mod.filter_by_predicates(fleet, predicates)

    needle = (args.work or "").lower()
    vtype = args.visit_type

    matches: "dict[str, list]" = {}
    no_match: "list[str]" = []
    rows: "list[dict]" = []
    for ent in fleet:
        eid = ent.get("id_entity") or ent.get("id_lvl_two")
        marker = search_mod.open_value(ent, "marker") or "?"
        if eid is None:
            continue
        try:
            visits = client.list_maintenance_visits(int(eid)) or []
        except Exception:  # noqa: BLE001 - one bad station must not abort the sweep
            visits = []
        hits = []
        for v in visits:
            if vtype and v.get("maintenance_type") != vtype:
                continue
            if needle and needle not in str(v.get("work") or "").lower():
                continue
            hits.append(v)
        if hits:
            matches[marker] = hits
            for v in hits:
                rows.append(
                    {
                        "marker": marker,
                        "id": v.get("id"),
                        "start_time": v.get("start_time"),
                        "maintenance_type": v.get("maintenance_type"),
                        "work": v.get("work"),
                    }
                )
        else:
            no_match.append(marker)

    matches = dict(sorted(matches.items()))
    no_match = sorted(no_match)

    # Scope label for the summary + table title.
    scope = "EPOS " if args.epos else ""
    if args.active_gps:
        scope = "active-GPS "
    if args.expressions:
        scope = "scoped "
    constraint = []
    if needle:
        constraint.append(f"work ~ {args.work!r}")
    if vtype:
        constraint.append(f"type = {vtype}")
    if args.expressions:
        constraint.extend(args.expressions)
    con = f" ({', '.join(constraint)})" if constraint else " (any visit)"

    if args.json:
        payload = {
            "scope": f"{scope}stations".strip(),
            "constraint": con.strip(),
            "matched": len(matches),
            "missing": len(no_match),
            "total": len(fleet),
            "stations_with_match": [
                {"marker": m, "visits": [v["id"] for v in vs]}
                for m, vs in matches.items()
            ],
            "stations_without_match": no_match,
            "rows": rows,
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.markers_only:
        for m in no_match if args.missing else list(matches):
            print(m)
        return 0

    console = Console()
    if args.missing:
        title = f"{scope}stations WITHOUT a matching visit{con}"
        table = Table(title=title)
        table.add_column("marker", style="cyan")
        table.add_column("name")
        for m in no_match:
            ent = next(
                (e for e in fleet if (search_mod.open_value(e, "marker") or "?") == m),
                {},
            )
            table.add_row(m, search_mod.open_value(ent, "name") or "")
        console.print(table)
        console.print(
            f"[dim]{len(no_match)} of {len(fleet)} {scope}stations have no "
            f"matching visit.[/dim]"
        )
        return 0

    table = Table(title=f"{scope}stations with a matching visit{con}")
    table.add_column("marker", style="cyan")
    table.add_column("visit", justify="right")
    table.add_column("date")
    table.add_column("type")
    table.add_column("work", max_width=60)
    for r in sorted(rows, key=lambda r: (r["marker"], str(r["start_time"] or ""))):
        table.add_row(
            r["marker"],
            str(r["id"] or ""),
            (str(r["start_time"] or "")[:10]),
            r["maintenance_type"] or "",
            (str(r["work"]) or "")[:60],
        )
    console.print(table)
    console.print(
        f"[dim]{len(matches)} of {len(fleet)} {scope}stations have a matching "
        f"visit; {len(no_match)} do not. Re-run with --missing to list the "
        f"latter.[/dim]"
    )
    return 0


def _render_visits_table(
    console,
    visits: List[Dict[str, Any]],
    *,
    title: str,
    source_label_col: Optional[str] = None,
) -> None:
    """Render a vitjun list table.

    Columns: id, start_time, type, reasons, participants, completed,
    work-summary. ``end_time`` is suppressed by default — most visits
    are instantaneous (``end_time == start_time``) and the column adds
    visual noise. Drill via ``tos visit show <id>`` for full detail.

    When ``source_label_col`` is given, a second column with that
    header is inserted between ``id`` and ``start``; each row's value
    comes from the per-row ``__source_label`` key (added by the
    aggregator in ``_station_show_main``). Used to show "station HEDI"
    vs "device 4830 (gnss_receiver)" attribution in the station-show
    aggregated view.
    """
    from rich.table import Table

    if not visits:
        console.print(title)
        console.print("  (no vitjanir on file)")
        return

    table = Table(title=title)
    table.add_column("id", justify="right")
    if source_label_col is not None:
        table.add_column(source_label_col)
    table.add_column("start")
    table.add_column("type")
    table.add_column("reasons")
    table.add_column("participants")
    table.add_column("done")
    table.add_column("work (first line)")

    for v in visits:
        vid = v.get("id")
        start = (v.get("start_time") or "")[:10]
        vtype = v.get("maintenance_type") or "—"
        type_color = "green" if vtype == "on_site" else "blue"
        vtype_cell = f"[{type_color}]{vtype}[/{type_color}]"
        reasons = (v.get("reason") or "").replace(",", ", ") or "—"
        participants = v.get("participants_names") or v.get("participants") or "—"
        completed = v.get("completed")
        if completed is True:
            done_cell = "[green]yes[/green]"
        elif completed is False:
            done_cell = "[yellow]open[/yellow]"
        else:
            done_cell = "—"
        work = (v.get("work") or "").splitlines()
        work_first = (work[0] if work else "") or "—"
        if len(work_first) > 60:
            work_first = work_first[:57] + "..."
        row_cells = [str(vid) if vid is not None else "?"]
        if source_label_col is not None:
            row_cells.append(str(v.get("__source_label") or "?"))
        row_cells.extend(
            [start, vtype_cell, reasons, str(participants), done_cell, work_first]
        )
        table.add_row(*row_cells)
    console.print(table)


def _trim_visits_for_show(
    visits: List[Dict[str, Any]],
    *,
    show_all: bool,
    max_closed: int = 3,
) -> "tuple[List[Dict[str, Any]], int]":
    """Trim a visit list for the per-entity 'Recent visits' section.

    Default view (``show_all=False``): every open visit + the
    ``max_closed`` most-recent closed visits. ``show_all=True``:
    every visit, no trim. Returns ``(visible_rows, hidden_count)``
    so the caller can hint at how many more visits exist.

    Sort within each group: start_time descending (most-recent first).
    The composed return list preserves "open first, then closed
    newest-first" — same operator-eye ordering as `tos visit list`.
    """
    by_recency = sorted(visits, key=lambda v: v.get("start_time") or "", reverse=True)
    if show_all:
        return by_recency, 0
    open_rows = [v for v in by_recency if not v.get("completed")]
    closed_rows = [v for v in by_recency if v.get("completed")]
    visible_closed = closed_rows[:max_closed]
    hidden = len(closed_rows) - len(visible_closed)
    return open_rows + visible_closed, hidden


def _render_visit_detail(console, visit: Dict[str, Any]) -> None:
    """Render one vitjun's full detail (the `show` verb output).

    Header (id / type / dates / completed / participants / reasons) +
    a free-text panel (work / comment / remaining) + the
    ``maintenance_attribute_values`` rows with each row's
    ``id_maintenance_attribute_value`` (needed by the writer for
    updates).

    The detail endpoint doesn't carry ``id_entity`` or a flat
    ``reason`` / ``work`` / ``comment`` / ``remaining`` field —
    everything except the header columns lives in
    ``maintenance_attribute_values``. We source from there.
    """
    from rich.table import Table

    vid = visit.get("id_maintenance") or visit.get("id")
    vtype = visit.get("maintenance_type") or "—"
    start = visit.get("start_time") or "—"
    end = visit.get("end_time") or "—"
    completed = visit.get("completed")
    completed_label = (
        "yes" if completed is True else "open" if completed is False else "—"
    )
    completed_color = (
        "green" if completed is True else "yellow" if completed is False else ""
    )

    # Build a code → (id_av, value) lookup from the attribute_value rows.
    # This is the only place ``work`` / ``comment`` / ``remaining`` /
    # ``reason_*`` actually live in the detail payload.
    av_rows: List[Dict[str, Any]] = visit.get("maintenance_attribute_values") or []
    by_code: Dict[str, Dict[str, Any]] = {
        (av.get("code") or ""): av for av in av_rows if av.get("code")
    }

    # Active reason codes — booleans on the attribute_value rows.
    active_reasons = [
        code[len("reason_") :]
        for code, av in by_code.items()
        if code.startswith("reason_") and str(av.get("value")).lower() == "true"
    ]
    reasons_display = (
        ", ".join(MAINTENANCE_REASON_DISPLAY.get(c, c) for c in active_reasons) or "—"
    )

    header = Table(title=f"Vitjun {vid}", show_header=False)
    header.add_column("field", style="bold")
    header.add_column("value")
    header.add_row("id_maintenance", str(vid) if vid is not None else "?")
    header.add_row(
        "maintenance_type",
        f"[{'green' if vtype == 'on_site' else 'blue'}]{vtype}[/]",
    )
    header.add_row("start_time", str(start))
    header.add_row("end_time", str(end))
    header.add_row(
        "completed",
        (
            f"[{completed_color}]{completed_label}[/]"
            if completed_color
            else completed_label
        ),
    )
    header.add_row(
        "participants",
        str(visit.get("participants_names") or visit.get("participants") or "—"),
    )
    header.add_row("reasons", reasons_display)
    console.print(header)

    # Free-text fields, sourced from attribute_value rows. Always render
    # so the operator sees which slots exist on a vitjun at a glance,
    # even when empty.
    text_table = Table(title="Notes", show_header=False)
    text_table.add_column("field", style="bold")
    text_table.add_column("text")
    for code in ("work", "comment", "remaining"):
        av = by_code.get(code) or {}
        val = av.get("value") or "—"
        text_table.add_row(code, str(val))
    console.print()
    console.print(text_table)

    # Raw attribute_value rows — same shape the writer needs for
    # updates. Always shown (low-cost; the writer-to-be will copy
    # id_maintenance_attribute_value values from here).
    if av_rows:
        av_table = Table(title=f"maintenance_attribute_values — {len(av_rows)} row(s)")
        av_table.add_column("id_av", justify="right")
        av_table.add_column("code")
        av_table.add_column("value")
        for av in av_rows:
            av_table.add_row(
                str(av.get("id_maintenance_attribute_value") or "?"),
                str(av.get("code") or "?"),
                str(av.get("value") or "—"),
            )
        console.print()
        console.print(av_table)


def _fleet_main(argv, profile=None):
    """Handle ``tos fleet <verb>`` subcommands.

    Fleet-wide orchestrators that loop the single-station verbs across
    every GNSS station in ``stations.cfg``. Phase 4 of the
    [[station_triage_orchestrator]] sequence — see CLAUDE.md.

    Verbs:

      ``triage``  Generate per-station triage files across the fleet.
                  Clean stations are skipped by default (no findings,
                  no file). Files land under
                  ``<station>/<station>_audit_<DATE>.txt``.

      ``status``  Run the verify oracle in bulk and emit a fleet
                  summary table. No disk writes. Exit code mirrors
                  ``tos station verify``: 0 clean fleet, 1 any
                  findings, 2 any audit failure.

    Both verbs share the same filter set:

      ``--include STN1 STN2``  whitelist station markers
      ``--exclude STN3``       blacklist station markers
      ``--limit N``            stop after N stations (test helper)
      ``--with-archive``       also run verify-from-rinex (slow at
                               fleet scale — 173 archive walks)

    A fleet run is sequential and takes 5-15 minutes on a warm cache.
    Progress is printed to stderr; per-station summaries go to stdout.
    """
    import argparse as _argparse
    import json as _json
    import sys as _sys

    p = _argparse.ArgumentParser(
        prog="tos fleet",
        description=(
            "Fleet-wide orchestrators for GPS/GNSS metadata QC.\n\n"
            "Loop the per-station audit verbs (`tos station verify` /\n"
            "`tos station triage`) across every GNSS station listed in\n"
            "`stations.cfg` (~173 stations on the IMO network) and\n"
            "aggregate the results into one report.\n\n"
            "WHEN TO USE\n"
            "  Daily health check       → `tos fleet status` (read-only)\n"
            "  Cron / CI gate           → `tos fleet status --json`\n"
            "  Bulk metadata cleanup    → `tos fleet triage` → edit →\n"
            "                             `tos audit apply`\n"
            "  Spot check a subset      → `--include STN1 STN2 …`\n"
            "  Archive cross-check      → `--with-archive` (slow at\n"
            "                             fleet scale; warn auto-emits)\n\n"
            "VERBS\n"
            "  status   Bulk verify oracle — runs every audit against\n"
            "           every station; emits a fleet dashboard table\n"
            "           sorted by findings desc. No disk writes. Exit\n"
            "           code:  0 = all clean, 1 = any findings,\n"
            "           2 = any audit raised. Same exit semantics as\n"
            "           single-station `tos station verify`, so cron /\n"
            "           CI can tell 'fleet needs work' from\n"
            "           'oracle broken'.\n\n"
            "  triage   Generate per-station ACTION-style triage files\n"
            "           under `<STN>/<STN>_audit_<DATE>.txt`.\n"
            "           Clean stations are skipped by default — the\n"
            "           operator only sees files for stations needing\n"
            "           attention. The generated file is the input to\n"
            "           `tos audit apply` (dry-run first, then `--apply`).\n\n"
            "FLEET OPERATOR WORKFLOW\n"
            "  1. `tos fleet status`               # is anything broken?\n"
            "  2. `tos fleet triage --include X`   # produce triage files\n"
            "                                      # for stations of\n"
            "                                      # interest\n"
            "  3. `$EDITOR x/*.txt`    # review + uncomment\n"
            "                                      # ACTION lines\n"
            "  4. `tos audit apply <file>`         # dry-run\n"
            "  5. `tos audit apply <file> --apply` # commit\n"
            "  6. `tos fleet status --include X`   # confirm clean\n"
            "  7. `git commit x/*.txt` # provenance\n\n"
            "PERFORMANCE\n"
            "  Sequential by design. A narrow run (`--include HEDI SAVI`)\n"
            "  takes a few seconds. A full fleet sweep is 5-15 min on a\n"
            "  warm cache; `--with-archive` adds ~10s per station for\n"
            "  the cold-archive walk (30+ min for a full fleet sweep —\n"
            "  consider `--limit N` for first runs).\n\n"
            "  Progress is printed to stderr; the aggregate table /\n"
            "  JSON payload goes to stdout, so `tos fleet status --json\n"
            "  > today.json` works cleanly.\n\n"
            "OUTPUT TABLE COLUMNS  (text mode)\n"
            "  mark   ✓ clean / ✗ findings / ‽ audit raised\n"
            "  STN    station marker (4-letter)\n"
            "  id     id_entity in TOS\n"
            "  find   total findings (sum of all audits)\n"
            "  miss   missing required attributes\n"
            "  date   suspicious attribute dates (e.g. 2014-10-17\n"
            "         cleanup-artifact backdates)\n"
            "  rinex  archive cross-check findings (with --with-archive)\n"
            "  notes  first failure note if status=failed\n\n"
            "EXAMPLES\n"
            "  tos fleet status\n"
            "  tos fleet status --include HEDI SAVI\n"
            "  tos fleet status --show-clean --json > fleet.json\n"
            "  tos fleet status --no-suppressions   # surface what\n"
            "                                       # SUPPRESS files\n"
            "                                       # hide\n"
            "  tos fleet triage --include HEDI\n"
            "  tos fleet triage --exclude OLKE SVIN  # skip known-broken\n"
            "  tos fleet triage --limit 5           # smoke test\n"
            "  tos fleet status --with-archive --include HOFN\n\n"
            "SEE ALSO\n"
            "  tos station verify <STN>   single-station oracle\n"
            "  tos station triage <STN>   single-station triage file\n"
            "  tos station show <STN>     current-state inspection\n"
            "  tos audit apply <file>     consume a triage file"
        ),
        formatter_class=_argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="verb", required=True)

    def _add_common_filters(sp):
        sp.add_argument(
            "--include",
            nargs="+",
            default=None,
            metavar="STN",
            help=(
                "Restrict the run to these 4-letter station markers "
                "(case-insensitive, space-separated, e.g. `--include "
                "HEDI SAVI`). Applied BEFORE marker-to-id resolution, "
                "so a 2-station run makes ~2 HTTP calls, not 173. "
                "Pairs well with `--with-archive` to keep the slow "
                "path bounded."
            ),
        )
        sp.add_argument(
            "--exclude",
            nargs="+",
            default=None,
            metavar="STN",
            help=(
                "Skip these station markers (case-insensitive, space-"
                "separated). Useful for stations with known-broken "
                "audit state that you don't want polluting the fleet "
                "summary during routine runs."
            ),
        )
        sp.add_argument(
            "--limit",
            type=int,
            default=None,
            metavar="N",
            help=(
                "Stop after N stations (applied AFTER include/exclude "
                "filters). Use for smoke-testing the pipeline without "
                "waiting for the full fleet — e.g. `--limit 5` runs "
                "in a few seconds."
            ),
        )
        sp.add_argument(
            "--stations-cfg",
            type=Path,
            default=None,
            metavar="PATH",
            help=(
                "Override the stations.cfg path. Section names in the "
                "cfg are the marker list — one section per station. "
                "Defaults to $GPS_CONFIG_PATH/stations.cfg → "
                "~/.config/gpsconfig/stations.cfg. Useful for running "
                "against a snapshot or staging cfg."
            ),
        )
        sp.add_argument(
            "--catalog",
            type=Path,
            default=None,
            help=(
                "Override the attribute-codes catalog path "
                "(data/attribute_codes.yaml). Audits use the catalog "
                "to know which attributes are required + their "
                "defaults. Override for testing against an updated "
                "catalog without committing it."
            ),
        )
        sp.add_argument(
            "--no-suppressions",
            action="store_true",
            help=(
                "Bypass per-audit SUPPRESS files entirely. SUPPRESS "
                "lines silence known-acceptable violations (e.g. a "
                "specific station's missing antenna_height that was "
                "manually verified). Pass this to find out what stale "
                "SUPPRESS lines are hiding — fleet-wide audit hygiene."
            ),
        )
        sp.add_argument(
            "--suppressions",
            type=Path,
            default=None,
            help=(
                "Override the suppression file directory. Each audit "
                "consults its own filename (attribute_dates.txt / "
                "missing_attributes.txt) in this dir."
            ),
        )
        _add_archive_arguments(sp)
        _add_coverage_arguments(sp)
        sp.add_argument(
            "--json",
            action="store_true",
            help=(
                "Emit machine-readable JSON instead of the text table. "
                "Shape: {run_kind, generated_at, totals, exit_code, "
                "results: [{station, station_id, status, "
                "findings_count, ...}, ...]}. Designed for `jq` and "
                "dashboard ingestion."
            ),
        )

    p_tri = sub.add_parser(
        "triage",
        help=(
            "Generate per-station triage files across the fleet. "
            "Clean stations are skipped by default."
        ),
        description=(
            "Generate combined-audit ACTION-style triage files for "
            "every GNSS station in stations.cfg.\n\n"
            "Each triage file aggregates every audit's findings for "
            "ONE station: missing required attributes, suspicious "
            "attribute dates, and (with `--with-archive`) RINEX vs TOS "
            "discrepancies. Each finding emits a SUGGESTED, "
            "COMMENTED-OUT ACTION line. The operator reviews + "
            "uncomments lines they agree with, fills any `<FILL_VALUE>` "
            "placeholders, then runs `tos audit apply <file>` to "
            "commit. Nothing is written to TOS by this command.\n\n"
            "BY DEFAULT only stations with at least one finding (or an "
            "audit failure) produce a file — the operator's working "
            "directory stays clean of empty inventory files. Pass "
            "`--include-clean` to write a file for every station "
            "regardless (full inventory; useful for git-tracked "
            "snapshot work).\n\n"
            "OUTPUT LAYOUT\n"
            "  <stn>/<stn>_audit_<YYYYMMDD>.txt\n"
            "    one subdirectory per station, one dated file per\n"
            "    run-day. Same-day re-runs overwrite that day's file;\n"
            "    tomorrow produces a new dated file alongside (the\n"
            "    YYYYMMDD slug is the only thing that changes).\n\n"
            "  Override the root with `--out-dir DIR`; the per-station\n"
            "  subdirectory structure is preserved under whatever\n"
            "  root you pick.\n\n"
            "TYPICAL WORKFLOW\n"
            "  tos fleet triage --include HEDI SAVI\n"
            "  $EDITOR hedi/hedi_audit_20260528.txt\n"
            "  tos audit apply hedi/hedi_audit_20260528.txt\n"
            "  tos audit apply hedi/hedi_audit_20260528.txt \\\n"
            "      --apply                       # commit to TOS\n"
            "  tos station verify HEDI           # confirm clean\n"
            "  git add hedi/         # provenance trail\n\n"
            "PROVENANCE NOTE\n"
            "  TOS attribute_value rows have date_from/date_to but no\n"
            "  created_at. Back-fills written today and dated to 2007\n"
            "  are indistinguishable in TOS from contemporaneous\n"
            "  records. Triage files committed to git ARE the audit\n"
            "  trail for retrospective writes — that's why we keep\n"
            "  them in the repo even after `tos audit apply` lands."
        ),
        formatter_class=_argparse.RawDescriptionHelpFormatter,
    )
    p_tri.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        metavar="DIR",
        help=(
            "Override the triage output root directory. Defaults to the "
            "gps-tos-corrections repo (receivers.cfg [paths] "
            "tos_corrections_repo / $TOS_TRIAGE_DIR / ~/git/gps-tos-corrections). "
            "Per-station subdirectories `<STN>/` are created under whatever root "
            "is chosen. Useful for sending a sweep to /tmp/ when "
            "iterating, or to a snapshot dir when reviewing."
        ),
    )
    p_tri.add_argument(
        "--include-clean",
        action="store_true",
        help=(
            "Also write triage files for clean stations (which would "
            "otherwise be skipped). Yields a complete fleet inventory "
            "— useful for snapshot work, fleet-wide diff review, or "
            "any time you want a file for every station regardless of "
            "findings. Default skips clean stations to keep the "
            "working directory uncluttered for routine runs."
        ),
    )
    _add_common_filters(p_tri)

    p_sta = sub.add_parser(
        "status",
        help=(
            "Bulk verify across the fleet. Exit 0 clean / 1 findings "
            "/ 2 audit failure. No disk writes."
        ),
        description=(
            "Run every audit against every GNSS station and emit an "
            "aggregate fleet dashboard. Read-only — no files written, "
            "no TOS state mutated.\n\n"
            "Equivalent to `tos station verify` looped across the "
            "fleet and tallied. Useful as a daily health check, a "
            "cron-job gate, or the verify half of the\n"
            "`tos audit apply → verify` loop after a bulk fix.\n\n"
            "EXIT CODES (cron / CI friendly)\n"
            "  0   all stations clean — fleet is healthy\n"
            "  1   at least one station has findings — bulk metadata\n"
            "      cleanup is needed (run `tos fleet triage` next)\n"
            "  2   at least one station's audit raised an exception\n"
            "      (TOS lookup error, malformed catalog, transient\n"
            "      HTTP failure). Distinct from 'findings' so cron /\n"
            "      CI can distinguish 'fleet needs work' from\n"
            "      'oracle broken'. ``--no-suppressions`` also tends\n"
            "      to bump some stations into exit 1.\n\n"
            "OUTPUT MODES\n"
            "  default text         dashboard table (clean rows\n"
            "                       suppressed) on stdout, progress on\n"
            "                       stderr — pipe-friendly\n"
            "  --show-clean         include clean rows too (full fleet\n"
            "                       table, useful for snapshots)\n"
            "  --json               machine-readable: totals dict +\n"
            "                       per-station rows + exit_code.\n"
            "                       Perfect for `jq` / dashboards.\n\n"
            "FILTERS\n"
            "  --include STN1 STN2  spot-check named stations only\n"
            "                       (fast: skips marker resolution for\n"
            "                       everything else)\n"
            "  --exclude STN3       skip known-broken stations\n"
            "  --limit N            stop after N stations (smoke test)\n"
            "  --with-archive       also run RINEX archive cross-check\n"
            "                       (slow at fleet scale — auto-warns)\n\n"
            "EXAMPLES\n"
            "  tos fleet status\n"
            "      # full fleet health check, ~5-15 min\n\n"
            "  tos fleet status --include HEDI SAVI\n"
            "      # spot check two stations, ~5 sec\n\n"
            "  tos fleet status --json | jq '.totals'\n"
            "      # cron-job summary\n\n"
            "  tos fleet status --json | jq '.results[] | "
            'select(.status=="findings") | .station\'\n'
            "      # list stations needing attention\n\n"
            "  tos fleet status --no-suppressions\n"
            "      # surface what stale SUPPRESS files are hiding"
        ),
        formatter_class=_argparse.RawDescriptionHelpFormatter,
    )
    p_sta.add_argument(
        "--show-clean",
        action="store_true",
        help=(
            "Include clean stations in the output table. Default "
            "suppresses them since they carry no actionable signal "
            "— most fleet runs surface only the 5-20 stations that "
            "need attention. Use this for a full inventory snapshot, "
            "compliance reports, or to sanity-check that the audits "
            "actually ran against the stations you expected."
        ),
    )
    _add_common_filters(p_sta)

    p_cd = sub.add_parser(
        "contact-dates",
        help=(
            "Sweep `tos audit contact-dates` across the fleet. Flags "
            "contact↔station relationships with a TOS-migration date "
            "(non-midnight per_time_from)."
        ),
        description=(
            "Run the contact-dates audit against every GNSS station and "
            "aggregate the migration-artifact relationships fleet-wide. "
            "Read-only — no TOS state mutated.\n\n"
            "Migration bulk-loads gave each contact↔station relationship "
            "a time_from set to the load instant (a non-midnight "
            "clock time) rather than the real ownership-start date. "
            "This sweep surfaces them all.\n\n"
            "Use --triage to emit ONE combined action file. Owner-role "
            "relationships are emitted UNCOMMENTED (backdating to "
            "`start`/founding is always correct — the owner owned the "
            "station from founding); non-owner roles (data_owner / "
            "operator / observer) are COMMENTED for review (they may "
            "have a genuinely recent start date).\n\n"
            "One-time cleanup — once swept it stays clean (no new "
            "migration), so this is not in the recurring verify oracle."
        ),
        epilog=(
            "Examples:\n"
            "  tos fleet contact-dates\n"
            "  tos fleet contact-dates --triage contact_dates_fleet.txt\n"
            "  tos fleet contact-dates --json | jq '.totals'\n"
        ),
        formatter_class=_argparse.RawDescriptionHelpFormatter,
    )
    p_cd.add_argument(
        "--triage",
        dest="triage_path",
        type=Path,
        default=None,
        help=(
            "Emit one combined triage file (owner-role uncommented, "
            "non-owner commented). Apply with `tos audit apply`."
        ),
    )
    p_cd.add_argument(
        "--include",
        nargs="+",
        default=None,
        metavar="STN",
        help="Restrict to these markers (case-insensitive).",
    )
    p_cd.add_argument(
        "--exclude",
        nargs="+",
        default=None,
        metavar="STN",
        help="Skip these markers.",
    )
    p_cd.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="Stop after N stations (smoke test).",
    )
    p_cd.add_argument(
        "--stations-cfg",
        type=Path,
        default=None,
        metavar="PATH",
        help="Override the stations.cfg path.",
    )
    p_cd.add_argument(
        "--suppressions",
        type=Path,
        default=None,
        help="Override the contact_dates.txt suppression path.",
    )
    p_cd.add_argument(
        "--no-suppressions",
        action="store_true",
        help="Bypass the suppression file.",
    )
    p_cd.add_argument("--json", action="store_true", help="Machine-readable JSON.")

    args = p.parse_args(argv)

    from .api.tos_client import TOSClient
    from .fleet_ops import (
        fleet_summary_to_dict,
        format_fleet_summary,
        run_fleet_triage,
        run_fleet_verify,
    )
    from .station_triage import STATUS_MARK

    # The GPS filter for the fleet verbs, applied per MARKER during
    # enumeration: a marker with no admitted candidate resolves to None and
    # that station is skipped, exactly as a marker absent from TOS already
    # was. SOHO is the case that changes — it enumerates to the GPS station
    # (4416) instead of the DOAS one. (BRST never reached this: fleet drops
    # `is_reference_site` markers before resolution.)
    _fleet_predicate = profile.admits_station if profile is not None else None

    client = TOSClient()

    # contact-dates has its own summary type + render path — handle it
    # before the shared status/triage machinery below.
    if args.verb == "contact-dates":
        from .fleet_ops import (
            fleet_contact_dates_to_dict,
            format_fleet_contact_dates_report,
            format_fleet_contact_dates_triage,
            run_fleet_contact_dates,
        )

        def _cd_enum(idx, total):
            if total and (idx == total or idx % 20 == 0 or idx == 1):
                print(
                    f"resolving stations.cfg markers… {idx}/{total}",
                    file=_sys.stderr,
                )

        def _cd_progress(idx, total, st):
            if idx % 25 == 0 or idx == total:
                print(f"  audited {idx}/{total}…", file=_sys.stderr)

        try:
            cd_summary = run_fleet_contact_dates(
                client,
                predicate=_fleet_predicate,
                use_suppressions=not bool(args.no_suppressions),
                suppressions_path=args.suppressions,
                station_cfg_path=str(args.stations_cfg) if args.stations_cfg else None,
                include=args.include,
                exclude=args.exclude,
                limit=args.limit,
                progress=_cd_progress,
                enumerate_progress=_cd_enum,
            )
        except RuntimeError as exc:
            print(f"tos fleet: {exc}", file=_sys.stderr)
            return 2

        if args.triage_path:
            from .archive import resolve_triage_path

            content = format_fleet_contact_dates_triage(cd_summary)
            # cwd-safe: relative path resolves under gps-tos-corrections (see
            # the attribute-dates --triage note); avoids a silent write under
            # the current directory.
            triage_path = resolve_triage_path(args.triage_path)
            triage_path.parent.mkdir(parents=True, exist_ok=True)
            triage_path.write_text(content, encoding="utf-8")
            print(
                f"wrote combined triage file: {triage_path} "
                f"({cd_summary.total_violations} violation(s))",
                file=_sys.stderr,
            )
        if args.json:
            print(
                _json.dumps(
                    fleet_contact_dates_to_dict(cd_summary),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(format_fleet_contact_dates_report(cd_summary), end="")
        # Exit 1 if any migration-artifact dates surfaced, else 0.
        return 1 if cd_summary.total_violations else 0

    # Stderr progress reporter — keeps stdout clean for JSON / piping.
    def _progress(idx, total, result):
        mark = STATUS_MARK.get(result.status, "?")
        print(
            f"[{idx:3d}/{total}] {mark} {result.station:<10} "
            f"{result.status:<8}  {result.findings_count} finding(s)",
            file=_sys.stderr,
        )

    def _enum_progress(idx, total):
        # The marker-resolution loop dominates wall-clock for the first
        # ~100s of a cold run. Heartbeat at every 20 markers so the
        # operator can tell it's alive without flooding.
        if total and (idx == total or idx % 20 == 0 or idx == 1):
            print(
                f"resolving stations.cfg markers… {idx}/{total}",
                file=_sys.stderr,
            )

    use_suppressions: bool = not bool(args.no_suppressions)
    with_archive: bool = bool(getattr(args, "with_archive", False))
    min_gap_days: float = float(getattr(args, "archive_min_gap_days", 30.0))
    archive_root = getattr(args, "archive_root", None)
    station_cfg_path = str(args.stations_cfg) if args.stations_cfg else None

    # Surface the slow-path hazard up front. --with-archive triggers a
    # cold-archive walk for every station; on a full 173-station sweep
    # that's 30+ minutes of I/O before the first finding lands. Warn
    # unless the operator has narrowed scope with --include / --limit.
    if with_archive and not args.include and not args.limit:
        print(
            "warning: --with-archive on a full fleet sweep walks the cold "
            "archive for ~173 stations (30+ min). Consider --include / "
            "--limit to narrow scope.",
            file=_sys.stderr,
        )

    try:
        if args.verb == "triage":
            summary = run_fleet_triage(
                client,
                predicate=_fleet_predicate,
                out_dir=args.out_dir,
                include_clean=args.include_clean,
                use_suppressions=use_suppressions,
                suppressions_path=args.suppressions,
                catalog_path=args.catalog,
                with_archive=with_archive,
                archive_root=archive_root,
                min_gap_days=min_gap_days,
                with_coverage=getattr(args, "with_coverage", False),
                coverage_since=getattr(args, "coverage_since", None),
                coverage_window_days=getattr(args, "coverage_window_days", 7),
                station_cfg_path=station_cfg_path,
                include=args.include,
                exclude=args.exclude,
                limit=args.limit,
                progress=_progress,
                enumerate_progress=_enum_progress,
            )
        elif args.verb == "status":
            summary = run_fleet_verify(
                client,
                predicate=_fleet_predicate,
                use_suppressions=use_suppressions,
                suppressions_path=args.suppressions,
                catalog_path=args.catalog,
                with_archive=with_archive,
                archive_root=archive_root,
                min_gap_days=min_gap_days,
                with_coverage=getattr(args, "with_coverage", False),
                coverage_since=getattr(args, "coverage_since", None),
                coverage_window_days=getattr(args, "coverage_window_days", 7),
                station_cfg_path=station_cfg_path,
                include=args.include,
                exclude=args.exclude,
                limit=args.limit,
                progress=_progress,
                enumerate_progress=_enum_progress,
            )
        else:
            return 2
    except RuntimeError as exc:
        # enumerate_fleet_stations raises when zero stations resolve —
        # surface that as a clean usage error rather than a stack trace.
        print(f"tos fleet: {exc}", file=_sys.stderr)
        return 2

    if args.json:
        print(_json.dumps(fleet_summary_to_dict(summary), ensure_ascii=False, indent=2))
    else:
        show_clean = (
            getattr(args, "show_clean", False) if args.verb == "status" else False
        )
        print(format_fleet_summary(summary, show_clean=show_clean), end="")

    if args.verb == "status":
        # Verify-oracle exit code: 0 clean / 1 findings / 2 failed.
        return summary.exit_code()
    # Triage is a build-output verb; exit 0 unless the enumeration step
    # blew up (handled above). Per-station failures land in the summary
    # for the operator to triage, not as a non-zero exit.
    return 0


def _audit_reconstruct_main(args, client) -> int:
    """Handle ``tos audit reconstruct-from-archive --station X``.

    Thin runner: pull the archive's receiver + antenna eras
    (:func:`audit_rinex_timeline.run_rinex_timeline`), fetch the station's TOS
    child joins (the ``verify-from-rinex`` walk), reconcile them
    (:func:`audit_reconstruct.reconcile_eras`), and render the triage. TOS is
    read-only here — the output is an operator-reviewed ACTION file, never a
    live write.

    Exit codes: 0 = clean (archive and TOS agree), 1 = triage produced, 2 =
    lookup/usage error.
    """
    from . import audit_reconstruct as recon
    from .audit_rinex_timeline import run_rinex_timeline
    from .audit_verify_from_rinex import _resolve_station_id
    from .devices import open_attribute

    station = args.station.upper()

    # --- archive eras (receiver + antenna) ---
    try:
        rec_tl = run_rinex_timeline(station, "receiver", root=args.archive_root)
        ant_tl = run_rinex_timeline(station, "antenna", root=args.archive_root)
    except FileNotFoundError as e:
        print(str(e), file=sys.stderr)
        return 2

    if not rec_tl.rows and not ant_tl.rows:
        print(
            f"No archived RINEX headers for {station!r} under "
            f"{rec_tl.archive_root}",
            file=sys.stderr,
        )
        return 2

    archive_eras = [
        recon.ArchiveEra(
            recon.RECEIVER,
            r.get("rec_type"),
            r.get("rec_serial"),
            r["date_from"],
            r["last_seen"],
        )
        for r in rec_tl.rows
    ] + [
        recon.ArchiveEra(
            recon.ANTENNA,
            r.get("antenna_type"),
            r.get("ant_serial"),
            r["date_from"],
            r["last_seen"],
        )
        for r in ant_tl.rows
    ]
    current_install = {
        recon.RECEIVER: rec_tl.unit_install_date,
        recon.ANTENNA: ant_tl.unit_install_date,
    }

    # --- TOS child joins (receiver + antenna, open and closed) ---
    _recon_id = getattr(args, "id_entity", None)
    parent_id = (
        _resolve_station_id(client, station, id_entity=_recon_id)
        if _recon_id is not None
        else _resolve_station_id(client, station)
    )
    if parent_id is None:
        print(f"Station {station!r} not found in TOS", file=sys.stderr)
        return 2

    tos_joins = []
    parent = client.get_entity_history(parent_id) or {}
    for conn in parent.get("children_connections") or []:
        child_id_raw = conn.get("id_entity_child")
        if child_id_raw is None:
            continue
        try:
            child_id = int(child_id_raw)
        except (TypeError, ValueError):
            continue
        child = client.get_entity_history(child_id) or {}
        subtype = child.get("code_entity_subtype")
        if subtype not in (recon.RECEIVER, recon.ANTENNA):
            continue
        tf = (conn.get("time_from") or "")[:10]
        tt_raw = conn.get("time_to")
        tt = tt_raw[:10] if tt_raw else None
        id_conn = conn.get("id_entity_connection") or conn.get("id")
        if id_conn is None:
            continue
        tos_joins.append(
            recon.TosJoin(
                child_id=child_id,
                id_connection=int(id_conn),
                subtype=subtype,
                serial=open_attribute(child, "serial_number"),
                time_from=tf,
                time_to=tt,
            )
        )

    # --- serial dup-guard (device find) — adopt vs create for missing eras ---
    # One fleet walk per DISTINCT missing serial (~110s each). The engine only
    # calls this for serials absent from the joins above, so the cost is bounded
    # to the genuinely-missing eras; --no-serial-lookup skips it entirely.
    _serial_lookup = None
    if not args.no_serial_lookup:
        from .audit import canonical_subtype
        from .device_find import (
            ATTACHED as _ATT,
        )
        from .device_find import (
            CREATE as _CRE,
        )
        from .device_find import (
            DUPLICATE as _DUP,
        )
        from .device_find import (
            INCONCLUSIVE as _INC,
        )
        from .device_find import (
            REOPEN as _REO,
        )
        from .device_find import (
            find_devices_by_serial,
        )

        _bucket_map = {
            _CRE: recon.BUCKET_CREATE,
            _REO: recon.BUCKET_REOPEN,
            _ATT: recon.BUCKET_ATTACHED,
            _DUP: recon.BUCKET_DUPLICATE,
            _INC: recon.BUCKET_INCONCLUSIVE,
        }
        _lookup_cache: dict = {}

        def _serial_lookup(serial, subtype):  # noqa: ANN001
            key = (serial or "").strip().upper()
            if not key:
                return None
            if key in _lookup_cache:
                return _lookup_cache[key]
            try:
                res = find_devices_by_serial(
                    client, serial, subtype=canonical_subtype(subtype)
                )
            except Exception as exc:  # noqa: BLE001 — dup-guard is best-effort
                print(f"  serial dup-guard failed for {serial}: {exc}", file=sys.stderr)
                return None
            only = res.matches[0] if res.matches else None
            # entity_id: a walk match, else the basic_search cross-check's find
            # (device_find downgrades a false-absent CREATE to INCONCLUSIVE and
            # sets basic_search_found for the orphan/unjoined entity).
            entity_id = only.id_entity if only else res.basic_search_found
            hit = recon.SerialHit(
                bucket=_bucket_map.get(res.bucket, recon.BUCKET_INCONCLUSIVE),
                entity_id=entity_id,
                parent=(
                    (
                        only.open_parent_name
                        or (
                            str(only.open_parent_id)
                            if only and only.open_parent_id
                            else None
                        )
                    )
                    if only
                    else None
                ),
                summary=res.recommendation,
            )
            _lookup_cache[key] = hit
            return hit

    # --- station.info enrichment (curated model + composite height) ----------
    # Resolve station.info the same way every other authority is resolved:
    # explicit flag → env → cfg → mount → packaged snapshot. This replaces a
    # glob over the repo root and cwd that took the last sorted hit and reported
    # nothing, so "which station.info did this audit read?" was unanswerable —
    # and it could never reach okada's live copy at all.
    from .standards.gamit_station_info import resolve_for_audit

    _si, _si_note = resolve_for_audit(args.station_info)
    si_path = str(_si.path) if _si else None
    if _si:
        # Always say which copy was used. A packaged SNAPSHOT can be silently
        # stale once GAMIT's copy moves on, and this audit's suggestions
        # (antenna models, composite heights) are only as good as its input.
        # stderr, matching this module's convention — no logger is configured here.
        print(
            f"{'⚠️  ' if _si.is_snapshot else ''}station.info: {_si.describe()}",
            file=sys.stderr,
        )
    elif _si_note:
        # No field record: every suggested height/offset below is a catalog
        # default. Say so up front rather than letting the file look checked.
        print(f"⚠️  {_si_note}", file=sys.stderr)
    station_info_eras = None
    if si_path:
        try:
            from .standards.gamit_station_info import parse_station_info

            occs = parse_station_info(si_path, marker=station)
            station_info_eras = []
            for o in occs:
                tf_o = (
                    o.time_from.date().isoformat()
                    if hasattr(o.time_from, "date")
                    else str(o.time_from)[:10]
                )
                tt_o = (
                    None
                    if o.time_to is None
                    else (
                        o.time_to.date().isoformat()
                        if hasattr(o.time_to, "date")
                        else str(o.time_to)[:10]
                    )
                )
                station_info_eras.append(
                    recon.StationInfoEra(
                        subtype=recon.RECEIVER,
                        model=o.receiver_type or None,
                        serial=o.receiver_sn or None,
                        date_from=tf_o,
                        date_to=tt_o,
                    )
                )
                station_info_eras.append(
                    recon.StationInfoEra(
                        subtype=recon.ANTENNA,
                        model=o.antenna_type or None,
                        serial=o.antenna_sn or None,
                        date_from=tf_o,
                        date_to=tt_o,
                        composite_height=o.antenna_height or None,
                    )
                )
        except Exception as exc:  # noqa: BLE001 — enrichment is best-effort
            print(
                f"  station.info enrichment failed ({si_path}): {exc}", file=sys.stderr
            )
            station_info_eras = None

    report = recon.reconcile_eras(
        station,
        archive_eras,
        tos_joins,
        current_install=current_install,
        station_id=parent_id,
        serial_lookup=_serial_lookup,
        station_info=station_info_eras,
    )
    apply_path = args.triage or "<file>"
    text = recon.format_triage(report, apply_path=apply_path, station_info_path=si_path)

    if args.triage:
        path = Path(args.triage)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        n_fix = len(report.join_fixes)
        n_missing = len(report.missing_eras)
        print(
            f"Wrote {args.triage}: {n_fix} join-date fix(es), "
            f"{n_missing} missing era(s) flagged for review."
        )
    else:
        print(text)

    return 0 if report.is_clean else 1


def _audit_main(argv, profile=None):
    """Handle ``tos audit <kind>`` subcommands.

    Step 1 of the device-warehouse implementation order — read-only invariant
    checks for devices (I1) and stations (I2) per the design doc at
    ``2.Areas/VI_GPS_Library/1778592216-device-warehouse-design.md``.

    Exit codes: 0 = clean, 1 = invariant violation detected, 2 = usage error
    or entity not found. Completeness warnings on a station are advisory and
    do **not** affect the exit code.
    """
    import json as _json
    from pathlib import Path

    from . import audit as audit_mod
    from .api.tos_client import TOSClient

    p = argparse.ArgumentParser(
        prog="tos audit",
        description=(
            "Verify TOS device-warehouse invariants and patch corrections. "
            "Most verbs are read-only (device, station, orphans, "
            "fleet-gaps, fleet-sweep, timeline, show, attribute-dates) — no "
            "credentials "
            "needed. `apply` is the exception: it consumes an operator-"
            "edited ACTION file and writes back to TOS, so it requires "
            "credentials via $TOS_USERNAME/$TOS_PASSWORD, the [tos] "
            "section in database.cfg, or interactive prompt. `apply` "
            "defaults to dry-run; pass --apply to commit writes."
        ),
        epilog=(
            "WHAT TOS TRACKS\n"
            "  Every GPS device (receiver, antenna, radome, monument) is its\n"
            "  own entity in TOS. The location of a device — 'this receiver\n"
            "  is plugged into station X' — is NOT stored as an attribute. It\n"
            "  is a parent-child *join* record with a date range:\n"
            "    time_from = day the device was attached\n"
            "    time_to   = day it was removed (NULL for the current state)\n"
            "  When a device moves, the old join should close (time_to is\n"
            "  set) and a new one open. B9-Jörð (id_entity=4) is the virtual\n"
            "  'warehouse' station: a device that is not deployed in the\n"
            "  field should be joined to B9.\n"
            "\n"
            "INVARIANTS THIS COMMAND CHECKS (TOS does not enforce them)\n"
            "  I1  Every device has exactly one open join at any moment.\n"
            "      Violations:\n"
            "        I1 no-parent : id_entity_parent on the device is null.\n"
            "        I1 orphan    : the device's last join was closed but no\n"
            "                       replacement was opened — the device is\n"
            "                       'in limbo'.\n"
            "        I1 multi-open: more than one open join to the same\n"
            "                       parent (internally inconsistent).\n"
            "  I2  Every station has at most one open join per device\n"
            "      subtype (no two active receivers, etc., at one station).\n"
            "  Completeness (advisory, never blocks):\n"
            "      A full GPS station has one open receiver + antenna +\n"
            "      monument. Partial sets are legal but flagged.\n"
            "\n"
            "WHY THIS MATTERS\n"
            "  Wrong joins propagate into RINEX metadata, dashboards, GAMIT,\n"
            "  IGS site logs. Audit catches inconsistencies before they leak\n"
            "  downstream.\n"
            "\n"
            "Examples:\n"
            "\n"
            "  # ---- I1 / I2 invariant checks ----------------------------\n"
            "  tos audit device --serial 3235768 --subtype receiver\n"
            "  tos audit device --id 21489\n"
            "  tos audit device --id 21489 --verbose\n"
            "  tos audit station RHOF\n"
            "  tos audit station --id 4               # B9 - Kjallari - Jörð\n"
            "  tos audit orphans --subtype receiver\n"
            "  tos audit orphans --subtype receiver --verbose\n"
            "  tos audit orphans --subtype receiver --model POLARX5 --json\n"
            "\n"
            "  # ---- Drill-downs ----------------------------------------\n"
            "  tos audit show --id 4773                # full record + joins\n"
            "  tos audit show --id 4773 --no-joins     # attributes only (fast)\n"
            "  tos audit timeline 4773                 # complete join chronology\n"
            "  tos audit timeline 4773 4501 4547       # multiple devices, one index build\n"
            "  tos audit fleet-gaps --min-days 365     # high-confidence gaps tail\n"
            "  tos audit fleet-sweep --only-diffs      # cheap KRIV-class cfg-vs-TOS sweep\n"
            "\n"
            "  # ---- Attribute-date misdating (rule 3) ------------------\n"
            "  tos audit attribute-dates RHOF                       # default inherent-only\n"
            "  tos audit attribute-dates RHOF --verbose             # SUPPRESS hints + silenced entries\n"
            "  tos audit attribute-dates RHOF --include owner       # add one mutable code\n"
            "  tos audit attribute-dates RHOF --include owner,firmware_version\n"
            "  tos audit attribute-dates RHOF --exclude serial_number\n"
            "  tos audit attribute-dates RHOF --include-mutable     # sledgehammer (all mutable)\n"
            "  tos audit attribute-dates RHOF --triage trial.txt    # emit ACTION file\n"
            "  tos audit attribute-dates RHOF --no-suppressions     # bypass committed SUPPRESSes\n"
            "  tos audit attribute-dates RHOF --json                # machine-readable\n"
            "\n"
            "  # ---- Missing required attributes (Layer 6) ---------------\n"
            "  tos audit missing-attributes HAUC                    # station + open devices + monument\n"
            "  tos audit missing-attributes HAUC --verbose          # show SUPPRESS hints + silenced entries\n"
            "  tos audit missing-attributes HAUC --triage trial.txt # emit ACTION file (add-attribute lines)\n"
            "  tos audit missing-attributes HAUC --no-suppressions  # bypass committed SUPPRESSes\n"
            "  tos audit missing-attributes HAUC --json             # machine-readable\n"
            "\n"
            "  # ---- Visit coverage (Phase D — equipment changes vs vitjanir) ----\n"
            "  tos audit visit-coverage HAUC                        # default (last 2y, ±7d)\n"
            "  tos audit visit-coverage HAUC --since 2020-01-01     # widen historical scope\n"
            "  tos audit visit-coverage HAUC --coverage-window-days 14  # widen tolerance\n"
            "  tos audit visit-coverage HAUC --triage hauc_cov.txt  # emit add-visit ACTIONs\n"
            "  tos audit visit-coverage HAUC --no-suppressions      # bypass SUPPRESS file\n"
            "\n"
            "  # ---- Contact dates (migration-artifact per_time_from) ----\n"
            "  tos audit contact-dates RHOF                         # flag non-midnight relationship dates\n"
            "  tos audit contact-dates RHOF --triage rhof_cts.txt   # emit patch-contact-relationship ACTIONs\n"
            "\n"
            "  # ---- Apply triage files (writes; needs credentials) -----\n"
            "  tos audit apply trial.txt                            # dry-run preview (default)\n"
            "  tos audit apply trial.txt --apply                    # commit writes\n"
            "  tos audit apply trial.txt --json                     # structured report\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="kind", required=True)

    p_dev = sub.add_parser(
        "device",
        help="Audit one device (invariant I1).",
        description=(
            "Verify that one device has exactly one open join to its current "
            "parent. Exits 0 on I1 OK, 1 on I1 violation, 2 on lookup or "
            "usage error."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit device --serial 3235768 --subtype receiver\n"
            "  tos audit device --id 21489\n"
            "  tos audit device --id 21489 --json\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    dev_target = p_dev.add_mutually_exclusive_group(required=True)
    dev_target.add_argument(
        "--serial", help="Device serial number; requires --subtype."
    )
    dev_target.add_argument(
        "--id", dest="id_entity", type=int, help="Device id_entity."
    )
    p_dev.add_argument(
        "--subtype",
        choices=sorted(set(audit_mod.SUBTYPE_ALIASES)),
        help="Device subtype (short or canonical). Required with --serial.",
    )
    p_dev.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_dev.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_dev.add_argument("--port", type=int, default=443)
    p_dev.add_argument(
        "--verbose",
        action="store_true",
        help="On violations, add a plain-English block explaining what it "
        "means, the expected state, and how to fix it.",
    )

    p_st = sub.add_parser(
        "station",
        help="Audit one station (real station: I2; warehouse: inventory).",
        description=(
            "Subtype-aware. For a real physical station (code_entity_subtype = "
            "'geophysical' — Jarðeðlisstöð such as RHOF), verify I2 (at most "
            "one open join per device subtype) and emit non-blocking "
            "completeness warnings when expected subtypes are missing. "
            "For a warehouse-style entity (Lager, such as B9 - Kjallari - "
            "Jörð, id_entity=4), I2 does not apply — render an inventory "
            "listing instead. Exits 0 on I2 OK (or warehouse), 1 on I2 "
            "violation, 2 on lookup or usage error.\n\n"
            "The positional argument matches either the station's marker "
            "(short id, like 'RHOF') or its display name ('Raufarhöfn'). "
            "Markers are tried first."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit station RHOF                 # marker lookup\n"
            "  tos audit station Raufarhöfn           # display-name lookup\n"
            "  tos audit station --id 4               # B9 - Kjallari - Jörð (warehouse)\n"
            "  tos audit station RHOF --json\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    st_target = p_st.add_mutually_exclusive_group(required=True)
    st_target.add_argument(
        "name", nargs="?", help="Station marker (e.g. RHOF) or display name."
    )
    st_target.add_argument(
        "--id", dest="id_entity", type=int, help="Station id_entity."
    )
    p_st.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_st.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_st.add_argument("--port", type=int, default=443)
    p_st.add_argument(
        "--verbose",
        action="store_true",
        help="On violations, add a plain-English block explaining what it "
        "means, the expected state, and how to fix it.",
    )

    p_orph = sub.add_parser(
        "orphans",
        help="List I1-orphan devices across the fleet (scan-by-model).",
        description=(
            "Enumerate devices of a given subtype via basic_search on a list "
            "of model strings, audit each, and report those with I1 "
            "violations (closed-without-replacement orphans, multi-open "
            "joins, or no current parent). For gnss_receivers the default "
            "list covers the enumerable fleet (~322 devices across modern + "
            "legacy models) as discovered via a TOS probe on 2026-05-12.\n\n"
            "Known limitation: TOS basic_search mis-indexes hyphen-and-digit "
            "patterns, so ASHTECH Z-XII3 receivers cannot be enumerated by "
            "any model search. Use `tos audit device --id <n>` for those, "
            "or wait for `cfg fix` (todo #5) to enumerate by join graph "
            "instead.\n\n"
            "Exits 0 when no violations are found, 1 when at least one "
            "violation is reported, 2 on usage error."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit orphans --subtype receiver\n"
            "  tos audit orphans --subtype receiver --model POLARX5 --model NetR9\n"
            "  tos audit orphans --subtype receiver --json\n"
            "\n"
            "Default models per subtype (used when --model is not given):\n"
            + "\n".join(
                f"  {sub}: {', '.join(models)}"
                for sub, models in audit_mod.DEFAULT_ORPHAN_SCAN_MODELS.items()
            )
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_orph.add_argument(
        "--subtype",
        required=True,
        choices=sorted(set(audit_mod.SUBTYPE_ALIASES)),
        help="Device subtype to scan (short or canonical).",
    )
    p_orph.add_argument(
        "--model",
        action="append",
        dest="models",
        help=(
            "Model string passed to basic_search (repeatable). When omitted, "
            "uses the subtype's DEFAULT_ORPHAN_SCAN_MODELS list."
        ),
    )
    p_orph.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_orph.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_orph.add_argument("--port", type=int, default=443)
    p_orph.add_argument(
        "--verbose",
        action="store_true",
        help="Add a plain-English preamble explaining what an I1 orphan is "
        "and how to fix one.",
    )

    p_fleet = sub.add_parser(
        "fleet-gaps",
        help="Report devices whose join history has unrecorded coverage gaps.",
        description=(
            "Walk every known parent's children_connections, build the global "
            "join index, and surface devices whose timeline contains gaps "
            "longer than --min-days. A gap is the time between the close of "
            "one join and the open of the next; when such a stretch exists, "
            "the device was somewhere TOS does not record (typically: sat at "
            "B9 after pickup, or was sent for repair, but the move was never "
            "entered).\n\n"
            "This is a *report*, not an invariant gate — exit 0 always, "
            "even when gaps are reported. Use --json to feed the output into "
            "downstream tooling, or follow up on individual rows with "
            "`tos audit device --id <n>`.\n\n"
            "Empirical baseline (2026-05-12 fleet probe): with --min-days 30, "
            "the IMO fleet surfaces ~50 devices and ~115 gaps; with "
            "--min-days 365, ~40 devices in the high-confidence tail. Below "
            "~7 days the result set is dominated by date-rounding artifacts."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit fleet-gaps                                # ≥30d gaps + orphans\n"
            "  tos audit fleet-gaps --min-days 365                 # high-confidence tail\n"
            "  tos audit fleet-gaps --subtype receiver --json      # GNSS receivers, JSON\n"
            "  tos audit fleet-gaps --top 10 --no-orphans          # top 10 longest gaps\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_fleet.add_argument(
        "--min-days",
        type=float,
        default=30.0,
        help="Minimum gap duration in days (default: 30). Below ~7 the "
        "report fills with date-rounding noise; ≥365 isolates the "
        "high-confidence tail.",
    )
    p_fleet.add_argument(
        "--subtype",
        choices=sorted(set(audit_mod.SUBTYPE_ALIASES)),
        help="Filter to one device subtype. Requires per-device enrichment "
        "(implicit unless --no-enrich is set).",
    )
    p_fleet.add_argument(
        "--top",
        type=int,
        default=None,
        help="Show only the N rows with the longest gaps (rows are already "
        "sorted by max gap descending).",
    )
    p_fleet.add_argument(
        "--no-enrich",
        action="store_true",
        help="Skip per-device subtype/serial/model lookup. Faster, but the "
        "output only carries id_entity. Incompatible with --subtype.",
    )
    p_fleet.add_argument(
        "--no-orphans",
        action="store_true",
        help="Suppress the truly-orphan section (devices with closed joins "
        "but none open). Default reports both gaps and orphans.",
    )
    p_fleet.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_fleet.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_fleet.add_argument("--port", type=int, default=443)
    p_fleet.add_argument(
        "--verbose",
        action="store_true",
        help="Print a per-gap detail block for every row, not just the "
        "single longest gap. Independent of --json.",
    )
    p_fleet.add_argument(
        "--no-progress",
        action="store_true",
        help="Suppress the parent-walk progress line on stderr.",
    )
    p_fleet.add_argument(
        "--with-timelines",
        action="store_true",
        help="Embed each device's complete join history under its row. "
        "Reuses the same index walk (no extra cost). Use this when "
        "drilling down from a fleet-gap row needs the surrounding "
        "context — equivalent to running `timeline` for every "
        "surfaced device in a single invocation.",
    )

    p_dupser = sub.add_parser(
        "duplicate-serials",
        help="Report entities that share a real serial (duplicate devices).",
        description=(
            "Detect duplicate-device defects: two or more TOS entity rows "
            "that share the same real serial number. These arise when a "
            "physical receiver moved station-to-station was entered as a NEW "
            "device entity at the destination instead of `move_device` — one "
            "physical unit ends up modeled as two entity rows. After the swap "
            "the redundant leg is closed, so `fleet-sweep` (which only "
            "inspects the open receiver) never catches it; this is a latent "
            "inventory-quality defect.\n\n"
            "Mechanism: walk the global join index (every parent's "
            "children_connections, the fleet-gaps pattern), then fetch each "
            "candidate entity's open serial_number + subtype once and group "
            "by (subtype, serial). Any (subtype, serial) with >=2 distinct "
            "entity ids is reported. The per-device serial fetch makes this a "
            "MULTI-MINUTE fleet walk (one join walk ~110s + one "
            "get_entity_history per candidate).\n\n"
            "Placeholder serials (receiver-*, 0000000000, all-same-digit like "
            "99999999, non-numeric) are excluded by default — many devices "
            "legitimately share an 'unknown' marker. Pass --include-synthetic "
            "to include them.\n\n"
            "Read-only; no credentials needed. This is a *report*, exit 0 "
            "always unless --strict (exit 1 when any duplicate is found). "
            "Design: docs/architecture/dup-device-merge-scoping.md."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit duplicate-serials --subtype gnss_receiver\n"
            "  tos audit duplicate-serials --subtype receiver --json\n"
            "  tos audit duplicate-serials --include-synthetic --strict\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_dupser.add_argument(
        "--subtype",
        choices=sorted(set(audit_mod.SUBTYPE_ALIASES)),
        help="Filter to one device subtype (short or canonical). Default: "
        "all subtypes (grouping is always keyed by (subtype, serial)).",
    )
    p_dupser.add_argument(
        "--include-synthetic",
        action="store_true",
        help="Include placeholder serials (receiver-*, 0000000000, "
        "all-same-digit, non-numeric). Off by default.",
    )
    p_dupser.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_dupser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 when any duplicate group is found (default: exit 0 "
        "always — this is a report, not a gate).",
    )
    p_dupser.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_dupser.add_argument("--port", type=int, default=443)
    p_dupser.add_argument(
        "--verbose",
        action="store_true",
        help="Append a plain-English explanation of what a duplicate group "
        "means and how to resolve it.",
    )
    p_dupser.add_argument(
        "--no-progress",
        action="store_true",
        help="Suppress the per-device progress line on stderr.",
    )
    p_dupser.add_argument(
        "--arbitrate",
        action="store_true",
        help="Classify ONE group (rove / collision / junk / inconclusive) by "
        "reading each entity's station archive, and recommend the fix. "
        "Read-only. Requires --serial.",
    )
    p_dupser.add_argument(
        "--serial",
        help="The shared serial to arbitrate (required with --arbitrate).",
    )
    p_dupser.add_argument(
        "--archive-root",
        type=Path,
        default=None,
        help="Override the cold-archive root for --arbitrate (default: env / "
        "cfg / mount probe).",
    )

    p_sweep = sub.add_parser(
        "fleet-sweep",
        help="CHEAP cfg-vs-TOS sweep for KRIV-class metadata defects.",
        description=(
            "Compare stations.cfg (the live-receiver reference) against TOS "
            "for every station, flagging KRIV-class metadata defects. This is "
            "a *cheap* pass — it does NOT walk the archive, just one "
            "marker→entity lookup plus the station's join history per "
            "station (~0.5s/station). Per station it flags:\n\n"
            "  rx_type_mismatch    — cfg receiver_type != TOS open "
            "gnss_receiver model (stale TOS).\n"
            "  rx_serial_mismatch  — cfg receiver_serial != TOS open serial "
            "(when TOS serial isn't synthetic and types agree).\n"
            "  synthetic_rx_serial — TOS serial is a placeholder "
            "(receiver-XXXX-YYYYMMDD / 0000000000 / non-numeric).\n"
            "  antenna_split       — one antenna device with consecutive "
            "touching joins to the SAME station (artificial split).\n\n"
            "This is a *report*, not a gate — exit 0 always (unless "
            "--strict). Archive multi-segment timelines are a per-station "
            "deep-dive on flagged stations (`tos audit verify-from-rinex`), "
            "not part of this cheap fleet pass. Read-only."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit fleet-sweep                          # sweep ALL stations\n"
            "  tos audit fleet-sweep KRIV GJAC HESA           # just these markers\n"
            "  tos audit fleet-sweep --only-diffs             # flagged stations only\n"
            "  tos audit fleet-sweep --json --out findings.json\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_sweep.add_argument(
        "markers",
        nargs="*",
        help="Station markers to sweep (default: every station in stations.cfg).",
    )
    p_sweep.add_argument(
        "--stations",
        nargs="+",
        metavar="MARKER",
        help="Explicit station list (same effect as positional markers).",
    )
    p_sweep.add_argument(
        "--cfg",
        type=Path,
        default=None,
        help="Override the stations.cfg path. Default: "
        "$GPS_CONFIG_PATH/stations.cfg → ~/.config/gpsconfig/stations.cfg.",
    )
    p_sweep.add_argument(
        "--only-diffs",
        action="store_true",
        help="Only show stations with at least one flag.",
    )
    p_sweep.add_argument(
        "--json", action="store_true", help="Emit the findings list as JSON."
    )
    p_sweep.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Also write the full findings JSON "
        "({total, flagged, results}) to this file.",
    )
    p_sweep.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 when any station is flagged (default: exit 0 — this is "
        "a report, not a gate).",
    )
    p_sweep.add_argument(
        "--no-progress",
        action="store_true",
        help="Suppress the per-station progress line on stderr.",
    )
    p_sweep.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_sweep.add_argument("--port", type=int, default=443)

    p_tl = sub.add_parser(
        "timeline",
        help="Print one or more devices' complete join history (drill-down).",
        description=(
            "Walk the global join index once, then dump every join — open "
            "or closed — for each requested device id, in chronological "
            "order. Gaps between adjacent joins are annotated inline. This "
            "is the drill-down companion to `fleet-gaps`: use that to find "
            "interesting devices, then pass their id_entity values here to "
            "see what TOS actually has on file.\n\n"
            "Pass multiple ids in a single invocation so the ~110s index "
            "build is amortised — `timeline 16321 4926 16576 19712` is one "
            "build, four lookups. Default `--min-gap-days=0` surfaces every "
            "gap (timeline view normally wants the full picture, unlike "
            "fleet-gaps which filters noise)."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit timeline 19969                             # one device, full history\n"
            "  tos audit timeline 16321 4926 16576 19712            # the fleet-gaps top 4\n"
            "  tos audit timeline 16581 --json                      # structured output\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_tl.add_argument(
        "ids",
        nargs="+",
        type=int,
        help="One or more device id_entity values to report on.",
    )
    p_tl.add_argument(
        "--min-gap-days",
        type=float,
        default=0.0,
        help="Threshold for gap annotations. Default 0 (every gap shown). "
        "Raise to suppress short date-rounding artifacts.",
    )
    p_tl.add_argument(
        "--no-enrich",
        action="store_true",
        help="Skip per-device subtype/serial/model lookup. The join history "
        "is still complete; only the header line loses metadata.",
    )
    p_tl.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_tl.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_tl.add_argument("--port", type=int, default=443)
    p_tl.add_argument(
        "--no-progress",
        action="store_true",
        help="Suppress the parent-walk progress lines on stderr.",
    )

    p_apply = sub.add_parser(
        "apply",
        help="Apply ACTION lines from an operator-edited triage file.",
        description=(
            "Read an action file and apply each ACTION line as a TOS write. "
            "Default is dry-run: every action is logged but no HTTP write "
            "goes out. Pass --apply to commit.\n\n"
            "File format — one ACTION per line, '#' for comments:\n"
            "  ACTION <id_entity> <verb> [args...]\n\n"
            "Verbs:\n"
            "  change-subtype <code>     PUT /admin_entity_row/<id>/ "
            "with id_entity_subtype=<resolved-int>\n"
            "  decommission <date>       Close the device's open join + "
            "transition status to óvirkt on <date>\n"
            "  move <to_parent_id> <date>\n"
            "                            Close the device's open join + "
            "open a new join at <to_parent_id> on <date>\n"
            "  fill-gap <parent_id> <date_from> <date_to>\n"
            "                            POST a closed join for a known "
            "historical window (cfg-fix backfill)\n"
            "  patch-attribute-date <code> <old_date_from> <new_date_from>\n"
            "                            PATCH /attribute_value/<id> "
            "date_from — consumes triage files from\n"
            "                            `tos audit attribute-dates --triage`\n"
            "  add-attribute <code> <value> <date_from>\n"
            "                            POST /attribute_values — add a new open "
            "period to fill\n"
            "                            a required-attribute gap. Consumes triage "
            "files from\n"
            "                            `tos audit missing-attributes --triage`. "
            "Quote values\n"
            "                            with spaces, e.g. `'GPS stöð'`.\n"
            "  add-attribute-period <code> <value> <date_from> <date_to|open>\n"
            "                            POST /attribute_values for ONE period —\n"
            "                            closed (date_to=YYYY-MM-DD) or open\n"
            "                            (date_to=open). The multi-period history\n"
            "                            primitive: delete the stale single value,\n"
            "                            then chain these to rebuild a full\n"
            "                            firmware/attribute timeline. Idempotent.\n"
            "  delete-join <id_connection>\n"
            "                            DELETE /admin_entity_connection_row/<id> "
            "— permanently\n"
            "                            remove a join row. Destructive / "
            "history-erasing. Use\n"
            "                            ONLY on known-bad rows (e.g. "
            "SOPAC-convention\n"
            "                            split-monument workaround joins). "
            "Admin-only.\n"
            "  delete-attribute-value <id_attribute_value>\n"
            "                            DELETE /admin_attribute_value_row/<id> "
            "— permanently\n"
            "                            remove an attribute_value row. "
            "Destructive. Use on\n"
            "                            wrong-scope id_attribute FKs, "
            "duplicates, orphans.\n"
            "                            Admin-only.\n"
            "  defer                      no-op placeholder (review next run)\n\n"
            "Validation: each ACTION line is parsed before any HTTP call. "
            "If any line is malformed, nothing is sent. Otherwise actions "
            "run in file order; a single failed write logs the error and "
            "continues to the next."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit apply triage.txt              # dry-run (default)\n"
            "  tos audit apply triage.txt --apply      # commit writes\n"
            "  tos audit apply gran/x.txt --apply --commit   # write + git-commit the file\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_apply.add_argument(
        "action_file",
        help="Path to the action file (text, one ACTION per line).",
    )
    p_apply.add_argument(
        "--apply",
        action="store_true",
        help="Commit writes. Without this flag, payloads are logged only "
        "(safe default).",
    )
    p_apply.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_apply.add_argument("--port", type=int, default=443)
    p_apply.add_argument(
        "--json", action="store_true", help="Emit a structured JSON summary."
    )
    p_apply.add_argument(
        "--commit",
        action="store_true",
        help="After a fully-successful --apply, git-commit the action file in "
        "its own repository (e.g. gps-tos-corrections), so applied triage files "
        "don't sit uncommitted. Best-effort and non-fatal: a no-op on dry-run, "
        "when any action failed, or when the file isn't in a git repo. Never "
        "pushes.",
    )
    p_apply.add_argument(
        "--commit-message",
        "-m",
        default=None,
        help="Override the auto-generated message used by --commit.",
    )

    p_show = sub.add_parser(
        "show",
        help="Display a device's full record — attributes + (optional) join chronology.",
        description=(
            "Print the complete TOS record for one device: header, every "
            "attribute period (status / firmware / model / ...) grouped by "
            "code, and (when --no-joins is not set) the full chronological "
            "join history. Useful for verifying what TOS knows about a "
            "device after a write, or as input to deciding fill-gap / "
            "decommission actions.\n\n"
            "Accepts the device by id (preferred when known) or by "
            "(serial, subtype). The subtype is the canonical TOS code "
            "(``digitizer``, ``gps_clock``, ``gnss_receiver``, ...) — see "
            "vault note ``1778677922-tos-entity-subtype-codes`` for the "
            "full list. Unlike ``audit device --id N``, this verb is "
            "subtype-agnostic and works on the broader fleet."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit show --id 19712                # full record + joins (slow)\n"
            "  tos audit show --id 19712 --no-joins     # attributes only (fast)\n"
            "  tos audit show --serial G2584 --subtype digitizer --no-joins\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    show_target = p_show.add_mutually_exclusive_group(required=True)
    show_target.add_argument(
        "--id", dest="id_entity", type=int, help="Device id_entity."
    )
    show_target.add_argument(
        "--serial", help="Device serial number; requires --subtype."
    )
    p_show.add_argument(
        "--subtype",
        help="Canonical TOS subtype code (digitizer, gps_clock, ...). "
        "Required with --serial.",
    )
    p_show.add_argument(
        "--no-joins",
        action="store_true",
        help="Skip the join chronology (the ~110s index build). Attribute "
        "periods are still printed in full.",
    )
    p_show.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_show.add_argument("--port", type=int, default=443)

    p_attr = sub.add_parser(
        "attribute-dates",
        help="Flag TOS attribute periods misdated by data-entry stamp (rule 3).",
        description=(
            "Detect attribute periods whose `date_from` is later than the "
            "device's earliest known signal. TOS auto-stamps a period's "
            "date_from with the date the value was entered, not the date it "
            "became applicable — so retroactive data entry produces phantom "
            "transition dates that propagate into PrintTOS / sitelog / "
            "GAMIT. The discriminator is the station-side join time_from: "
            "when every attribute on a device is stamped at the entry date "
            "but the station's join carries a much earlier time_from, that "
            "contradiction surfaces the bug.\n\n"
            "Rule 3 fires when ``period.date_from > min(earliest attribute "
            "date_from, earliest station-side join time_from)``. By default "
            "only inherent codes (per data/attribute_codes.yaml) are "
            "checked — firmware bumps and other mutable transitions are "
            "skipped. Pass --include-mutable to widen.\n\n"
            "Exits 0 when no violations found, 1 when at least one is, "
            "2 on lookup / usage error. The (id_entity, code, date_from) "
            "triple in each violation is the natural suppression key for "
            "Layer 3 (data/audit_suppressions/attribute_dates.txt) — not "
            "implemented in this layer."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit attribute-dates ARHO\n"
            "  tos audit attribute-dates ARHO --verbose\n"
            "  tos audit attribute-dates RHOF --include-mutable --json\n"
            "  tos audit attribute-dates --id 1234 --subtypes antenna monument\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_attr.add_argument(
        "name", nargs="?", help="Station marker (e.g. ARHO) or display name."
    )
    p_attr.add_argument("--id", dest="id_entity", type=int, help="Station id_entity.")
    p_attr.add_argument(
        "--subtypes",
        nargs="+",
        help=(
            "Device subtypes to audit (short or canonical). Default: "
            "gnss_receiver, antenna, radome, monument."
        ),
    )
    p_attr.add_argument(
        "--include-mutable",
        action="store_true",
        help="Also check mutable codes (firmware bumps, status transitions, "
        "etc.). Default is inherent-only.",
    )
    p_attr.add_argument(
        "--include",
        action="append",
        default=[],
        dest="include",
        metavar="CODE[,CODE...]",
        help="Audit these codes regardless of their catalog classification "
        "(mutable, TODO, applies_to mismatch, gps_relevance=no all "
        "bypassed). Surgical alternative to --include-mutable. Repeatable, "
        "and each value may be a comma-separated list. Unknown codes "
        "raise an error with did-you-mean suggestions.",
    )
    p_attr.add_argument(
        "--exclude",
        action="append",
        default=[],
        dest="exclude",
        metavar="CODE[,CODE...]",
        help="Drop these codes entirely — not flagged, not even tracked as "
        "suppressed. Station-wide silencer (coarser than the per-violation "
        "SUPPRESS file). On conflict with --include, --exclude wins.",
    )
    p_attr.add_argument(
        "--catalog",
        type=Path,
        default=None,
        help="Override the catalog YAML path. Defaults to repo "
        "data/attribute_codes.yaml or $TOSTOOLS_ATTRIBUTE_CODES_PATH.",
    )
    p_attr.add_argument(
        "--suppressions",
        type=Path,
        default=None,
        help="Override the suppression file path. Defaults to "
        "data/audit_suppressions/attribute_dates.txt. File-not-found is "
        "silent (the file is opt-in).",
    )
    p_attr.add_argument(
        "--no-suppressions",
        action="store_true",
        help="Bypass the suppression file entirely; every rule-3 hit is "
        "reported. Useful to verify what a stale SUPPRESS line is hiding.",
    )
    p_attr.add_argument(
        "--triage",
        dest="triage_path",
        type=Path,
        default=None,
        help="Emit a draft ACTION file at this path. One commented "
        "`ACTION ... patch-attribute-date ...` line per violation, with "
        "earliest_known as the suggested new date_from. Feeds into "
        "`tos audit apply <file>` (dry-run by default).",
    )
    p_attr.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_attr.add_argument(
        "--verbose",
        action="store_true",
        help="Show extra context: anchor source per violation and any "
        "unknown attribute codes seen in TOS but missing from the catalog.",
    )
    p_attr.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_attr.add_argument("--port", type=int, default=443)

    p_chains = sub.add_parser(
        "version-chains",
        help="Flag a software_version chain that has drifted from firmware.",
        description=(
            "On a Septentrio, TOS carries ONE physical quantity on two "
            "attribute codes — firmware_version and software_version. Every "
            "writer except `cfg add-receiver` touches firmware only, so "
            "software drifts, and nothing compared them until this verb: "
            "`tos station verify` reported clean on a chain years stale. It "
            "is not cosmetic — software_version[:6] is the SwVer column of "
            "GAMIT station.info.\n\n"
            "The comparison is PERIOD-AWARE. Comparing only the open period "
            "misses a chain whose history diverged while its tip happens to "
            "agree — that is exactly how six stations were called clean in "
            "the 2026-08-22 sweep (HVEL, ISAK, KALT, NYLA, SENG, THNA).\n\n"
            "Septentrio only: on Trimble the two codes are genuinely "
            "different quantities, so those receivers are reported as "
            "skipped rather than silently dropped.\n\n"
            "Exit 0 clean, 1 divergence found."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_chains.add_argument("name", nargs="?", help="Station marker, e.g. VMEY.")
    p_chains.add_argument("--id", type=int, dest="id_entity", help="Station id.")
    p_chains.add_argument("--json", action="store_true", help="JSON output.")
    p_chains.add_argument("--server", default="vi-api.vedur.is")
    p_chains.add_argument("--port", type=int, default=443)

    p_catalog = sub.add_parser(
        "attribute-catalog",
        help="Reconcile data/attribute_codes.yaml against the TOS schema.",
        description=(
            "The attribute catalog is hand-written — every entry carries "
            "`walked: false` — and nothing ever checked its code names "
            "against TOS. It drifted: it lists `close_date` where TOS calls "
            "the same attribute `date_end` (identical Icelandic label, 844 "
            "stations), so `tos search --active-gps` expands to a predicate "
            "the catalog does not contain and `tosGPS search` refuses.\n\n"
            "Observation cannot settle this. `--attribute-list` aggregates "
            "over the values entities carry, so a code nothing carries looks "
            "exactly like a code that does not exist. The authority is "
            "GET /admin_attribute_rows — the attribute TYPE table, one row "
            "per (code, entity_type), needing no credentials.\n\n"
            "Two findings, different remedies:\n"
            "  phantom  — in the catalog, absent from TOS. The catalog is "
            "wrong. When a live code shares the Icelandic label, that is the "
            "rename candidate and is printed alongside.\n"
            "  unlisted — defined in TOS and carried by live entities, but "
            "absent from the catalog, so unreachable under `tosGPS search`.\n\n"
            "Severity follows blast radius. A phantom code that a WRITE path "
            "could reach (it carries gps_required_for / "
            "gps_required_when_installed / gps_recommended_for) is an error — "
            "it would propose a TOS write for an attribute TOS cannot accept. "
            "One that only pollutes the search vocabulary is a warning. Today "
            "none are errors; the audit re-checks that rather than assume it.\n\n"
            "Exit 0 clean, 1 findings, 2 usage/transport error."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_catalog.add_argument(
        "--all-unlisted",
        action="store_true",
        help=(
            "Report every schema code the catalog omits, not just those a "
            "live entity carries. Adds the ~90 codes belonging to other "
            "disciplines, which this catalog has no business listing."
        ),
    )
    p_catalog.add_argument(
        "--domain",
        action="append",
        dest="domains",
        help=(
            "Domain(s) whose live entities define 'observed' (repeatable; "
            "default: geophysical meteorological hydrological)."
        ),
    )
    p_catalog.add_argument(
        "--catalog-path",
        type=Path,
        help="Override the catalog file (default: the packaged one).",
    )
    p_catalog.add_argument("--json", action="store_true", help="JSON output.")
    p_catalog.add_argument("--server", default="vi-api.vedur.is")
    p_catalog.add_argument("--port", type=int, default=443)

    p_missing = sub.add_parser(
        "missing-attributes",
        help="Flag required TOS attributes that have no open period.",
        description=(
            "Walk a station + its open child devices + monument and flag "
            "every catalog code where the entity's subtype is listed in "
            "``gps_required_for`` but the entity has no open attribute "
            "period for it. Complements `attribute-dates` (which checks "
            "the dates of attributes that *exist*); this verb checks the "
            "presence of attributes that *should* exist.\n\n"
            "Rule: for each entity in scope (station + open GPS-quartet "
            "children — gnss_receiver, antenna, radome, monument), iterate "
            "the catalog rules for that entity's scope. Flag every code "
            "where ``entity.code_entity_subtype ∈ entry['gps_required_for']`` "
            "AND the entity has no open attribute period for that code. "
            "Filters: ``gps_relevance == 'yes'`` gates above "
            "``gps_required_for`` — TODO / maybe / no entries are silently "
            "skipped until the operator classifies them.\n\n"
            "Exits 0 when no violations found (or all were suppressed), "
            "1 when at least one violation survives, 2 on lookup / usage "
            "error. The ``(id_entity, code)`` 2-tuple in each violation "
            "is the natural suppression key for Layer 3 "
            "(data/audit_suppressions/missing_attributes.txt)."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit missing-attributes HAUC\n"
            "  tos audit missing-attributes HAUC --verbose\n"
            "  tos audit missing-attributes HAUC --triage hauc_missing.txt\n"
            "  tos audit missing-attributes --id 1234 --subtypes antenna monument\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_missing.add_argument(
        "name", nargs="?", help="Station marker (e.g. HAUC) or display name."
    )
    p_missing.add_argument(
        "--id", dest="id_entity", type=int, help="Station id_entity."
    )
    p_missing.add_argument(
        "--all",
        action="store_true",
        help=(
            "Audit EVERY station in stations.cfg instead of one. Read-only "
            "survey: prints a per-station tally and a defect-class summary, "
            "never a triage file (--triage is refused). Slow — one station is "
            "several history fetches, so the whole fleet is tens of minutes. "
            "Per-station failures are isolated, not fatal."
        ),
    )
    p_missing.add_argument(
        "--cfg",
        help=(
            "stations.cfg path for --all. Default: $GPS_CONFIG_PATH/stations.cfg "
            "→ ~/.config/gpsconfig/stations.cfg."
        ),
    )
    p_missing.add_argument(
        "--subtypes",
        nargs="+",
        help=(
            "Device subtypes to audit (short or canonical). Default: "
            "gnss_receiver, antenna, radome, monument."
        ),
    )
    p_missing.add_argument(
        "--catalog",
        type=Path,
        default=None,
        help="Override the catalog YAML path. Defaults to repo "
        "data/attribute_codes.yaml or $TOSTOOLS_ATTRIBUTE_CODES_PATH.",
    )
    p_missing.add_argument(
        "--suppressions",
        type=Path,
        default=None,
        help="Override the suppression file path. Defaults to "
        "data/audit_suppressions/missing_attributes.txt. File-not-found "
        "is silent (the file is opt-in).",
    )
    p_missing.add_argument(
        "--no-suppressions",
        action="store_true",
        help="Bypass the suppression file entirely; every missing-attribute "
        "hit is reported. Useful to verify what a stale SUPPRESS line is hiding.",
    )
    p_missing.add_argument(
        "--triage",
        dest="triage_path",
        type=Path,
        default=None,
        help="Emit a draft ACTION file at this path. One commented "
        "`ACTION ... add-attribute ...` line per violation, with the "
        "catalog's default_value pre-filled when present (otherwise "
        "<FILL_VALUE>) and the device's earliest open-join time_from "
        "as the date hint (otherwise <FILL_DATE>).",
    )
    p_missing.add_argument(
        "--station-info",
        dest="station_info",
        type=Path,
        default=None,
        help="Fill suggested values from a GAMIT station.info file instead of "
        "catalog defaults, matched on antenna serial + install date. It is the "
        "field record of what was actually installed: it supplies "
        "antenna_height, the DHARP reference point, and the surveyed "
        "north/east eccentricities the catalog can only default to 0.0.",
    )
    p_missing.add_argument(
        "--history",
        action="store_true",
        help="Also audit DECOMMISSIONED devices (closed joins), not just the "
        "ones currently installed. A retired antenna still appears in IGS "
        "site-log section 4 and in the header of every RINEX recorded while it "
        "was installed, so its missing attributes are published even though "
        "they are not a live operational gap. Rows are marked "
        "[decommissioned].",
    )
    p_missing.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_missing.add_argument(
        "--verbose",
        action="store_true",
        help="Show extra context: SUPPRESS hint per violation and any "
        "entries that were silenced by the suppression file.",
    )
    p_missing.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_missing.add_argument("--port", type=int, default=443)

    p_coverage = sub.add_parser(
        "visit-coverage",
        help=(
            "Flag equipment-change events with no vitjun within ±N days. "
            "Phase D of the vitjanir CLI expansion."
        ),
        description=(
            "Cross-reference a station's join history against its "
            "vitjun history. For each join-open event in the --since "
            "window (default last 2 years, skips the 2014-10-17 "
            "cleanup-artifact pattern), check whether any vitjun on "
            "the station has start_time within ±N days of the event. "
            "Uncovered events become violations.\n\n"
            "v1 scope is intentionally narrow: opens only (not closes "
            "or attribute writes), station-attached vitjanir only "
            "(device-attached coverage will land when GPS-device "
            "vitjanir start appearing — empirically zero today).\n\n"
            "Use --triage to emit a draft action file with one "
            "commented `add-visit` ACTION per violation."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit visit-coverage HEDI\n"
            "  tos audit visit-coverage HEDI --since 2020-01-01\n"
            "  tos audit visit-coverage HEDI --coverage-window-days 14\n"
            "  tos audit visit-coverage HEDI --triage hedi_coverage.txt\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_coverage.add_argument(
        "name", nargs="?", help="Station marker (e.g. HEDI) or display name."
    )
    p_coverage.add_argument(
        "--id", dest="id_entity", type=int, help="Station id_entity."
    )
    p_coverage.add_argument(
        "--since",
        default=None,
        help=(
            "Earliest event date to audit (YYYY-MM-DD). Default: today "
            "minus 2 years. Older join-opens are silently skipped."
        ),
    )
    p_coverage.add_argument(
        "--coverage-window-days",
        dest="coverage_window_days",
        type=int,
        default=7,
        help=(
            "Half-width of the coverage window in days. ±N days around "
            "each event. Default 7."
        ),
    )
    p_coverage.add_argument(
        "--suppressions",
        type=Path,
        default=None,
        help=(
            "Override the suppression file path. Defaults to "
            "data/audit_suppressions/visit_coverage.txt. File-not-found "
            "is silent (the file is opt-in)."
        ),
    )
    p_coverage.add_argument(
        "--no-suppressions",
        action="store_true",
        help=(
            "Bypass the suppression file entirely. Useful to see what a "
            "stale SUPPRESS line is hiding."
        ),
    )
    p_coverage.add_argument(
        "--triage",
        dest="triage_path",
        type=Path,
        default=None,
        help=(
            "Emit a draft ACTION file at this path. One commented "
            '`ACTION ... add-visit change <event_date> "<FILL_WORK>"` '
            "line per violation."
        ),
    )
    p_coverage.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_coverage.add_argument(
        "--verbose",
        action="store_true",
        help="Show suppressed entries with file:lineno references.",
    )
    p_coverage.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_coverage.add_argument("--port", type=int, default=443)

    p_contact_dates = sub.add_parser(
        "contact-dates",
        help=(
            "Flag contact↔station relationships with a TOS-migration "
            "date (non-midnight per_time_from)."
        ),
        description=(
            "When TOS contacts were bulk-loaded into the new system, "
            "each contact↔station relationship got a time_from set to "
            "the moment of the load, not the real ownership-start date. "
            "The signal: a non-midnight time-of-day (genuine dates are "
            "recorded at T00:00:00; migration bulk-loads carry a real "
            "clock time, identical within each batch — e.g. 26 "
            "relationships all at 2025-02-04T15:32:38).\n\n"
            "Flags every relationship whose per_time_from has a "
            "non-midnight time component. Use --triage to emit "
            "patch-contact-relationship ACTIONs that backdate each to "
            "the station's earliest_known (the `start` token)."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit contact-dates RHOF\n"
            "  tos audit contact-dates RHOF --triage rhof_contacts.txt\n"
            "  tos audit contact-dates RHOF --no-suppressions --json\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_contact_dates.add_argument(
        "name", nargs="?", help="Station marker (e.g. RHOF) or display name."
    )
    p_contact_dates.add_argument(
        "--id", dest="id_entity", type=int, help="Station id_entity."
    )
    p_contact_dates.add_argument(
        "--suppressions",
        type=Path,
        default=None,
        help=(
            "Override the suppression file path. Defaults to "
            "data/audit_suppressions/contact_dates.txt. File-not-found "
            "is silent (the file is opt-in)."
        ),
    )
    p_contact_dates.add_argument(
        "--no-suppressions",
        action="store_true",
        help="Bypass the suppression file entirely.",
    )
    p_contact_dates.add_argument(
        "--triage",
        dest="triage_path",
        type=Path,
        default=None,
        help=(
            "Emit a draft ACTION file at this path. One commented "
            "`ACTION <station> patch-contact-relationship <id_rel> "
            "time_from start` line per violation."
        ),
    )
    p_contact_dates.add_argument(
        "--json", action="store_true", help="Emit JSON instead of plain text."
    )
    p_contact_dates.add_argument(
        "--verbose",
        action="store_true",
        help="Show suppressed entries with file:lineno references.",
    )
    p_contact_dates.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_contact_dates.add_argument("--port", type=int, default=443)

    p_verify = sub.add_parser(
        "verify-from-rinex",
        help=(
            "Cross-check TOS state against the cold RINEX archive. Detects "
            "data gaps, receiver-brand transitions, and TOS-claimed dates "
            "that don't match what's archived."
        ),
        description=(
            "Walks ``<archive>/<YYYY>/<mon>/<STATION>/15s_24hr/{raw,rinex}/`` "
            "for a station, classifies each archived file by receiver-brand "
            "family (`.sbf` → septentrio, `.T02` → trimble_netr9, etc.), and "
            "compares the resulting timeline against TOS's child-device "
            "joins. Surfaces brand transitions, multi-day gaps, and "
            "discrepancies between TOS-claimed join start dates and the "
            "earliest archived day for each brand.\n\n"
            "Archive root is resolved in order: --archive-root → env "
            "TOSTOOLS_ARCHIVE_ROOT → ``receivers.cfg [archive_paths] "
            "cold_archive_prepath`` (shared with the receivers package) → "
            "probe ``/mnt/rawgpsdata`` then ``/mnt_data/rawgpsdata``. Pin "
            "the path by adding ``cold_archive_prepath`` to the shared cfg."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit verify-from-rinex --station SAVI\n"
            "  tos audit verify-from-rinex --station SAVI --json\n"
            "  tos audit verify-from-rinex --station SAVI "
            "--archive-root /mnt_data/rawgpsdata\n"
            "  tos audit verify-from-rinex --station SAVI --min-gap-days 90\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_verify.add_argument(
        "--station",
        required=True,
        help="Station marker (e.g. SAVI). Case-insensitive.",
    )
    p_verify.add_argument(
        "--archive-root",
        type=Path,
        default=None,
        help=(
            "Override the resolved archive root. Default: env "
            "TOSTOOLS_ARCHIVE_ROOT, then receivers.cfg, then probed mount."
        ),
    )
    p_verify.add_argument(
        "--min-gap-days",
        type=int,
        default=30,
        help="Minimum gap to surface in the report (default: 30 days).",
    )
    p_verify.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON instead of pretty text.",
    )
    p_verify.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_verify.add_argument("--port", type=int, default=443)

    p_recon = sub.add_parser(
        "reconstruct-from-archive",
        help=(
            "Draft a device-history reconstruction triage from the cold RINEX "
            "archive: patch-join-date for backdated open joins + a REVIEW block "
            "for missing eras and the composite height split."
        ),
        description=(
            "Reconciles the empirical hardware eras (rinex-timeline, receiver + "
            "antenna) against TOS's child joins and emits an apply-ready triage. "
            "Deterministic backdated-join fixes are UNCOMMENTED (the archive "
            "proves the current unit's install date); archive eras with no TOS "
            "device, and the station.info composite -> monument/ARP height split, "
            "go in a commented REVIEW block for a human. Never auto-applies.\n\n"
            "Archive root resolves like verify-from-rinex (--archive-root -> env "
            "TOSTOOLS_ARCHIVE_ROOT -> receivers.cfg -> mount probe)."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit reconstruct-from-archive --station KOSK\n"
            "  tos audit reconstruct-from-archive --station KOSK "
            "--triage kosk/kosk_reconstruct.txt\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_recon.add_argument(
        "--station", required=True, help="Station marker (e.g. KOSK). Case-insensitive."
    )
    p_recon.add_argument(
        "--triage",
        default=None,
        help="Write the triage ACTION file here. Default: print to stdout.",
    )
    p_recon.add_argument(
        "--station-info",
        default=None,
        help=(
            "GAMIT station.info to enrich missing eras (curated model + "
            "composite ARP height). Default: the repo SOPAC station.info if found."
        ),
    )
    p_recon.add_argument(
        "--no-serial-lookup",
        action="store_true",
        help=(
            "Skip the serial dup-guard (device find) fleet walk (~110s/serial). "
            "Missing eras are then reported unclassified (adopt-vs-create by hand)."
        ),
    )
    p_recon.add_argument(
        "--archive-root",
        type=Path,
        default=None,
        help="Override the resolved archive root (env -> cfg -> probe otherwise).",
    )
    p_recon.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_recon.add_argument("--port", type=int, default=443)

    p_rtl = sub.add_parser(
        "rinex-timeline",
        help=(
            "Empirical receiver / firmware / antenna timeline from the cold "
            "RINEX archive (no TOS). The truth onboard-station consumes."
        ),
        description=(
            "Reads RINEX headers across "
            "``<archive>/<YYYY>/<mon>/<STATION>/<rate>/rinex/`` and returns the "
            "segmented history of one metadata field:\n"
            "  receiver — physical receiver units (firmware bumps coalesced),\n"
            "  firmware — every REC # / TYPE / VERS firmware change,\n"
            "  antenna  — ANT # / TYPE + ANTENNA: DELTA H/E/N (type/radome/"
            "serial/height).\n\n"
            "Boundaries are found by binary-searching header keys, so a 25-year "
            "station costs a few dozen header reads, not thousands. Archive root "
            "resolves like verify-from-rinex: --archive-root → env "
            "TOSTOOLS_ARCHIVE_ROOT → receivers.cfg [archive_paths] "
            "cold_archive_prepath → mount probe."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit rinex-timeline --station OLKE --field firmware\n"
            "  tos audit rinex-timeline --station OLKE --field receiver --json\n"
            "  tos audit rinex-timeline --station RHOF --field antenna\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_rtl.add_argument(
        "--station",
        required=True,
        help="Station marker (e.g. OLKE). Case-insensitive.",
    )
    p_rtl.add_argument(
        "--field",
        choices=("receiver", "firmware", "antenna"),
        default="receiver",
        help="Which metadata field to segment (default: receiver).",
    )
    p_rtl.add_argument(
        "--rate",
        default="15s_24hr",
        help="Archive rate subdir to read (default: 15s_24hr).",
    )
    p_rtl.add_argument(
        "--archive-root",
        type=Path,
        default=None,
        help=(
            "Override the resolved archive root. Default: env "
            "TOSTOOLS_ARCHIVE_ROOT, then receivers.cfg, then probed mount."
        ),
    )
    p_rtl.add_argument(
        "--json", action="store_true", help="Emit JSON instead of pretty text."
    )
    # --server/--port are unused by this read-only verb but the shared
    # post-parse client construction below references them.
    p_rtl.add_argument("--server", default="vi-api.vedur.is", help=argparse.SUPPRESS)
    p_rtl.add_argument("--port", type=int, default=443, help=argparse.SUPPRESS)

    p_fwc = sub.add_parser(
        "firmware-chain",
        help=(
            "Reconstruct a receiver's firmware history from the archive and emit "
            "an apply-ready triage (delete stale TOS firmware rows + one "
            "add-attribute-period per firmware period)."
        ),
        description=(
            "Mines the archive firmware timeline for the station's CURRENT "
            "receiver, normalizes + merges it, and tiers it: single / clean "
            "(strictly-increasing semver → auto-appliable full chain) / netrs "
            "(1.x headers unreliable → current-period-only via --probe-value) / "
            "anomaly (non-monotonic → commented). The triage is DESTRUCTIVE (it "
            "deletes every existing firmware row); serial-truncation drift, "
            "anomalies, and a pre-existing multi-period TOS chain all force "
            "COMMENTED (manual-review) output. Read-only vs TOS."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit firmware-chain --station OLKE\n"
            "  tos audit firmware-chain --station OLKE --emit-triage\n"
            "  tos audit firmware-chain --station BLEI --probe-value 1.3-2\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_fwc.add_argument(
        "--station", required=True, help="Station marker (e.g. OLKE). Case-insensitive."
    )
    p_fwc.add_argument(
        "--probe-value",
        default=None,
        help=(
            "Operator-supplied live firmware string, used as the single value for "
            "the netrs tier (tostools does not probe receivers)."
        ),
    )
    p_fwc.add_argument(
        "--rate", default="15s_24hr", help="Archive rate subdir (default: 15s_24hr)."
    )
    p_fwc.add_argument(
        "--archive-root",
        type=Path,
        default=None,
        help="Override the resolved archive root (default: env / cfg / mount probe).",
    )
    p_fwc.add_argument(
        "--emit-triage",
        action="store_true",
        help=(
            "Write the triage file into the corrections repo "
            "(<repo>/<sid>/<sid>_firmware_chain_<YYYYMMDD>.txt) instead of only "
            "printing the ACTION lines."
        ),
    )
    p_fwc.add_argument(
        "--triage-dir",
        type=Path,
        default=None,
        help="Override the corrections-repo dir the triage is written under.",
    )
    p_fwc.add_argument(
        "--json", action="store_true", help="Emit JSON instead of pretty text."
    )
    p_fwc.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p_fwc.add_argument("--port", type=int, default=443)

    p_con = sub.add_parser(
        "constellations",
        help=(
            "Cross-check the current receiver's TOS constellation toggles "
            "(GPS/GLO/GAL/BDS/QZSS/SBAS/IRN) against what the archive records."
        ),
        description=(
            "Reads the constellation set from the most recent daily RINEX header "
            "(RINEX-3 SYS / # / OBS TYPES) and compares it to the open TOS toggles "
            "on the station's current gnss_receiver.\n\n"
            "  data shows a system, TOS silent → propose set true (safe even from "
            "an R2 reading — recorded means on);\n"
            "  TOS says true, data lacks it → 'review', ONLY for a reliable R3 "
            "reading (R2 under-reports, so its absence proves nothing).\n\n"
            "TWO archive authorities, in order. An R3 header is authoritative and "
            "is used as-is. When the header is R2 or unparseable it cannot answer "
            "— R2 under-reports — so the day's RAW SBF is decoded with sbf2rin "
            "instead. That decode is the only thing that can answer the 2017-2025 "
            "span, and the report names which one replied ('archive RINEX ...' vs "
            "'raw SBF decode ...'): a decode yields an R3 reading, so without the "
            "label it would look like the archived header said it.\n"
            "Degrades gracefully — with no sbf2rin on PATH, or no raw archived "
            "for that day, it falls back to the header reading alone.\n\n"
            "The live-receiver query (authoritative for PolaRX5) is the preferred "
            "confirmation; this verb reads the archive. Archive root resolves like "
            "verify-from-rinex (--archive-root → env → cfg → mount probe)."
        ),
        epilog=(
            "Examples:\n"
            "  tos audit constellations NYLA\n"
            "  tos audit constellations NYLA --triage\n"
            "  tos audit constellations NYLA --json\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_con.add_argument("name", help="Station marker (e.g. NYLA). Case-insensitive.")
    p_con.add_argument(
        "--archive-root",
        type=Path,
        default=None,
        help="Override the resolved archive root (default: env / cfg / mount probe).",
    )
    p_con.add_argument(
        "--triage",
        action="store_true",
        help="Print apply-ready ACTION lines for the set-true findings.",
    )
    p_con.add_argument(
        "--history",
        action="store_true",
        help=(
            "Reconstruct constellations for EVERY receiver device period (incl. "
            "decommissioned), not just the current one — first/last + binary "
            "search over the archive, per-period add-attribute-period triage."
        ),
    )
    p_con.add_argument(
        "--min-segment-days",
        type=int,
        default=None,
        help=(
            "--history: ignore reconstructed segments shorter than this many "
            "days as power-up/config noise (default 4)."
        ),
    )
    p_con.add_argument(
        "--triage-path",
        type=Path,
        default=None,
        help=(
            "--history: write a clean apply-ready action file here (commented "
            "ACTIONs — uncomment the ones you trust, then `tos audit apply`)."
        ),
    )
    p_con.add_argument(
        "--json", action="store_true", help="Emit JSON instead of pretty text."
    )
    p_con.add_argument("--server", default="vi-api.vedur.is", help=argparse.SUPPRESS)
    p_con.add_argument("--port", type=int, default=443, help=argparse.SUPPRESS)

    args = p.parse_args(argv)

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    client = TOSClient(base_url=base_url)

    # The GPS gate, on the one client this handler already built so the token
    # cache and any --server/--port override still apply. No-op under `tos`.
    if not _gate_audit_station(
        client, args, profile.admits_station if profile is not None else None
    ):
        return 2

    if args.kind == "device":
        if args.serial and not args.subtype:
            print("--subtype is required when using --serial", file=sys.stderr)
            return 2
        try:
            report = audit_mod.audit_device(
                client,
                serial=args.serial,
                id_entity=args.id_entity,
                subtype=args.subtype,
            )
        except (LookupError, ValueError) as e:
            print(str(e), file=sys.stderr)
            return 2
        if args.json:
            print(
                _json.dumps(
                    _device_report_to_dict(report), ensure_ascii=False, indent=2
                )
            )
        else:
            _print_device_report(report, verbose=args.verbose)
        return 0 if report.invariant_I1_ok else 1

    if args.kind == "orphans":
        try:
            scan = audit_mod.list_orphan_devices(
                client, subtype=args.subtype, models=args.models
            )
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        if args.json:
            print(_json.dumps(_orphan_scan_to_dict(scan), ensure_ascii=False, indent=2))
        else:
            _print_orphan_scan(scan, verbose=args.verbose)
        return 1 if scan.orphan_reports else 0

    if args.kind == "station":
        try:
            report = audit_mod.audit_station(
                client, name=args.name, id_entity=args.id_entity
            )
        except (LookupError, ValueError) as e:
            print(str(e), file=sys.stderr)
            return 2
        if args.json:
            print(
                _json.dumps(
                    _station_report_to_dict(report), ensure_ascii=False, indent=2
                )
            )
        else:
            _print_station_report(report, verbose=args.verbose)
        return 0 if report.invariant_I2_ok else 1

    if args.kind == "fleet-gaps":
        from . import history as history_mod

        if args.subtype and args.no_enrich:
            print(
                "--subtype requires per-device enrichment; drop --no-enrich.",
                file=sys.stderr,
            )
            return 2
        canonical_subtype = (
            audit_mod.canonical_subtype(args.subtype) if args.subtype else None
        )
        if args.no_progress or args.json or not sys.stderr.isatty():
            walk_progress = None
            enumerate_progress = None
        else:
            sys.stderr.write(
                "Resolving station markers (one basic_search per marker, "
                "~100s for the IMO fleet)...\n"
            )
            sys.stderr.flush()
            enumerate_progress = _stderr_progress("markers")
            walk_progress = _stderr_progress("parents")
        try:
            report = history_mod.scan_fleet_gaps(
                client,
                min_days=args.min_days,
                include_orphans=not args.no_orphans,
                enrich=not args.no_enrich,
                subtype=canonical_subtype,
                progress=walk_progress,
                enumerate_progress=enumerate_progress,
                with_timelines=args.with_timelines,
            )
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        if args.json:
            print(
                _json.dumps(
                    _fleet_gap_report_to_dict(report, top=args.top),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            _print_fleet_gap_report(report, top=args.top, verbose=args.verbose)
        return 0

    if args.kind == "duplicate-serials":
        import json as _json

        from . import audit_duplicate_serials as dupser_mod

        canonical_subtype = (
            audit_mod.canonical_subtype(args.subtype) if args.subtype else None
        )

        if getattr(args, "arbitrate", False):
            if not args.serial:
                print("--arbitrate requires --serial", file=sys.stderr)
                return 2
            return _audit_arbitrate_main(
                client, args.serial, canonical_subtype or "gnss_receiver", args
            )

        dup_progress: Optional[Callable[..., None]] = None
        if not (args.no_progress or args.json or not sys.stderr.isatty()):
            sys.stderr.write(
                "Resolving station markers + walking joins (~110s for the IMO "
                "fleet), then one serial fetch per device...\n"
            )
            sys.stderr.flush()

            def _emit_dup_progress(idx: int, total: int, n_dups: int) -> None:
                end = "\n" if idx == total else ""
                sys.stderr.write(f"\r  devices: {idx}/{total}{end}")
                sys.stderr.flush()

            dup_progress = _emit_dup_progress

        coverage: Dict[str, int] = {}
        groups = dupser_mod.find_duplicate_serials(
            client,
            subtype=canonical_subtype,
            include_synthetic=args.include_synthetic,
            progress=dup_progress,
            coverage=coverage,
        )
        if args.json:
            print(
                _json.dumps(
                    {"coverage": coverage, "groups": groups},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(dupser_mod.format_report(groups, verbose=args.verbose))
            walked = coverage.get("parents_walked", 0)
            failed = coverage.get("parents_failed", 0)
            footer = f"\ncoverage: {walked} parents walked, {failed} failed"
            if failed:
                footer += (
                    " — count is a FLOOR, not a census (dups under the "
                    "dropped parents are invisible)"
                )
            print(footer)
        if args.strict and groups:
            return 1
        return 0

    if args.kind == "fleet-sweep":
        import json as _json

        from . import audit_fleet_sweep as sweep_mod
        from . import history as history_mod

        # Resolve stations.cfg: --cfg override, else the shared search order
        # ($GPS_CONFIG_PATH/stations.cfg → ~/.config/gpsconfig/stations.cfg).
        cfg_path = str(args.cfg) if args.cfg else history_mod.default_station_cfg_path()
        if not cfg_path:
            print(
                "Could not locate stations.cfg. Set GPS_CONFIG_PATH or pass "
                "--cfg PATH.",
                file=sys.stderr,
            )
            return 2
        try:
            cfg = sweep_mod.parse_stations_cfg(cfg_path)
        except OSError as e:
            print(f"Could not read stations.cfg ({cfg_path}): {e}", file=sys.stderr)
            return 2

        markers = list(args.markers or []) + list(args.stations or [])
        if not markers:
            # Whole-cfg default: IMO fleet only, excluding the IGS reference
            # sites (no TOS entity, so nothing to audit). An EXPLICIT marker
            # is still honoured — asking for one by name overrides the scope.
            markers = sweep_mod.imo_fleet_markers(cfg)
        markers = [m.upper() for m in markers]

        # Read-only verb, but find_station_by_marker is a TOSWriter method
        # (its live /entity/search/ path finds freshly-created stations that
        # basic_search's fuzzy index lags on — needed for just-reconstructed
        # stations like KRIV). dry_run=True never writes; no credentials are
        # needed for these GET reads. Do NOT "fix" this back to TOSClient.
        from .api.tos_writer import TOSWriter

        writer = TOSWriter(base_url=base_url, dry_run=True)

        progress: Optional[Any] = None
        if not (args.no_progress or args.json or not sys.stderr.isatty()):

            def _emit_progress(idx, total, marker, result):
                tag = (
                    ",".join(result.get("flags", []))
                    or result.get("note")
                    or result.get("error")
                    or "clean"
                )
                sys.stderr.write(f"[{idx}/{total}] {marker}: {tag}\n")
                sys.stderr.flush()

            progress = _emit_progress

        # Sweep ALL requested markers (never filter here): the --out artifact
        # and the text denominator must reflect the full sweep. --only-diffs
        # is a display filter applied only to what's shown, not to the data.
        all_results = sweep_mod.run_fleet_sweep(writer, markers, cfg, progress=progress)
        flagged = [r for r in all_results if r.get("flags")]
        shown = flagged if args.only_diffs else all_results

        if args.out:
            payload = {
                "total": len(all_results),
                "flagged": len(flagged),
                "results": all_results,
            }
            with open(args.out, "w", encoding="utf-8") as fh:
                _json.dump(payload, fh, ensure_ascii=False, indent=2)

        if args.json:
            print(_json.dumps(shown, ensure_ascii=False, indent=2))
        else:
            print(sweep_mod.format_report(shown, total=len(all_results)))

        if args.strict and flagged:
            return 1
        return 0

    if args.kind == "apply":
        return _apply_main(args)

    if args.kind == "show":
        if args.serial and not args.subtype:
            print("--subtype is required when using --serial", file=sys.stderr)
            return 2
        try:
            display_device_record(
                client,
                serial=args.serial,
                id_entity=args.id_entity,
                subtype=args.subtype,
                with_joins=not args.no_joins,
            )
        except (LookupError, ValueError) as e:
            print(str(e), file=sys.stderr)
            return 2
        return 0

    if args.kind == "timeline":
        from . import history as history_mod

        if args.no_progress or args.json or not sys.stderr.isatty():
            walk_progress = None
            enumerate_progress = None
        else:
            sys.stderr.write(
                "Resolving station markers (one basic_search per marker, "
                "~100s for the IMO fleet)...\n"
            )
            sys.stderr.flush()
            enumerate_progress = _stderr_progress("markers")
            walk_progress = _stderr_progress("parents")
        report = history_mod.get_device_timelines(
            client,
            args.ids,
            min_gap_days=args.min_gap_days,
            enrich=not args.no_enrich,
            progress=walk_progress,
            enumerate_progress=enumerate_progress,
        )
        if args.json:
            print(
                _json.dumps(
                    _timelines_report_to_dict(report),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            _print_timelines_report(report)
        return 0

    if args.kind == "attribute-dates":
        from . import audit_attribute_dates as add_mod

        # Flatten the repeatable + comma-separated --include / --exclude
        # forms into plain lists. argparse handles `--include a --include b`
        # via action='append'; we add comma-splitting on top so
        # `--include a,b` is equivalent. Why post-process here instead of
        # in argparse: type=callable would split a single value but lose
        # the per-flag composition with append.
        def _flatten_codes(values):
            out = []
            for v in values or []:
                out.extend(c.strip() for c in v.split(",") if c.strip())
            return out

        include_codes = _flatten_codes(args.include)
        exclude_codes = _flatten_codes(args.exclude)

        try:
            report = add_mod.audit_station_attribute_dates(
                client,
                name=args.name,
                id_entity=args.id_entity,
                subtypes=args.subtypes,
                include_mutable=args.include_mutable,
                include_codes=include_codes or None,
                exclude_codes=exclude_codes or None,
                catalog_path=args.catalog,
                suppressions_path=args.suppressions,
                use_suppressions=not args.no_suppressions,
            )
        except (LookupError, ValueError, FileNotFoundError) as e:
            print(str(e), file=sys.stderr)
            return 2
        if report.included_codes_unmatched:
            print(
                "note: --include matched 0 attributes on this station for: "
                f"{', '.join(report.included_codes_unmatched)} "
                "(typo? wrong station? wrong subtype filter?)",
                file=sys.stderr,
            )
        if report.suppressions_errors:
            print(
                f"warning: {len(report.suppressions_errors)} malformed line(s) "
                f"in {report.suppressions_path}:",
                file=sys.stderr,
            )
            for err in report.suppressions_errors:
                print(
                    f"  line {err.line_no}: {err.message}",
                    file=sys.stderr,
                )
        if args.triage_path:
            from .archive import resolve_triage_path

            audit_cmd = "tos audit " + " ".join(argv)
            # The path as the operator typed it — a relative path resolves
            # under the corrections repo on apply too, so echo it verbatim in
            # the header + next-step hint below.
            apply_ref = str(args.triage_path)
            content = add_mod.format_triage_file(
                report, audit_command=audit_cmd, apply_path=apply_ref
            )
            # cwd-safe: a relative path resolves under the gps-tos-corrections
            # repo (matching `tos device --triage` / `tos audit apply`), so
            # `--triage nyla/nyla_x.txt` lands in the corrections repo no matter
            # where tos is run from — not silently under the current directory.
            triage_path = resolve_triage_path(args.triage_path)
            triage_path.parent.mkdir(parents=True, exist_ok=True)
            triage_path.write_text(content, encoding="utf-8")
            print(
                f"wrote triage file: {triage_path} "
                f"({len(report.violations)} violation(s))",
                file=sys.stderr,
            )
            if report.violations:
                print(
                    "next: review + uncomment the ACTION line(s), then:\n"
                    f"  tos audit apply {apply_ref}                  "
                    "# dry-run preview\n"
                    f"  tos audit apply {apply_ref} --apply --commit  "
                    "# write to TOS + record in gps-tos-corrections",
                    file=sys.stderr,
                )
        if args.json:
            print(
                _json.dumps(
                    _attribute_date_report_to_dict(report),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            _print_attribute_date_report(report, verbose=args.verbose)
        return 1 if report.has_violations else 0

    if args.kind == "attribute-catalog":
        from . import audit_attribute_catalog as aac_mod
        from . import search as search_mod

        try:
            schema = aac_mod.fetch_schema_codes(server=args.server, port=args.port)
        except Exception as exc:  # noqa: BLE001 — surface any transport failure
            print(
                f"tos audit attribute-catalog: schema fetch failed: {exc}",
                file=sys.stderr,
            )
            return 2

        observed = None
        if not args.all_unlisted:
            # 'Unlisted' means a code the fleet actually carries. Without this
            # the report drowns in other disciplines' vocabulary.
            domains = args.domains or ["geophysical", "meteorological", "hydrological"]
            observed = set()
            for dom in domains:
                try:
                    fleet = search_mod.fetch_fleet(client, domain=dom)
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"tos audit attribute-catalog: fleet fetch failed for "
                        f"domain {dom!r}: {exc}",
                        file=sys.stderr,
                    )
                    return 2
                for st in fleet:
                    for a in st.get("attributes") or []:
                        if a.get("code"):
                            observed.add(a["code"])

        try:
            report = aac_mod.audit_attribute_catalog(
                schema, catalog_path=args.catalog_path, observed_codes=observed
            )
        except FileNotFoundError as exc:
            print(f"tos audit attribute-catalog: {exc}", file=sys.stderr)
            return 2

        if args.json:
            print(
                _json.dumps(
                    {
                        "catalog_codes": report.catalog_codes,
                        "schema_codes": report.schema_codes,
                        "phantom": [
                            {
                                "scope": p.scope,
                                "code": p.code,
                                "label": p.label,
                                "gps_relevant": p.gps_relevant,
                                "severity": p.severity,
                                "write_reaching": p.write_reaching,
                                "same_label_as": p.same_label_as,
                                "wrong_scope": p.wrong_scope,
                                "defined_for": p.defined_for,
                            }
                            for p in report.phantom
                        ],
                        "unlisted": [
                            {
                                "code": u.code,
                                "label": u.label,
                                "entity_types": u.entity_types,
                            }
                            for u in report.unlisted
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            _print_attribute_catalog_report(report)
        return 1 if report.has_findings else 0

    if args.kind == "version-chains":
        from . import audit_version_chains as avc_mod

        if not args.name and not args.id_entity:
            print("tos audit version-chains: give a station", file=sys.stderr)
            return 2
        report = avc_mod.audit_station_version_chains(
            client, name=args.name, id_entity=args.id_entity
        )
        if args.json:
            print(
                _json.dumps(
                    {
                        "station": report.station,
                        "station_id": report.station_id,
                        "violations": report.violations,
                        "receivers": [
                            {
                                "id_entity": rx.id_entity,
                                "serial": rx.serial,
                                "model": rx.model,
                                "skipped": rx.skipped,
                                "divergences": [
                                    {
                                        "date_from": d.date_from,
                                        "date_to": d.date_to,
                                        "firmware": d.firmware,
                                        "software": d.software,
                                        "expected": d.expected,
                                        "reason": d.reason,
                                    }
                                    for d in rx.divergences
                                ],
                            }
                            for rx in report.receivers
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"VERSION CHAINS {report.station} (id_entity={report.station_id})")
            print(avc_mod.format_report(report))
        return 1 if report.violations else 0

    if args.kind == "missing-attributes":
        from . import audit_missing_attributes as ama_mod  # noqa: F401

        if getattr(args, "all", False):
            return _run_missing_attributes_fleet(
                client,
                args,
                predicate=(profile.admits_station if profile is not None else None),
            )

        si_path, si_note = _resolved_station_info_path(args)
        try:
            report = ama_mod.audit_station_missing_attributes(
                client,
                name=args.name,
                id_entity=args.id_entity,
                subtypes=args.subtypes,
                catalog_path=args.catalog,
                suppressions_path=args.suppressions,
                use_suppressions=not args.no_suppressions,
                include_closed=getattr(args, "history", False),
                station_info_path=si_path,
                station_info_note=si_note,
            )
        except (LookupError, ValueError, FileNotFoundError) as e:
            print(str(e), file=sys.stderr)
            return 2
        if report.suppressions_errors:
            print(
                f"warning: {len(report.suppressions_errors)} malformed line(s) "
                f"in {report.suppressions_path}:",
                file=sys.stderr,
            )
            for err in report.suppressions_errors:
                print(f"  line {err.line_no}: {err.message}", file=sys.stderr)
        if args.triage_path:
            # Triage files belong in the gps-tos-corrections repo. Without
            # resolve_triage_path a bare `--triage isak/x.txt` was written raw:
            # it landed in CWD, or failed outright when the station
            # subdirectory did not exist there.
            from .archive import resolve_triage_path

            audit_cmd = "tos audit " + " ".join(argv) if argv else "tos audit"
            triage_path = resolve_triage_path(args.triage_path)
            triage_path.parent.mkdir(parents=True, exist_ok=True)
            content = ama_mod.format_triage_file(
                report, audit_command=audit_cmd, apply_path=triage_path
            )
            triage_path.write_text(content, encoding="utf-8")
            print(
                f"wrote triage file: {triage_path} "
                f"({len(report.violations)} violation(s))",
                file=sys.stderr,
            )
            print(f"  apply with: tos audit apply {triage_path}", file=sys.stderr)
        if args.json:
            print(
                _json.dumps(
                    _missing_attributes_report_to_dict(report),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            _print_missing_attributes_report(report, verbose=args.verbose)
        return 1 if report.has_violations else 0

    if args.kind == "visit-coverage":
        from . import audit_visit_coverage as avc_mod

        try:
            report = avc_mod.audit_station_visit_coverage(
                client,
                name=args.name,
                id_entity=args.id_entity,
                since=args.since,
                coverage_window_days=args.coverage_window_days,
                suppressions_path=args.suppressions,
                use_suppressions=not args.no_suppressions,
            )
        except (LookupError, ValueError) as e:
            print(str(e), file=sys.stderr)
            return 2
        if report.suppressions_errors:
            print(
                f"warning: {len(report.suppressions_errors)} malformed line(s) "
                f"in {report.suppressions_path}:",
                file=sys.stderr,
            )
            for err in report.suppressions_errors:
                print(f"  line {err.line_no}: {err.message}", file=sys.stderr)
        if args.triage_path:
            audit_cmd = "tos audit " + " ".join(argv) if argv else "tos audit"
            content = avc_mod.format_triage_file(report, audit_command=audit_cmd)
            args.triage_path.write_text(content, encoding="utf-8")
            print(
                f"wrote triage file: {args.triage_path} "
                f"({len(report.violations)} violation(s))",
                file=sys.stderr,
            )
        if args.json:
            print(
                _json.dumps(
                    _visit_coverage_report_to_dict(report),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            _print_visit_coverage_report(report, verbose=args.verbose)
        return 1 if report.has_violations else 0

    if args.kind == "contact-dates":
        from . import audit_contact_dates as acd_mod

        try:
            report = acd_mod.audit_station_contact_dates(
                client,
                name=args.name,
                id_entity=args.id_entity,
                suppressions_path=args.suppressions,
                use_suppressions=not args.no_suppressions,
            )
        except (LookupError, ValueError) as e:
            print(str(e), file=sys.stderr)
            return 2
        if report.suppressions_errors:
            print(
                f"warning: {len(report.suppressions_errors)} malformed line(s) "
                f"in {report.suppressions_path}:",
                file=sys.stderr,
            )
            for err in report.suppressions_errors:
                print(f"  line {err.line_no}: {err.message}", file=sys.stderr)
        if args.triage_path:
            audit_cmd = "tos audit " + " ".join(argv) if argv else "tos audit"
            content = acd_mod.format_triage_file(report, audit_command=audit_cmd)
            args.triage_path.write_text(content, encoding="utf-8")
            print(
                f"wrote triage file: {args.triage_path} "
                f"({len(report.violations)} violation(s))",
                file=sys.stderr,
            )
        if args.json:
            print(
                _json.dumps(
                    _contact_dates_report_to_dict(report),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            _print_contact_dates_report(report, verbose=args.verbose)
        return 1 if report.has_violations else 0

    if args.kind == "verify-from-rinex":
        return _audit_verify_from_rinex_main(args, client)

    if args.kind == "rinex-timeline":
        return _audit_rinex_timeline_main(args)

    if args.kind == "reconstruct-from-archive":
        return _audit_reconstruct_main(args, client)

    if args.kind == "firmware-chain":
        return _audit_firmware_chain_main(args, client)

    if args.kind == "constellations":
        return _audit_constellations_main(args, client)

    p.error(f"unknown kind: {args.kind}")
    return 2


def _resolve_open_receiver(client, station, *, id_entity=None):
    """Resolve a station's open TOS gnss_receiver → a ``TosReceiver``, or None.

    Walks the station's open ``children_connections`` for the receiver child, then
    pulls its ``firmware_version`` attribute periods (for the delete-all rebuild)
    and open serial. Reuses :func:`devices.attribute_periods` / ``open_attribute``.
    """
    from . import audit_firmware_chain as fc_mod
    from . import devices as devices_mod
    from .audit_verify_from_rinex import _resolve_station_id

    sid = (
        _resolve_station_id(client, station, id_entity=id_entity)
        if id_entity is not None
        else _resolve_station_id(client, station)
    )
    if sid is None:
        return None
    hist = client.get_entity_history(sid)
    if not hist:
        return None
    for conn in hist.get("children_connections") or []:
        if conn.get("time_to") not in (None, ""):
            continue
        child_id = conn.get("id_entity_child")
        if not child_id:
            continue
        child = client.get_entity_history(int(child_id))
        if not child:
            continue
        if "receiver" not in str(child.get("code_entity_subtype") or ""):
            continue
        fw_rows = devices_mod.attribute_periods(child).get("firmware_version", [])
        serial = devices_mod.open_attribute(child, "serial_number")
        return fc_mod.TosReceiver(
            id_entity=int(child_id), serial=serial, fw_rows=fw_rows
        )
    return None


def _audit_firmware_chain_main(args, client) -> int:
    """Handle ``tos audit firmware-chain`` — firmware-history reconstruction.

    Exit 0 = an auto-appliable (non-commented) triage was produced; 1 = nothing to
    do / needs manual review (skip / single-ok / anomaly / truncation / TOS
    already multi-period → commented); 2 = could not resolve the TOS receiver or
    the archive root.
    """
    import json as _json
    from datetime import date as _date

    from . import archive as archive_mod
    from . import audit_firmware_chain as fc_mod
    from . import receiver_timeline as rt_mod

    _rx_id = getattr(args, "id_entity", None)
    tos_rx = (
        _resolve_open_receiver(client, args.station, id_entity=_rx_id)
        if _rx_id is not None
        else _resolve_open_receiver(client, args.station)
    )
    if tos_rx is None:
        print(
            f"firmware-chain: no open gnss_receiver in TOS for {args.station!r}",
            file=sys.stderr,
        )
        return 2

    try:
        root = archive_mod.cold_archive_prepath(override=args.archive_root)
    except FileNotFoundError as exc:
        print(f"firmware-chain: {exc}", file=sys.stderr)
        return 2

    timeline = rt_mod.build_receiver_timeline(args.station, root, rate=args.rate)
    result = fc_mod.build_firmware_chain(
        args.station, tos_rx, timeline=timeline, probe_value=args.probe_value
    )
    body = fc_mod.render_triage(result)

    if args.json:
        print(_json.dumps(result.to_json_dict(), ensure_ascii=False, indent=2))
    else:
        print(fc_mod.format_report(result))
        if result.action_lines:
            print()
            print("\n".join(body))

    if args.emit_triage and result.action_lines:
        base = args.triage_dir or archive_mod.tos_corrections_dir()
        sid = args.station.upper()
        stamp = _date.today().strftime("%Y%m%d")
        out_dir = Path(base) / sid.lower()
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{sid.lower()}_firmware_chain_{stamp}.txt"
        apply_hint = (
            f"# Apply: tos audit apply {sid.lower()}/{path.name} --apply --commit"
        )
        path.write_text("\n".join(body + [apply_hint]) + "\n")
        note = "  (COMMENTED — review before apply)" if result.commented else ""
        print(f"triage written: {path}{note}", file=sys.stderr)

    return 0 if result.is_actionable else 1


def _audit_arbitrate_main(client, serial: str, subtype: str, args) -> int:
    """Handle ``tos audit duplicate-serials --arbitrate --serial S``.

    READ-ONLY. Finds the entities sharing ``serial``, reads each entity's station
    archive to get the serial's real deployment periods, then classifies the group
    (rove / collision / junk / inconclusive) and recommends the fix. Exit 0 on a
    definite verdict (rove/collision/junk), 1 on inconclusive, 2 on setup error.
    """
    import json as _json

    from . import archive as archive_mod
    from . import audit_arbitrate as arb_mod
    from . import audit_rinex_timeline as rtl_mod
    from . import devices as dv
    from .audit_duplicate_serials import scan_fleet_devices
    from .history import (
        KNOWN_MISSING_FROM_CFG_PARENT_IDS,
        build_join_index,
        enumerate_known_parents,
    )

    target = serial.strip()
    if not args.json and sys.stderr.isatty():
        sys.stderr.write(
            "Walking joins + reading each station's archive "
            "(slow: fleet walk + per-station archive read)...\n"
        )
        sys.stderr.flush()

    try:
        root = archive_mod.cold_archive_prepath(override=args.archive_root)
    except FileNotFoundError as exc:
        print(f"arbitrate: {exc}", file=sys.stderr)
        return 2

    parents = list(
        enumerate_known_parents(
            client, extra_parent_ids=KNOWN_MISSING_FROM_CFG_PARENT_IDS
        )
    )
    pmeta = {p.id_entity: p for p in parents}
    index = build_join_index(client, parents=parents)

    rows = scan_fleet_devices(client, parents=parents, index=index)
    group = [
        r for r in rows if r.subtype == subtype and (r.serial or "").strip() == target
    ]

    marker_cache: dict = {}

    def _marker_of(pid: int):
        if pid not in marker_cache:
            ph = client.get_entity_history(pid) or {}
            vals = dv.attribute_periods(ph).get("marker", [])
            marker_cache[pid] = vals[-1].get("value") if vals else None
        return marker_cache[pid]

    archive_cache: dict = {}

    def _station_receiver_rows(marker: str):
        if marker not in archive_cache:
            rep = rtl_mod.run_rinex_timeline(marker, "receiver", root=root)
            archive_cache[marker] = rep.rows
        return archive_cache[marker]

    def _looks_like_station_marker(mk) -> bool:
        return bool(mk) and len(str(mk)) == 4 and str(mk).isalnum()

    legs = []
    for r in group:
        # station-parent joins from the fleet index (exclude warehouse/graveyard)
        station_pids: list = []
        for j in index.by_child.get(r.id_entity, []):
            pm = pmeta.get(j.id_entity_parent)
            if pm and pm.role == "station" and j.id_entity_parent not in station_pids:
                station_pids.append(j.id_entity_parent)
        # The fleet index misses INACTIVE/decommissioned station parents (they
        # aren't enumerated), so a leg deployed there would go unconfirmed. The
        # entity's own id_entity_parent is its real current parent regardless of
        # enumeration — include it when it resolves to a station marker.
        eh = client.get_entity_history(r.id_entity) or {}
        ip = eh.get("id_entity_parent")
        if ip and ip not in station_pids and _looks_like_station_marker(_marker_of(ip)):
            station_pids.append(ip)

        periods: list = []
        seen = None
        primary_marker = None
        for pid in station_pids:
            mk = _marker_of(pid)
            if not mk:
                continue
            primary_marker = primary_marker or mk
            for row in _station_receiver_rows(mk):
                if (row.get("rec_serial") or "").strip() == target:
                    periods.append((row["date_from"], row.get("last_seen")))
                elif seen is None:
                    seen = row.get("rec_serial")

        legs.append(
            arb_mod.ArbitrationLeg(
                entity_id=r.id_entity,
                tos_serial=r.serial or "",
                station=primary_marker,
                archive_periods=periods,
                archive_serial_seen=(None if periods else seen),
            )
        )

    verdict = arb_mod.classify_arbitration(target, legs)
    if args.json:
        print(_json.dumps(verdict.to_json_dict(), ensure_ascii=False, indent=2))
    else:
        print(arb_mod.format_report(verdict))
    return 0 if verdict.verdict != arb_mod.INCONCLUSIVE else 1


def _audit_rinex_timeline_main(args) -> int:
    """Handle ``tos audit rinex-timeline`` — empirical archive-header timeline.

    Read-only, no TOS. Resolves the archive root like verify-from-rinex and
    prints the segmented receiver / firmware / antenna history. Exit 0 when
    segments were found, 1 when the archive yields nothing (so callers can tell
    "no data" from a populated timeline), 2 on a bad field (argparse-guarded).
    """
    import json as _json

    from . import audit_rinex_timeline as rtl_mod

    try:
        report = rtl_mod.run_rinex_timeline(
            args.station,
            args.field,
            root=args.archive_root,
            rate=args.rate,
        )
    except FileNotFoundError as exc:
        print(f"rinex-timeline: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(_json.dumps(report.to_json_dict(), ensure_ascii=False, indent=2))
    else:
        print(rtl_mod.format_report(report))

    return 0 if report.rows else 1


def _audit_constellations_main(args, client) -> int:
    """Handle ``tos audit constellations`` — data-vs-TOS constellation cross-check.

    Reads the archived RINEX constellation set for the station's current receiver
    and compares it to the open TOS toggles. Exit 0 clean, 1 when there are
    findings (set-true or review), 2 on lookup failure.
    """
    import json as _json

    from .audit_constellations import audit_station_constellations, format_triage

    if getattr(args, "history", False):
        return _audit_constellations_history_main(args, client)

    try:
        report = audit_station_constellations(
            client,
            name=args.name,
            id_entity=getattr(args, "id_entity", None),
            archive_root=args.archive_root,
        )
    except LookupError as exc:
        print(f"constellations: {exc}", file=sys.stderr)
        return 2

    if args.json:
        payload = {
            "station_id": report.station_id,
            "station_name": report.station_name,
            "receiver_id": report.receiver_id,
            "receiver_serial": report.receiver_serial,
            "receiver_install": report.receiver_install,
            "rinex_version": report.reading.version if report.reading else None,
            "reliable": report.reading.reliable if report.reading else None,
            "observed": sorted(report.reading.systems) if report.reading else [],
            "note": report.note,
            "findings": [
                {
                    "code": f.code,
                    "observed": f.observed,
                    "tos_value": f.tos_value,
                    "action": f.action,
                }
                for f in report.findings
            ],
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
        return 1 if report.has_findings else 0

    name = report.station_name or "?"
    if report.note and not report.reading:
        print(f"⚠ Station {name!r} (id={report.station_id}) — {report.note}")
        return 1 if report.has_findings else 0

    reading = report.reading
    assert reading is not None
    rel = "R3 reliable" if reading.reliable else f"R{reading.version} — UNDER-REPORTS"
    # Name the authority. An SBF decode yields a RINEX-3 reading, so without
    # this the line claims "archive RINEX 3.04" for a set the archived header
    # never contained — the raw was decoded because the header could not answer.
    src_label = (
        "raw SBF decode"
        if getattr(reading, "origin", "") == "sbf_decode"
        else "archive RINEX"
    )
    marker = "✗" if report.has_findings else "✓"
    status = "FINDINGS" if report.has_findings else "CLEAN"
    print(f"{marker} Station {name!r} (id={report.station_id}) — {status}")
    print(
        f"  receiver {report.receiver_serial} (id={report.receiver_id}), "
        f"install {report.receiver_install}"
    )
    print(
        f"  {src_label} {reading.version} [{rel}] records: "
        f"{', '.join(sorted(reading.systems)) or '(none)'}"
    )
    # ONE file was read. The set is what that day recorded — it does NOT
    # establish when each system started, yet the emitted periods run from the
    # receiver's INSTALL date, which is an assumption this reading cannot
    # support. Measured on VMEY: the single-file reading says BDS+GAL+GLO+GPS
    # and the ACTIONs proposed all four from 2017-07-11, but --history segments
    # the same archive as GAL@2023-01-20 and BDS@2024-02-16 — backdating two
    # systems by 5.5 and 6.5 years. GAL first appears nine days after the
    # 2023-01-11 antenna/box replacement, so the archive and the visit log
    # corroborate each other.
    print(
        "  ⚠ single-file reading: this is the most recent day only. It shows "
        "WHICH systems are on, not SINCE WHEN — the periods below start at the "
        "receiver's install date by assumption."
    )
    print(
        f"    Confirm the start dates before applying:  "
        f"tos audit constellations {args.name} --history"
    )
    if report.set_true:
        print("  data records systems TOS does not have set 'true':")
        for f in report.set_true:
            print(f"    · {f.code:5s} observed, TOS={f.tos_value!r} → set true")
    if report.reviews:
        print("  TOS claims systems the (reliable) archive does not record:")
        for f in report.reviews:
            print(f"    · {f.code:5s} TOS={f.tos_value!r}, not observed → review")
    if not report.has_findings:
        print("  TOS toggles agree with the archive.")
    if args.triage and report.set_true:
        print()
        print("\n".join(format_triage(report)))
    return 1 if report.has_findings else 0


def _audit_constellations_history_main(args, client) -> int:
    """Handle ``tos audit constellations --history`` — per-period reconstruction.

    Reconstructs the satellite systems for every receiver device period from the
    archive (first/last + binary search) and flags systems TOS omits. Exit 0
    clean, 1 when there are per-period gaps, 2 on lookup failure.
    """
    import json as _json

    from .audit_constellations import (
        audit_station_constellations_history,
        format_history_triage,
    )

    kwargs = {}
    if getattr(args, "min_segment_days", None) is not None:
        kwargs["min_segment_days"] = args.min_segment_days
    try:
        report = audit_station_constellations_history(
            client,
            name=args.name,
            id_entity=getattr(args, "id_entity", None),
            archive_root=args.archive_root,
            **kwargs,
        )
    except LookupError as exc:
        print(f"constellations: {exc}", file=sys.stderr)
        return 2

    if args.json:
        payload = {
            "station_id": report.station_id,
            "station_name": report.station_name,
            "marker": report.marker,
            "note": report.note,
            "periods": [
                {
                    "device_id": p.device_id,
                    "model": p.model,
                    "serial": p.serial,
                    "date_from": p.date_from.isoformat() if p.date_from else None,
                    "date_to": p.date_to.isoformat() if p.date_to else None,
                    "reliable": p.reliable,
                    "n_files": p.n_files,
                    "systems": {
                        c: d.isoformat() for c, d in sorted(p.first_seen.items())
                    },
                    "missing": [
                        {"code": c, "date_from": d.isoformat()} for c, d in p.missing
                    ],
                    "note": p.note,
                }
                for p in report.periods
            ],
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
        return 1 if report.has_actions else 0

    name = report.station_name or "?"
    if not report.periods:
        print(f"⚠ Station {name!r} (id={report.station_id}) — no receiver periods")
        return 0
    mark = "✗" if report.has_actions else "✓"
    status = "FINDINGS" if report.has_actions else "CLEAN"
    print(f"{mark} Station {name!r} (id={report.station_id}) — {status}")
    for p in report.periods:
        end = p.date_to.isoformat() if p.date_to else "open"
        rel = "R3" if p.reliable else "R2/confirm"
        systems = ", ".join(f"{c}@{d}" for c, d in sorted(p.first_seen.items())) or (
            p.note or "(no data)"
        )
        print(
            f"  {p.model} {p.serial} [{p.date_from} → {end}] "
            f"({p.n_files} files, {rel}): {systems}"
        )
        for code, cdate in p.missing:
            print(f"    · {code:5s} recorded from {cdate}, TOS omits → add")
        for code, tos_from, seen in p.contradicted:
            print(
                f"    ✗ {code:5s} TOS says {tos_from}, archive records it from "
                f"{seen} → re-date"
            )

    triage_lines = format_history_triage(report)  # stdout copy; no path known yet
    if getattr(args, "triage_path", None):
        # Triage files belong in the gps-tos-corrections repo, not wherever the
        # operator happened to be standing. `resolve_triage_path` keeps an
        # absolute path as-is and sends a bare relative name to the corrections
        # repo ([paths] tos_corrections_repo / $TOS_TRIAGE_DIR /
        # ~/git/gps-tos-corrections) — this call site previously wrote the raw
        # argument, so `--triage-path isak.txt` silently landed in CWD.
        from .archive import resolve_triage_path

        audit_cmd = "tos audit constellations " + args.name + " --history"
        triage_path = resolve_triage_path(args.triage_path)
        # Re-render with the resolved path so the file carries its own literal
        # `tos audit apply` command — the operator uncomments the ACTIONs they
        # trust and copy-pastes the next step instead of reconstructing it.
        content = (
            f"# {audit_cmd}\n"
            + "\n".join(format_history_triage(report, apply_path=triage_path))
            + "\n"
        )
        triage_path.parent.mkdir(parents=True, exist_ok=True)
        triage_path.write_text(content, encoding="utf-8")
        n_actions = sum(len(p.missing) + len(p.contradicted) for p in report.periods)
        print(
            f"wrote triage file: {triage_path} ({n_actions} action(s), commented)",
            file=sys.stderr,
        )
    elif args.triage and report.has_actions:
        # Bare --triage: print for eyeballing AND persist to the corrections
        # repo under the standard data/triage/<stn>/ layout, so a reviewed
        # sweep is committable rather than living only in a terminal scrollback.
        print()
        print("\n".join(triage_lines))
        from .archive import tos_corrections_dir
        from .station_triage import default_triage_path

        audit_cmd = "tos audit constellations " + args.name + " --history"
        # Repo convention is <repo>/<sta>/<sta>_<topic>_<YYYYMMDD>.txt — 107
        # files follow it (incl. nyla/nyla_constellations_20260710.txt), against
        # 8 under the data/triage/ layout default_triage_path() builds. So reuse
        # only its date-stamped FILENAME and place the file at <repo>/<sta>/,
        # exactly as fleet_ops does for the fleet sweep.
        canonical = default_triage_path(args.name)
        out_path = (
            tos_corrections_dir()
            / args.name.lower()
            / canonical.name.replace("_audit_", "_constellations_")
        )
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                f"# {audit_cmd}\n"
                + "\n".join(format_history_triage(report, apply_path=out_path))
                + "\n",
                encoding="utf-8",
            )
            print(f"\nalso wrote: {out_path}", file=sys.stderr)
            print(f"  apply with: tos audit apply {out_path}", file=sys.stderr)
        except OSError as exc:
            # Never fail a read-only audit because the repo is absent/read-only.
            print(f"\n(could not write triage file: {exc})", file=sys.stderr)
    return 1 if report.has_actions else 0


# ---------------------------------------------------------------------------
# Action-file parser + runner (operator-edited triage workflow)
# ---------------------------------------------------------------------------


@dataclass
class ParsedAction:
    """One action parsed from a triage file."""

    line_no: int
    id_entity: int
    verb: str
    args: List[str]
    raw: str


@dataclass
class ParseError:
    """One error encountered while parsing an action file."""

    line_no: int
    message: str
    raw: str


_SUPPORTED_VERBS = (
    "add-attribute",
    "add-attribute-period",
    "add-visit",
    "assign-contact",
    "change-subtype",
    "create-join",
    "decommission",
    "defer",
    "delete-attribute-value",
    "delete-contact-relationship",
    "delete-join",
    "fill-gap",
    "move",
    "patch-attribute-date",
    "patch-attribute-date-to",
    "patch-attribute-value",
    "patch-contact-relationship",
    "patch-join-date",
)


def _parse_action_file(text: str) -> tuple[List[ParsedAction], List[ParseError]]:
    """Parse a triage action file into (actions, errors).

    Format: one ACTION per line. Comments (``#`` to end-of-line) and blank
    lines are ignored. Each non-blank line must match::

        ACTION <id_entity> <verb> [args...]

    Token splitting uses :func:`shlex.split` so values containing spaces
    can be quoted (e.g. ``add-attribute subtype 'GPS stöð' 2010-01-01``).
    For verbs that take bare tokens (patch-attribute-date, change-subtype,
    …), shlex.split behaves identically to ``str.split()``.

    Returns both lists so the runner can report every malformed line at
    once instead of bailing on the first error.
    """
    import shlex

    actions: List[ParsedAction] = []
    errors: List[ParseError] = []
    for i, line in enumerate(text.splitlines(), 1):
        raw = line
        # Strip comments and surrounding whitespace.
        if "#" in line:
            line = line.split("#", 1)[0]
        line = line.strip()
        if not line:
            continue
        try:
            tokens = shlex.split(line)
        except ValueError as exc:
            errors.append(
                ParseError(
                    line_no=i,
                    message=f"malformed quoting: {exc}",
                    raw=raw,
                )
            )
            continue
        if tokens[0] != "ACTION":
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        f"expected line to start with 'ACTION' (got {tokens[0]!r})"
                    ),
                    raw=raw,
                )
            )
            continue
        if len(tokens) < 3:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "ACTION line needs at least: ACTION <id> <verb> "
                        f"(got {len(tokens)} tokens)"
                    ),
                    raw=raw,
                )
            )
            continue
        try:
            id_entity = int(tokens[1])
        except ValueError:
            errors.append(
                ParseError(
                    line_no=i,
                    message=f"id_entity must be int, got {tokens[1]!r}",
                    raw=raw,
                )
            )
            continue
        verb = tokens[2]
        if verb not in _SUPPORTED_VERBS:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        f"unknown verb {verb!r}; supported: "
                        f"{', '.join(_SUPPORTED_VERBS)}"
                    ),
                    raw=raw,
                )
            )
            continue
        if verb == "change-subtype" and len(tokens) != 4:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "change-subtype requires exactly one argument: "
                        "the new subtype code"
                    ),
                    raw=raw,
                )
            )
            continue
        if verb == "defer" and len(tokens) != 3:
            errors.append(
                ParseError(
                    line_no=i,
                    message="defer takes no arguments",
                    raw=raw,
                )
            )
            continue
        if verb == "decommission" and len(tokens) != 4:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "decommission requires exactly one argument: the "
                        "retirement date (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS)"
                    ),
                    raw=raw,
                )
            )
            continue
        if verb == "move" and len(tokens) != 5:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "move requires exactly two arguments: <to_parent_id> <date>"
                    ),
                    raw=raw,
                )
            )
            continue
        if verb == "fill-gap" and len(tokens) != 6:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "fill-gap requires exactly three arguments: "
                        "<parent_id> <date_from> <date_to>"
                    ),
                    raw=raw,
                )
            )
            continue
        if verb == "patch-attribute-date" and len(tokens) != 6:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "patch-attribute-date requires exactly three "
                        "arguments: <code> <old_date_from> <new_date_from>"
                    ),
                    raw=raw,
                )
            )
            continue
        if verb == "add-attribute" and len(tokens) != 6:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "add-attribute requires exactly three arguments: "
                        "<code> <value> <date_from> "
                        "(quote the value if it contains spaces, e.g. "
                        "'GPS stöð')"
                    ),
                    raw=raw,
                )
            )
            continue
        if verb == "add-attribute-period" and len(tokens) != 7:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "add-attribute-period requires exactly four arguments: "
                        "<code> <value> <date_from> <date_to|open> "
                        "(quote the value if it contains spaces)"
                    ),
                    raw=raw,
                )
            )
            continue
        if verb == "patch-attribute-value" and len(tokens) != 6:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "patch-attribute-value requires exactly three "
                        "arguments: <code> <date_from_match> <new_value> "
                        "(quote the value if it contains spaces)"
                    ),
                    raw=raw,
                )
            )
            continue
        if verb == "patch-attribute-date-to" and len(tokens) != 6:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "patch-attribute-date-to requires exactly three "
                        "arguments: <code> <date_from_match> <new_date_to|open>"
                    ),
                    raw=raw,
                )
            )
            continue
        if verb == "patch-join-date" and len(tokens) != 6:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "patch-join-date requires exactly three arguments: "
                        "<id_connection> <field> <new_date> "
                        "(field is time_from or time_to)"
                    ),
                    raw=raw,
                )
            )
            continue
        # create-join accepts either 2 args (open join) or 3 args
        # (closed historical join). Token count: ACTION <id> <verb>
        # <parent_id> <date_from> [<date_to>] → 5 or 6 tokens.
        if verb == "create-join" and len(tokens) not in (5, 6):
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "create-join requires 2 or 3 arguments: "
                        "<parent_id> <date_from> [<date_to>] "
                        "(omit date_to for an open join; provide it for "
                        "a closed historical join — alt to fill-gap)"
                    ),
                    raw=raw,
                )
            )
            continue
        # delete-join takes exactly one arg (the connection id to drop).
        # Token count: ACTION <id> delete-join <id_connection> → 4 tokens.
        if verb == "delete-join" and len(tokens) != 4:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "delete-join requires exactly one argument: "
                        "<id_connection> (the join row to permanently "
                        "remove). Use only on known-bad rows — see verb "
                        "docstring."
                    ),
                    raw=raw,
                )
            )
            continue
        # delete-attribute-value: 4 tokens (ACTION <id> verb <id_av>).
        if verb == "delete-attribute-value" and len(tokens) != 4:
            errors.append(
                ParseError(
                    line_no=i,
                    message=(
                        "delete-attribute-value requires exactly one "
                        "argument: <id_attribute_value> (the row to "
                        "permanently remove). Destructive — use only "
                        "on known-bad rows (wrong-scope id_attribute "
                        "FKs, duplicates, orphans)."
                    ),
                    raw=raw,
                )
            )
            continue
        actions.append(
            ParsedAction(
                line_no=i,
                id_entity=id_entity,
                verb=verb,
                args=tokens[3:],
                raw=raw,
            )
        )
    return actions, errors


@dataclass
class ActionResult:
    """Outcome of one action execution."""

    action: ParsedAction
    status: str  # "ok" | "deferred" | "failed"
    detail: str


_DATE_TOKEN_NOW = "now"
_DATE_TOKEN_START = "start"


def _resolve_date_token(
    raw: str, id_entity: int, writer
) -> tuple[Optional[str], Optional[str]]:
    """Resolve `now` / `start` date tokens to ``YYYY-MM-DD``.

    Lets triage files reference dates symbolically — useful when the
    same date_from would be hand-copied across many ACTIONs (the
    station's earliest_known), or when the operator wants to stamp
    "today" without typing the calendar date.

    Returns ``(resolved_date, error)``. Exactly one is non-None:

    * On success: ``(yyyy-mm-dd, None)``.
    * On token-unresolvable: ``(None, "<reason>")`` so the caller
      returns a `failed` ActionResult with the message.
    * Strings that are NOT `now` / `start` pass through unchanged
      (``(raw, None)``) — non-token paths are unaffected.

    Token semantics
    ---------------
    * ``now`` — today's date in UTC. Always unambiguous.
    * ``start`` — the entity's ``earliest_known`` anchor (per the
      missing-attributes / attribute-dates audit convention): earliest
      non-2014-10-17 open attribute date_from, falling back to the
      open parent-join's time_from. Errors if neither resolves.
      Evaluated once per entity per apply run (cached on the writer)
      so the same `start` token resolves to the same value across
      multiple ACTIONs in one file, even when later ACTIONs mutate
      the underlying entity state.

    See also: memory ``project_layer6_followup_date_shortcuts``,
    ``project_2014_10_17_metadata_cleanup_artifacts``.
    """
    if raw == _DATE_TOKEN_NOW:
        import datetime as _dt

        return (
            _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d"),
            None,
        )

    if raw == _DATE_TOKEN_START:
        if writer is None:
            return (None, "'start' token requires a live writer for entity lookup")
        try:
            resolved = writer._get_earliest_known(id_entity)
        except Exception as exc:  # noqa: BLE001
            return (None, f"'start' token lookup failed: {exc}")
        if resolved is None:
            return (
                None,
                (
                    f"'start' token can't resolve for id_entity={id_entity} — "
                    "entity has no non-cleanup-artifact open attribute "
                    "date_from and no open parent join time_from"
                ),
            )
        return (resolved, None)

    return (raw, None)


def _dispatch_decommission(
    writer, action: ParsedAction, *, open_joins_by_device: "Dict[int, Any]"
) -> ActionResult:
    """Retire a device — close its open join (if any) + transition status.

    Two writes per device:

    1. **Close the open join** with ``time_to=<retirement_date>`` via
       :func:`devices.close_join`. Skipped (with a noted "no open join
       — skip close" in the detail) when the device has no open join —
       that's a legitimate state for a device already lifted out of
       TOS.
    2. **Transition the ``status`` attribute** from its open value (most
       commonly ``virkt``) to ``óvirkt`` via
       :func:`devices.transition_attribute`. History-preserving.

    A partial failure (e.g. join closed OK, status PATCH 400s) still
    returns ``failed`` so the operator notices, but the closed-join
    side will already have happened on the server. The detail string
    enumerates both write outcomes so the operator can see exactly
    what state TOS is in.

    The :func:`devices.decommission_device` composite does the same
    workflow plus an internal history fetch and "close all open
    joins" loop; the apply path uses the pre-computed
    ``open_joins_by_device`` cache from
    :func:`_build_open_joins_lookup` to avoid a redundant GET, and
    fleet survey shows zero devices with multiple open parent joins
    so the "close all" semantics is moot in practice. Both paths now
    invoke the same :func:`devices.close_join` /
    :func:`devices.transition_attribute` sub-primitives.
    """
    from . import devices

    retirement_date_raw = action.args[0]

    # Resolve `now` / `start` tokens.
    resolved, err = _resolve_date_token(retirement_date_raw, action.id_entity, writer)
    if err is not None:
        return ActionResult(
            action=action, status="failed", detail=f"decommission: {err}"
        )
    retirement_date = resolved or retirement_date_raw

    open_join = open_joins_by_device.get(action.id_entity)

    join_detail = "no open join — skip close"
    if open_join is not None:
        try:
            devices.close_join(
                writer,
                id_connection=open_join.id_entity_connection,
                date_to=retirement_date,
            )
            join_detail = (
                f"PATCH /join/{open_join.id_entity_connection} "
                f"time_to={retirement_date} (parent={open_join.id_entity_parent})"
            )
        except Exception as exc:  # noqa: BLE001
            return ActionResult(
                action=action,
                status="failed",
                detail=f"patch_entity_connection raised: {exc}",
            )

    try:
        status_resp = devices.transition_attribute(
            writer,
            device_id=action.id_entity,
            code="status",
            new_value="óvirkt",
            date=retirement_date,
        )
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"join: {join_detail}; status transition raised: {exc}",
        )

    closed_part = (
        "closed prior status period"
        if status_resp.get("closed") is not None
        else "no prior status — opened first óvirkt period"
    )
    return ActionResult(
        action=action,
        status="ok",
        detail=f"join: {join_detail}; status: {closed_part} + óvirkt from {retirement_date}",
    )


def _dispatch_move(
    writer, action: ParsedAction, *, open_joins_by_device: "Dict[int, Any]"
) -> ActionResult:
    """Relocate a device — close its open join and open a new one on the same date.

    Unlike :func:`_dispatch_decommission`, a missing open join is a
    hard failure here: there's nothing to close, so the move is
    ill-defined. Don't silently POST the new join on its own — the
    operator's input file is wrong.

    The dispatcher invokes ``close_join`` + ``open_join`` directly
    (rather than the bundled :func:`devices.move_device` composite)
    so a second-step failure surfaces the first step's success in
    the detail string. That lets the operator see exactly what state
    TOS is in if the new join POST fails: the old parent is closed,
    the device is parent-less, and the new join needs manual
    creation.
    """
    from . import devices

    to_parent_token, date = action.args[0], action.args[1]
    try:
        to_parent_id = int(to_parent_token)
    except ValueError:
        return ActionResult(
            action=action,
            status="failed",
            detail=(f"move requires integer to_parent_id, got {to_parent_token!r}"),
        )

    # Resolve `now` / `start` tokens.
    resolved, err = _resolve_date_token(date, action.id_entity, writer)
    if err is not None:
        return ActionResult(action=action, status="failed", detail=f"move: {err}")
    date = resolved or date

    open_join = open_joins_by_device.get(action.id_entity)
    if open_join is None:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"cannot move device {action.id_entity}: no open parent join to close"
            ),
        )

    try:
        devices.close_join(
            writer, id_connection=open_join.id_entity_connection, date_to=date
        )
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"close_join raised: {exc}",
        )

    close_detail = (
        f"PATCH /join/{open_join.id_entity_connection} "
        f"time_to={date} (was parent={open_join.id_entity_parent})"
    )

    try:
        devices.open_join(
            writer,
            parent_id=to_parent_id,
            child_id=action.id_entity,
            date_from=date,
        )
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"close: {close_detail}; open_join raised: {exc} — "
                "device is parent-less, manual cleanup needed"
            ),
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"close: {close_detail}; "
            f"open: POST /join parent={to_parent_id} date_from={date}"
        ),
    )


def _dispatch_create_join(writer, action: ParsedAction) -> ActionResult:
    """Open a fresh parent→child join (or backfill a closed one).

    Action shapes:
      * ``ACTION <child_id> create-join <parent_id> <date_from>`` — open
        join (``time_to=None``). Use when the device needs to land at a
        new parent and there's no existing open join to ``move`` from
        (e.g. after manually closing the prior join, or for devices
        that come out of nowhere mid-reconstruction).
      * ``ACTION <child_id> create-join <parent_id> <date_from>
        <date_to>`` — closed historical join. Functionally equivalent
        to ``fill-gap`` but with consistent verb naming; prefer
        ``fill-gap`` when you specifically mean "backfill a gap".

    Pure single-write verb — no prerequisite reads, no open-joins
    cache. Dispatcher-safe and order-independent within an apply run.
    Dates pass through ``writer.create_entity_connection`` which
    normalises them via ``_tos_date`` (TOS rejects bare YYYY-MM-DD
    on the /joins endpoint).
    """
    parent_token = action.args[0]
    date_from = action.args[1]
    date_to = action.args[2] if len(action.args) >= 3 else None

    try:
        parent_id = int(parent_token)
    except ValueError:
        return ActionResult(
            action=action,
            status="failed",
            detail=(f"create-join requires integer parent_id, got {parent_token!r}"),
        )

    # Resolve `now` / `start` tokens on both date arguments.
    resolved, err = _resolve_date_token(date_from, action.id_entity, writer)
    if err is not None:
        return ActionResult(
            action=action, status="failed", detail=f"create-join: {err}"
        )
    date_from = resolved or date_from

    if date_to is not None:
        resolved, err = _resolve_date_token(date_to, action.id_entity, writer)
        if err is not None:
            return ActionResult(
                action=action, status="failed", detail=f"create-join: {err}"
            )
        date_to = resolved or date_to

    try:
        response = writer.create_entity_connection(
            id_parent=parent_id,
            id_child=action.id_entity,
            time_from=date_from,
            time_to=date_to,
        )
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"create_entity_connection raised: {exc}",
        )

    end = date_to if date_to is not None else "open"
    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"POST /joins parent={parent_id} child={action.id_entity} "
            f"{date_from} → {end} — {response!r}"
        ),
    )


def _dispatch_fill_gap(writer, action: ParsedAction) -> ActionResult:
    """Backfill a closed historical join for a known window.

    Pure single-write verb — no prerequisite reads. The action shape
    is ``ACTION <child_id> fill-gap <parent_id> <date_from>
    <date_to>``. Surfaces the writer's response or exception verbatim
    in the detail string.
    """
    from . import devices

    parent_token, date_from, date_to = action.args[0], action.args[1], action.args[2]
    try:
        parent_id = int(parent_token)
    except ValueError:
        return ActionResult(
            action=action,
            status="failed",
            detail=f"fill-gap requires integer parent_id, got {parent_token!r}",
        )

    # Resolve `now` / `start` tokens on both date arguments.
    for label, raw in (("date_from", date_from), ("date_to", date_to)):
        resolved, err = _resolve_date_token(raw, action.id_entity, writer)
        if err is not None:
            return ActionResult(
                action=action,
                status="failed",
                detail=f"fill-gap ({label}): {err}",
            )
        if label == "date_from":
            date_from = resolved or date_from
        else:
            date_to = resolved or date_to

    try:
        devices.fill_join_gap(
            writer,
            parent_id=parent_id,
            child_id=action.id_entity,
            date_from=date_from,
            date_to=date_to,
        )
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"fill_join_gap raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"POST /join parent={parent_id} child={action.id_entity} "
            f"{date_from} → {date_to}"
        ),
    )


def _parse_attribute_period_time(raw: str) -> datetime:
    """Parse audit-apply boundaries without losing precision or timezone meaning.

    TOS stores naive whole seconds. Bare dates mean midnight for writes and
    equality, but remain day-wide PATCH selectors. Accept the native space
    separator too; callers canonicalise it to ``T`` in outgoing timestamps.
    Offsets, Z, fractional/truncated times and invalid calendars are refused,
    rather than relying on the low-level writer's permissive normalisation.
    """
    import re

    if not isinstance(raw, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9]{2}:[0-9]{2}:[0-9]{2})?", raw
    ):
        raise ValueError(
            f"expected YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS "
            f"without timezone or fractional seconds (got {raw!r})"
        )
    return datetime.fromisoformat(raw)


def _match_attribute_periods(attrs, anchor: str):
    """Select an exact instant, or all same-day rows for a bare-date anchor."""
    instant = _parse_attribute_period_time(anchor)
    matches = []
    for attr in attrs:
        raw = attr.get("date_from")
        if not raw:
            continue
        start = _parse_attribute_period_time(raw)
        if start == instant or (len(anchor) == 10 and start.date() == instant.date()):
            matches.append(attr)
    return matches


def _dispatch_patch_attribute_date(writer, action: ParsedAction) -> ActionResult:
    """Re-date an existing TOS attribute period in-place.

    Action shape: ``ACTION <id_entity> patch-attribute-date <code>
    <old_date_from> <new_date_from>``. Looks up the attribute period
    via fresh writer.get_attribute_values (so we never operate on a
    stale id_attribute_value), then PATCHes ``date_from``.

    Match rule
    ----------
    A bare-date anchor selects all rows on that calendar day; a full
    second-precision timestamp selects only that instant (T/space equivalent).
    Ambiguous anchors refuse rather than picking an arbitrary row.

    Failure modes
    -------------
    * **Zero matches** — the audit's old_date_from doesn't appear on
      the device. Returns ``failed``; the operator should re-audit
      and regenerate the triage file.
    * **Multiple matches** — two or more periods for the same code
      share the same date-only ``date_from``. Refuse to PATCH rather
      than pick arbitrarily (silent corruption is the failure mode
      we're guarding against). Operator must disambiguate manually.
    * **Period has no ``id_attribute_value``** — partial TOS payload.
      Returns ``failed``; rerun against a fresh history.
    """
    code = action.args[0]
    old_date_raw = action.args[1]
    new_date_raw = action.args[2]

    # Resolve `now` / `start` on the NEW date argument. (The OLD date
    # is a match-anchor against existing TOS data; it makes no sense to
    # symbolise it, so we leave it literal.)
    resolved_new, err = _resolve_date_token(new_date_raw, action.id_entity, writer)
    if err is not None:
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch-attribute-date: {err}",
        )
    new_date_raw = resolved_new or new_date_raw

    try:
        _parse_attribute_period_time(old_date_raw)
        new_instant = _parse_attribute_period_time(new_date_raw)
    except ValueError as exc:
        return ActionResult(
            action=action, status="failed", detail=f"patch-attribute-date: {exc}"
        )
    old_date = old_date_raw.replace(" ", "T")
    new_date = new_date_raw.replace(" ", "T")

    try:
        attrs = writer.get_attribute_values(action.id_entity, code)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"get_attribute_values raised: {exc}",
        )

    try:
        matches = _match_attribute_periods(attrs, old_date)
    except ValueError as exc:
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch-attribute-date: invalid existing period: {exc}",
        )

    if not matches:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-date: no period found for "
                f"id_entity={action.id_entity} code={code!r} "
                f"date_from={old_date} (re-audit and regenerate triage)"
            ),
        )
    if len(matches) > 1:
        ids = ", ".join(str(a.get("id_attribute_value")) for a in matches)
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-date: {len(matches)} periods match "
                f"id_entity={action.id_entity} code={code!r} "
                f"date_from={old_date} (id_attribute_value: {ids}); "
                "refusing to PATCH ambiguously — disambiguate manually"
            ),
        )

    target = matches[0]
    try:
        end = target.get("date_to")
        if end is not None and new_instant >= _parse_attribute_period_time(end):
            return ActionResult(
                action=action,
                status="failed",
                detail="patch-attribute-date: new date_from must be before date_to",
            )
        if new_instant == _parse_attribute_period_time(target["date_from"]):
            return ActionResult(
                action=action,
                status="ok",
                detail="already present: date_from unchanged (no-op)",
            )
    except ValueError as exc:
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch-attribute-date: invalid existing period: {exc}",
        )
    id_av_raw = target.get("id_attribute_value")
    if id_av_raw is None:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "patch-attribute-date: matching period has no "
                "id_attribute_value (partial payload); rerun later"
            ),
        )

    try:
        id_av = int(id_av_raw)
    except (TypeError, ValueError):
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-date: id_attribute_value={id_av_raw!r} "
                "is not an integer (unexpected TOS payload shape)"
            ),
        )

    try:
        response = writer.patch_attribute_value(id_av, date_from=new_date)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch_attribute_value raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"PATCH /attribute_value/{id_av} "
            f"date_from {old_date} → {new_date} "
            f"(code={code!r}) — {response!r}"
        ),
    )


def _dispatch_patch_attribute_date_to(writer, action: ParsedAction) -> ActionResult:
    """Re-date an attribute period's ``date_to`` in-place (to a real date).

    Action shape: ``ACTION <id_entity> patch-attribute-date-to <code>
    <date_from_match> <new_date_to>``. Matches the period by ``code`` +
    ``date_from`` (day-wide for bare dates, instant-exact for timestamps;
    same 0/>1-match refusal as
    :func:`_dispatch_patch_attribute_date`), then PATCHes ``date_to``.

    ``open`` is REFUSED: the TOS backend ignores a null ``date_to`` on PATCH, so
    a period cannot be re-opened in place (confirmed live 2026-07-10 — the PATCH
    returns 2xx but the date is unchanged). Re-open by DELETE + re-add instead.
    """
    code = action.args[0]
    match_date = action.args[1]
    new_to_raw = action.args[2]

    if new_to_raw.strip().lower() == "open":
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "patch-attribute-date-to <code> <date_from> open is NOT "
                "supported — the TOS backend ignores a null date_to on PATCH "
                "(cannot clear it in place). Re-open with: "
                "'delete-attribute-value <id_attribute_value>' then "
                "'add-attribute-period <code> <value> <date_from> open'."
            ),
        )

    resolved, err = _resolve_date_token(new_to_raw, action.id_entity, writer)
    if err is not None:
        return ActionResult(
            action=action, status="failed", detail=f"patch-attribute-date-to: {err}"
        )
    new_to = (resolved or new_to_raw).replace(" ", "T")
    try:
        _parse_attribute_period_time(match_date)
        new_instant = _parse_attribute_period_time(new_to)
    except ValueError as exc:
        return ActionResult(
            action=action, status="failed", detail=f"patch-attribute-date-to: {exc}"
        )

    try:
        attrs = writer.get_attribute_values(action.id_entity, code)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action, status="failed", detail=f"get_attribute_values raised: {exc}"
        )

    try:
        matches = _match_attribute_periods(attrs, match_date)
    except ValueError as exc:
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch-attribute-date-to: invalid existing period: {exc}",
        )
    if not matches:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-date-to: no period for id_entity="
                f"{action.id_entity} code={code!r} date_from={match_date} "
                "(re-audit and regenerate triage)"
            ),
        )
    if len(matches) > 1:
        ids = ", ".join(str(a.get("id_attribute_value")) for a in matches)
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-date-to: {len(matches)} periods match code="
                f"{code!r} date_from={match_date} (id_attribute_value: {ids}); "
                "refusing to PATCH ambiguously — disambiguate manually"
            ),
        )

    target = matches[0]
    start = _parse_attribute_period_time(target["date_from"])
    if new_instant <= start:
        # A period cannot end at or before it began. Reached when a triage
        # proposes closing a value at the very date it was opened — the
        # same-day-move shape, where the NEXT installation's attributes start
        # exactly when the previous tenure ended. Writing it would produce a
        # zero-length or inverted period, so refuse rather than truncate the
        # record of the installation that just started.
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-date-to: new date_to {new_to} is not after "
                f"date_from {target['date_from']} for code={code!r} — a period cannot "
                "end at or before it began (same-day move? the open period "
                "likely belongs to the NEXT installation)"
            ),
        )
    try:
        end = target.get("date_to")
        if end is not None and new_instant == _parse_attribute_period_time(end):
            return ActionResult(
                action=action,
                status="ok",
                detail="already present: date_to unchanged (no-op)",
            )
    except ValueError as exc:
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch-attribute-date-to: invalid existing period: {exc}",
        )
    id_av_raw = target.get("id_attribute_value")
    if id_av_raw is None:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "patch-attribute-date-to: matching period has no "
                "id_attribute_value (partial payload); rerun later"
            ),
        )
    try:
        id_av = int(id_av_raw)
    except (TypeError, ValueError):
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch-attribute-date-to: id_attribute_value={id_av_raw!r} not int",
        )

    old_to = target.get("date_to") or "open"
    try:
        response = writer.patch_attribute_value(id_av, date_to=new_to)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch_attribute_value raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"PATCH /attribute_value/{id_av} date_to {old_to} → "
            f"{new_to} (code={code!r}) — {response!r}"
        ),
    )


def _dispatch_add_attribute(writer, action: ParsedAction) -> ActionResult:
    """Add a new attribute period to an existing entity.

    Action shape: ``ACTION <id_entity> add-attribute <code> <value>
    <date_from>``. Fires the missing-attributes audit's ``add-attribute``
    verb — used to fill the gap when an entity is required to carry a
    code but has no open period for it.

    Pre-flight checks before POSTing
    --------------------------------
    * **Placeholder rejection** — if ``value`` or ``date_from`` still
      contains a ``<FILL_*>`` placeholder, the operator forgot to
      replace it. Refuse rather than POST a literal placeholder string
      to TOS.
    * **Date format** — ``date_from`` must be ``YYYY-MM-DD``.
    * **Conflict detection** — fetches existing periods via
      :meth:`writer.get_attribute_values`; if an open period already
      exists with the same value, the action is a no-op (idempotent).
      If an open period exists with a *different* value, refuse —
      silent overwrite is the failure mode we're explicitly guarding
      against; the operator should use a transition verb if they want
      history-preserving update.
    * **Multiple open periods** — refuse; the entity is already in a
      corrupt state and ``add-attribute`` would compound it.

    Otherwise calls :meth:`writer.add_attribute_value` to POST a new
    period with ``date_to=None``. The writer's ``dry_run`` flag
    controls whether anything actually goes over the wire.
    """
    code = action.args[0]
    value = action.args[1]
    date_from_raw = action.args[2]

    # Placeholder rejection — anything matching <...> shape is a
    # triage marker the operator forgot to fill in. Cheaper to refuse
    # here than to debug a literal "<FILL_VALUE>" string sitting in TOS.
    if value.startswith("<") and value.endswith(">"):
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"add-attribute: value placeholder {value!r} not replaced — "
                "fill in the value before applying"
            ),
        )
    if date_from_raw.startswith("<") and date_from_raw.endswith(">"):
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"add-attribute: date placeholder {date_from_raw!r} not "
                "replaced — fill in the date_from before applying"
            ),
        )

    # Resolve `now` / `start` tokens before the format check.
    resolved, err = _resolve_date_token(date_from_raw, action.id_entity, writer)
    if err is not None:
        return ActionResult(
            action=action,
            status="failed",
            detail=f"add-attribute: {err}",
        )
    date_from_raw = resolved or date_from_raw

    # Date format check. A full instant is KEPT: cutting it to the day dated a
    # new station's attributes 00:00, hours before the devices joined (SVHC
    # 2026-12-10: ACTION … 2026-12-10T14:34:12 was written as 00:00:00).
    import re as _re

    date_from = date_from_raw.replace(" ", "T")
    if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?)?", date_from):
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "add-attribute: date_from must be YYYY-MM-DD or "
                f"YYYY-MM-DDTHH:MM[:SS] (got {date_from_raw!r})"
            ),
        )

    try:
        existing = writer.get_attribute_values(action.id_entity, code)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"get_attribute_values raised: {exc}",
        )

    open_values = [a for a in existing if a.get("date_to") is None]
    if len(open_values) > 1:
        ids = ", ".join(str(a.get("id_attribute_value")) for a in open_values)
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"add-attribute: {len(open_values)} open periods already "
                f"exist for code {code!r} on id_entity={action.id_entity} "
                f"(ids: {ids}) — refusing to add; clean up the existing "
                "duplicates first"
            ),
        )
    if len(open_values) == 1:
        current = open_values[0]
        current_value = current.get("value")
        if str(current_value) == value:
            return ActionResult(
                action=action,
                status="ok",
                detail=(
                    f"already present: open period for {code!r} on "
                    f"id_entity={action.id_entity} already has value "
                    f"{value!r} (no-op)"
                ),
            )
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"add-attribute: open period for {code!r} on "
                f"id_entity={action.id_entity} already has value "
                f"{current_value!r}; refuse to overwrite with {value!r}. "
                "Use a transition verb (history-preserving) instead."
            ),
        )

    try:
        response = writer.add_attribute_value(action.id_entity, code, value, date_from)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"add_attribute_value raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"POST /attribute_values id_entity={action.id_entity} "
            f"code={code!r} value={value!r} date_from={date_from} "
            f"— {response!r}"
        ),
    )


def _dispatch_add_attribute_period(writer, action: ParsedAction) -> ActionResult:
    """POST one attribute period — open OR closed — the multi-period history primitive.

    Action shape: ``ACTION <id_entity> add-attribute-period <code> <value>
    <date_from> <date_to>`` where ``date_to`` is ``open`` (→ None, open period)
    or a bare date / naive second-precision ISO timestamp (→ closed period).
    Unlike ``add-attribute`` this does
    NOT refuse when an open period already exists: it is the deliberate primitive
    for rebuilding a full firmware/attribute timeline (delete the stale single
    value first, then add each mined period — middles closed, the last one open).
    Idempotent: a period with the same value+date_from+date_to is a no-op.
    """
    code = action.args[0]
    value = action.args[1]
    date_from_raw = action.args[2]
    date_to_raw = action.args[3]

    for label, tok in (
        ("value", value),
        ("date_from", date_from_raw),
        ("date_to", date_to_raw),
    ):
        if tok.startswith("<") and tok.endswith(">"):
            return ActionResult(
                action=action,
                status="failed",
                detail=(
                    f"add-attribute-period: {label} placeholder {tok!r} not "
                    "replaced — fill it in before applying"
                ),
            )

    resolved, err = _resolve_date_token(date_from_raw, action.id_entity, writer)
    if err is not None:
        return ActionResult(
            action=action, status="failed", detail=f"add-attribute-period: {err}"
        )
    date_from = (resolved or date_from_raw).replace(" ", "T")
    date_to = None if date_to_raw.lower() == "open" else date_to_raw.replace(" ", "T")
    try:
        from_instant = _parse_attribute_period_time(date_from)
        to_instant = (
            _parse_attribute_period_time(date_to) if date_to is not None else None
        )
    except ValueError as exc:
        return ActionResult(
            action=action, status="failed", detail=f"add-attribute-period: {exc}"
        )
    if to_instant is not None and to_instant <= from_instant:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"add-attribute-period: date_to {date_to} must be after "
                f"date_from {date_from}"
            ),
        )

    # Idempotency: an identical (value, date_from, date_to) period is a no-op.
    try:
        existing = writer.get_attribute_values(action.id_entity, code)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"get_attribute_values raised: {exc}",
        )
    for a in existing:
        if str(a.get("value")) != value:
            continue
        try:
            a_from = _parse_attribute_period_time(a.get("date_from"))
            raw_to = a.get("date_to")
            a_to = _parse_attribute_period_time(raw_to) if raw_to is not None else None
        except ValueError as exc:
            return ActionResult(
                action=action,
                status="failed",
                detail=f"add-attribute-period: invalid existing period: {exc}",
            )
        if a_from == from_instant and a_to == to_instant:
            return ActionResult(
                action=action,
                status="ok",
                detail=(
                    f"already present: {code!r}={value!r} "
                    f"[{date_from}..{date_to or 'open'}] (no-op)"
                ),
            )

    try:
        response = writer.add_attribute_value(
            action.id_entity, code, value, date_from, date_to
        )
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"add_attribute_value raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"POST /attribute_values id_entity={action.id_entity} "
            f"code={code!r} value={value!r} date_from={date_from} "
            f"date_to={date_to or 'open'} — {response!r}"
        ),
    )


def _dispatch_add_visit(writer, action: ParsedAction) -> ActionResult:
    """Create a vitjun on an entity from a triage ACTION line.

    Action shape: ``ACTION <id_entity> add-visit <reasons_csv> <date>
    <work_text> [open|closed]``.

    Lifecycle-tracker use case: operators chain ACTION lines next to
    ``move`` / ``decommission`` / ``add-attribute`` to leave an audit
    trail of physical interventions ("sent for repair: cable damage",
    "back from vendor; firmware updated"). See CLAUDE.md "Device
    lifecycle tracker" section.

    Arguments
    ---------
    reasons_csv
        Comma-separated reason codes (e.g. ``repairs`` or
        ``repairs,change``). Each code is validated against
        :data:`MAINTENANCE_REASON_CODES` BEFORE the writer call —
        unknown codes return a ``failed`` ActionResult so the runner
        keeps going.
    date
        ISO date (``YYYY-MM-DD``) or token (``now`` / ``start``).
        Used as both ``start_time`` and ``end_time`` (instantaneous
        visit — matches the writer default).
    work_text
        Free-text "Framkvæmt" / "Vinna" description (shlex-quoted in
        the triage file so it can contain spaces).
    open|closed (optional)
        Default ``closed`` (``completed=True``). ``open`` marks the
        visit as in-progress (``completed=False``) — use for "sent for
        repair" entries that close later with another ``add-visit``
        line for "back from repair".

    Defaults: ``maintenance_type=on_site``, ``participants=""``,
    ``comment=None``, ``remaining=None``. Operators who need to set
    these directly use ``tos visit add --no-dry-run``. Auto-filling
    participants from the ``[tos] username`` is a Phase C.5 follow-up.

    Pre-flight checks
    -----------------
    * ``<FILL_*>`` placeholders in any positional → refuse (operator
      didn't fill the template).
    * Unknown reason code → refuse without calling the writer.
    * Date token resolution failure → refuse.
    * Unknown 4th positional → refuse (must be ``open`` or ``closed``).
    """
    if len(action.args) < 3 or len(action.args) > 4:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "add-visit: expected 3 or 4 positional args "
                "(<reasons_csv> <date> <work_text> [open|closed]), "
                f"got {len(action.args)}"
            ),
        )
    reasons_raw = action.args[0]
    date_raw = action.args[1]
    work_text = action.args[2]
    status_raw = action.args[3] if len(action.args) >= 4 else "closed"

    # Placeholder rejection — same convention as _dispatch_add_attribute.
    # Refusing here is cheaper than POSTing a literal "<FILL_VALUE>" to TOS.
    for label, val in (
        ("reasons", reasons_raw),
        ("date", date_raw),
        ("work", work_text),
    ):
        if val.startswith("<") and val.endswith(">"):
            return ActionResult(
                action=action,
                status="failed",
                detail=(
                    f"add-visit: {label} placeholder {val!r} not replaced "
                    "— fill in the value before applying"
                ),
            )

    # Reason validation BEFORE writer call. The writer also validates
    # but surfaces ValueError; doing it here returns a clean failed
    # ActionResult and avoids the noisy stack trace path.
    reasons = [c.strip() for c in reasons_raw.split(",") if c.strip()]
    if not reasons:
        return ActionResult(
            action=action,
            status="failed",
            detail="add-visit: reasons_csv must contain at least one code",
        )
    unknown = [c for c in reasons if c not in MAINTENANCE_REASON_CODES]
    if unknown:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"add-visit: unknown reason code(s) {unknown!r} — allowed: "
                f"{sorted(MAINTENANCE_REASON_CODES)}"
            ),
        )

    # 4th positional: open/closed → completed boolean.
    status_norm = status_raw.lower()
    if status_norm not in ("open", "closed"):
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"add-visit: 4th positional must be 'open' or 'closed' "
                f"(got {status_raw!r})"
            ),
        )
    completed = status_norm == "closed"

    # Resolve `now` / `start` tokens.
    resolved, err = _resolve_date_token(date_raw, action.id_entity, writer)
    if err is not None:
        return ActionResult(
            action=action,
            status="failed",
            detail=f"add-visit: {err}",
        )
    date_resolved = resolved or date_raw

    # Date format check — same YYYY-MM-DD contract as add-attribute.
    date_yyyy_mm_dd = date_resolved[:10]
    if (
        len(date_yyyy_mm_dd) != 10
        or date_yyyy_mm_dd[4] != "-"
        or date_yyyy_mm_dd[7] != "-"
    ):
        return ActionResult(
            action=action,
            status="failed",
            detail=(f"add-visit: date must be YYYY-MM-DD (got {date_resolved!r})"),
        )

    try:
        response = writer.add_maintenance_visit(
            action.id_entity,
            start_time=date_yyyy_mm_dd,
            end_time=None,  # writer defaults to start_time
            maintenance_type="on_site",
            participants="",
            reasons=reasons,
            work=work_text,
            comment=None,
            remaining=None,
            completed=completed,
        )
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"add_maintenance_visit raised: {exc}",
        )

    new_id = response.get("id_maintenance") if isinstance(response, dict) else None
    state_label = "completed" if completed else "open"
    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"POST /maintenances/id_entity/{action.id_entity} "
            f"reasons={reasons!r} date={date_yyyy_mm_dd} {state_label} "
            f"— id_maintenance={new_id!r}"
        ),
    )


def _dispatch_patch_attribute_value(writer, action: ParsedAction) -> ActionResult:
    """Correct a wrong attribute value in-place (Pattern 1 / Pattern 4).

    Action shape: ``ACTION <id_entity> patch-attribute-value <code>
    <date_from_match> <new_value>``. Same date-prefix lookup as
    :func:`_dispatch_patch_attribute_date` (match by ``YYYY-MM-DD``
    prefix, refuse on 0 or >1 matches), but PATCHes the ``value`` field
    instead of ``date_from``.

    Use case
    --------
    TOS holds a wrong value for a known time period — e.g. a serial
    recorded as ``"UNKNOWN"`` that the reference source says is
    ``"3163"``, or a misspelled station name. The time period itself is
    correct; only the stored value is wrong. PATCH overwrites in place
    (history-destructive); use a transition verb instead if the value
    actually changed at a date and the old value should be preserved.

    Pre-flight checks
    -----------------
    * **Placeholder rejection** — refuses literal ``<FILL_*>`` markers.
    * **Date format** — ``date_from_match`` must look like YYYY-MM-DD.
    * **Idempotence** — if the matched period already holds the requested
      value, returns ``status="ok"`` with "already present" detail and
      skips the PATCH.
    """
    code = action.args[0]
    old_date_raw = action.args[1]
    new_value = action.args[2]

    # Placeholder rejection — same contract as add-attribute.
    if new_value.startswith("<") and new_value.endswith(">"):
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-value: value placeholder {new_value!r} not "
                "replaced — fill in the value before applying"
            ),
        )
    if old_date_raw.startswith("<") and old_date_raw.endswith(">"):
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-value: date placeholder {old_date_raw!r} not "
                "replaced — fill in the date_from_match before applying"
            ),
        )

    old_date = old_date_raw[:10]
    if len(old_date) != 10 or old_date[4] != "-" or old_date[7] != "-":
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-value: date_from_match must be YYYY-MM-DD "
                f"(got {old_date_raw!r})"
            ),
        )

    try:
        attrs = writer.get_attribute_values(action.id_entity, code)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"get_attribute_values raised: {exc}",
        )

    matches: List[Dict[str, Any]] = []
    for a in attrs:
        df = a.get("date_from")
        if not df:
            continue
        if str(df)[:10] == old_date:
            matches.append(a)

    if not matches:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-value: no period found for "
                f"id_entity={action.id_entity} code={code!r} "
                f"date_from={old_date} (re-audit and regenerate triage)"
            ),
        )
    if len(matches) > 1:
        ids = ", ".join(str(a.get("id_attribute_value")) for a in matches)
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-value: {len(matches)} periods match "
                f"id_entity={action.id_entity} code={code!r} "
                f"date_from={old_date} (id_attribute_value: {ids}); "
                "refusing to PATCH ambiguously — disambiguate manually"
            ),
        )

    target = matches[0]
    current_value = target.get("value")
    if str(current_value) == new_value:
        return ActionResult(
            action=action,
            status="ok",
            detail=(
                f"already present: period for {code!r} on "
                f"id_entity={action.id_entity} date_from={old_date} already "
                f"has value {new_value!r} (no-op)"
            ),
        )

    id_av_raw = target.get("id_attribute_value")
    if id_av_raw is None:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "patch-attribute-value: matching period has no "
                "id_attribute_value (partial payload); rerun later"
            ),
        )

    try:
        id_av = int(id_av_raw)
    except (TypeError, ValueError):
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-attribute-value: id_attribute_value={id_av_raw!r} "
                "is not an integer (unexpected TOS payload shape)"
            ),
        )

    try:
        response = writer.patch_attribute_value(id_av, value=new_value)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch_attribute_value raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"PATCH /attribute_value/{id_av} "
            f"value {current_value!r} → {new_value!r} "
            f"(code={code!r} date_from={old_date}) — {response!r}"
        ),
    )


_PATCH_JOIN_DATE_FIELDS = ("time_from", "time_to")


def _dispatch_patch_join_date(writer, action: ParsedAction) -> ActionResult:
    """PATCH a single date field on an existing join row.

    Action shape: ``ACTION <id_device> patch-join-date <id_connection>
    <field> <new_date>`` where ``field ∈ {time_from, time_to}``. Used
    for missing-join backfills (extend ``time_from`` back to the real
    deployment date) and historical join close-out corrections.

    Field whitelist
    ---------------
    Only ``time_from`` and ``time_to`` are accepted. The underlying
    :meth:`TOSWriter.patch_entity_connection` will happily PATCH
    ``id_entity_parent`` / ``id_entity_child`` too, but that is the
    semantics of ``move`` (close+open) — refuse it here so this verb
    can't be misused as a backdoor reparent.

    Trust model
    -----------
    ``id_connection`` is trusted without verifying that it belongs to
    ``id_entity``. Same precedent as :func:`_dispatch_fill_gap`. The
    pre-flight table + dry-run review is the safety net.
    """
    connection_token, field, new_date = (
        action.args[0],
        action.args[1],
        action.args[2],
    )

    try:
        id_connection = int(connection_token)
    except ValueError:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-join-date requires integer id_connection, got "
                f"{connection_token!r}"
            ),
        )

    if field not in _PATCH_JOIN_DATE_FIELDS:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-join-date: field must be one of "
                f"{', '.join(_PATCH_JOIN_DATE_FIELDS)} (got {field!r}). "
                "Use the move verb to reparent."
            ),
        )

    if new_date.startswith("<") and new_date.endswith(">"):
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-join-date: date placeholder {new_date!r} not "
                "replaced — fill in the new date before applying"
            ),
        )

    # Resolve `now` / `start` tokens.
    resolved_new, err = _resolve_date_token(new_date, action.id_entity, writer)
    if err is not None:
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch-join-date: {err}",
        )
    new_date = resolved_new or new_date

    date_prefix = new_date[:10]
    if len(date_prefix) != 10 or date_prefix[4] != "-" or date_prefix[7] != "-":
        return ActionResult(
            action=action,
            status="failed",
            detail=(f"patch-join-date: new_date must be YYYY-MM-DD (got {new_date!r})"),
        )

    try:
        response = writer.patch_entity_connection(id_connection, **{field: new_date})
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch_entity_connection raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"PATCH /join/{id_connection} {field}={new_date} "
            f"(device={action.id_entity}) — {response!r}"
        ),
    )


#: Editable fields on a contact↔entity relationship via
#: ``patch-contact-relationship``. ``role`` is a string; the two date
#: fields go through the date-token resolver + YYYY-MM-DD check.
_PATCH_CONTACT_FIELDS = ("time_from", "time_to", "role")


def _dispatch_patch_contact_relationship(writer, action: ParsedAction) -> ActionResult:
    """Correct a contact↔entity relationship's period or role.

    Action shape: ``ACTION <id_entity> patch-contact-relationship
    <id_relationship> <field> <value>`` where
    ``field ∈ {time_from, time_to, role}``.

    Primary use case: backdate a ``time_from`` that is a TOS-migration
    artifact (the contact↔station relationship row was created when the
    contact was loaded into the new TOS, not when the contact actually
    started owning the station). See
    ``docs/architecture/contact-write-api.md``.

    The ``id_entity`` slot is the STATION the contact is mapped to —
    same convention as ``patch-join-date`` (device in the id slot,
    connection id in args[0]). Keeping the station there means the
    ``start`` date-token resolves against the station's earliest_known,
    which is exactly the anchor you want when backdating a migration
    date to founding.

    For ``field=role`` the value is a bare string (``owner`` /
    ``operator`` / ...) — no date resolution. For the date fields,
    ``now`` / ``start`` tokens resolve and the result is format-checked.
    """
    if len(action.args) != 3:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "patch-contact-relationship: expected 3 args "
                "(<id_relationship> <field> <value>), got "
                f"{len(action.args)}"
            ),
        )
    rel_token, field, value = action.args[0], action.args[1], action.args[2]

    try:
        id_relationship = int(rel_token)
    except ValueError:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "patch-contact-relationship requires integer "
                f"id_relationship, got {rel_token!r}"
            ),
        )

    if field not in _PATCH_CONTACT_FIELDS:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "patch-contact-relationship: field must be one of "
                f"{', '.join(_PATCH_CONTACT_FIELDS)} (got {field!r})"
            ),
        )

    if value.startswith("<") and value.endswith(">"):
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"patch-contact-relationship: value placeholder {value!r} "
                "not replaced — fill it in before applying"
            ),
        )

    kwargs: Dict[str, Any] = {}
    if field == "role":
        kwargs["role"] = value
    else:
        # Date field — resolve now/start, then YYYY-MM-DD check.
        resolved, err = _resolve_date_token(value, action.id_entity, writer)
        if err is not None:
            return ActionResult(
                action=action,
                status="failed",
                detail=f"patch-contact-relationship: {err}",
            )
        value = resolved or value
        date_prefix = value[:10]
        if len(date_prefix) != 10 or date_prefix[4] != "-" or date_prefix[7] != "-":
            return ActionResult(
                action=action,
                status="failed",
                detail=(
                    "patch-contact-relationship: date must be YYYY-MM-DD "
                    f"(got {value!r})"
                ),
            )
        kwargs[field] = value

    try:
        response = writer.patch_contact_relationship(id_relationship, **kwargs)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"patch_contact_relationship raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"PUT /admin_contact_entity_relationship_row/{id_relationship} "
            f"{field}={value} (station={action.id_entity}) — {response!r}"
        ),
    )


def _dispatch_assign_contact(writer, action: ParsedAction) -> ActionResult:
    """Assign a contact to a station/device (open a new relationship).

    Action shape: ``ACTION <id_entity> assign-contact <id_contact>
    <role> <time_from>``. The ``id_entity`` is the station/device the
    contact is mapped to; ``id_contact`` is the contact entity (e.g.
    1256 = Veðurstofa).

    ``time_from`` accepts ``now`` / ``start`` tokens (``start`` =
    the station's earliest_known).
    """
    if len(action.args) != 3:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "assign-contact: expected 3 args (<id_contact> <role> "
                f"<time_from>), got {len(action.args)}"
            ),
        )
    contact_token, role, time_from = (
        action.args[0],
        action.args[1],
        action.args[2],
    )

    try:
        id_contact = int(contact_token)
    except ValueError:
        return ActionResult(
            action=action,
            status="failed",
            detail=f"assign-contact requires integer id_contact, got {contact_token!r}",
        )

    if role.startswith("<") and role.endswith(">"):
        return ActionResult(
            action=action,
            status="failed",
            detail=f"assign-contact: role placeholder {role!r} not replaced",
        )

    resolved, err = _resolve_date_token(time_from, action.id_entity, writer)
    if err is not None:
        return ActionResult(
            action=action,
            status="failed",
            detail=f"assign-contact: {err}",
        )
    time_from = resolved or time_from
    date_prefix = time_from[:10]
    if len(date_prefix) != 10 or date_prefix[4] != "-" or date_prefix[7] != "-":
        return ActionResult(
            action=action,
            status="failed",
            detail=f"assign-contact: time_from must be YYYY-MM-DD (got {time_from!r})",
        )

    try:
        response = writer.create_contact_relationship(
            id_contact, action.id_entity, role, time_from
        )
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"create_contact_relationship raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"POST /contact_joins id_contact={id_contact} "
            f"id_entity={action.id_entity} role={role!r} "
            f"time_from={time_from} — {response!r}"
        ),
    )


def _dispatch_delete_contact_relationship(writer, action: ParsedAction) -> ActionResult:
    """Permanently DELETE a contact↔entity relationship row.

    Action shape: ``ACTION <id_entity> delete-contact-relationship
    <id_relationship>``.

    Destructive — erases history. To END a genuinely-valid relationship
    prefer ``patch-contact-relationship <id> time_to <date>`` (preserves
    history). Use delete only for a wrong mapping / duplicate.

    Trust model: ``id_relationship`` is trusted without verifying it
    belongs to ``id_entity`` (same precedent as
    :func:`_dispatch_delete_join`). Pre-flight + dry-run is the safety net.
    """
    if len(action.args) != 1:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "delete-contact-relationship: expected 1 arg "
                f"(<id_relationship>), got {len(action.args)}"
            ),
        )
    (rel_token,) = (action.args[0],)
    try:
        id_relationship = int(rel_token)
    except ValueError:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                "delete-contact-relationship requires integer "
                f"id_relationship, got {rel_token!r}"
            ),
        )

    try:
        response = writer.delete_contact_relationship(id_relationship)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"delete_contact_relationship raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"DELETE /admin_contact_entity_relationship_row/{id_relationship} "
            f"(station={action.id_entity}) — {response!r}"
        ),
    )


def _dispatch_delete_attribute_value(writer, action: ParsedAction) -> ActionResult:
    """Permanently DELETE an attribute_value row from TOS.

    Action shape: ``ACTION <id_entity> delete-attribute-value
    <id_attribute_value>``.

    Destructive — erases history. Use only on known-bad rows such as
    wrong-scope id_attribute FKs (the resolver bug fixed 2026-05-25
    sent some monument attributes to station-scoped schema rows;
    cleaning them up requires DELETE + re-write via the fixed
    resolver).

    Trust model: ``id_attribute_value`` is trusted without verifying
    it belongs to ``id_entity`` (same precedent as
    :func:`_dispatch_delete_join`). Pre-flight + dry-run is the
    safety net.
    """
    (av_token,) = (action.args[0],)

    try:
        id_av = int(av_token)
    except ValueError:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"delete-attribute-value requires integer "
                f"id_attribute_value, got {av_token!r}"
            ),
        )

    try:
        response = writer.delete_attribute_value(id_av)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"delete_attribute_value raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"DELETE /attribute_value/{id_av} "
            f"(device={action.id_entity}) — {response!r}"
        ),
    )


def _dispatch_delete_join(writer, action: ParsedAction) -> ActionResult:
    """Permanently DELETE a join row from TOS.

    Action shape: ``ACTION <id_entity> delete-join <id_connection>``.

    Destructive — erases history. Use only on known-bad rows such as
    SOPAC-convention split-monument workaround entities whose historical
    joins never represented a real physical install (e.g. SAVI monument
    5244 → join 6429). The default close-out workflow PATCHes time_to;
    deletion removes the row entirely so it stops appearing in
    ``device list --all`` and parent_history walks.

    Trust model: ``id_connection`` is trusted without verifying it
    belongs to ``id_entity`` (same precedent as patch-join-date /
    fill-gap). The pre-flight table + dry-run review is the safety
    net. The verb is admin-level; non-admin tokens will get a 403 from
    TOS and the dispatcher will surface that as ``failed``.
    """
    (connection_token,) = (action.args[0],)

    try:
        id_connection = int(connection_token)
    except ValueError:
        return ActionResult(
            action=action,
            status="failed",
            detail=(
                f"delete-join requires integer id_connection, got {connection_token!r}"
            ),
        )

    try:
        response = writer.delete_entity_connection(id_connection)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(
            action=action,
            status="failed",
            detail=f"delete_entity_connection raised: {exc}",
        )

    return ActionResult(
        action=action,
        status="ok",
        detail=(
            f"DELETE /join/{id_connection} (device={action.id_entity}) — {response!r}"
        ),
    )


def _dispatch_action(
    writer,
    action: ParsedAction,
    *,
    subtype_id_by_code: "Dict[str, int] | None" = None,
    open_joins_by_device: "Dict[int, Any] | None" = None,
) -> ActionResult:
    """Apply one parsed action through ``writer``. Never raises.

    The writer's ``dry_run`` flag controls whether anything is sent over
    the wire — this function only knows about TOS-level semantics.

    ``subtype_id_by_code`` maps canonical subtype strings (``digitizer``,
    ``gps_clock``, ...) to the integer FK TOS uses on the admin write
    path. Built once per apply run by :func:`_apply_main` from
    ``GET /entity_subtypes/``. Required for the ``change-subtype`` verb;
    unused otherwise.

    ``open_joins_by_device`` maps device id_entity → its current open
    :class:`tostools.history.Join` (or None if no open join). Built once
    per apply run from the join index. Required for ``decommission``;
    unused otherwise.
    """
    if action.verb == "defer":
        return ActionResult(action=action, status="deferred", detail="defer (no-op)")
    if action.verb == "decommission":
        return _dispatch_decommission(
            writer, action, open_joins_by_device=open_joins_by_device or {}
        )
    if action.verb == "move":
        return _dispatch_move(
            writer, action, open_joins_by_device=open_joins_by_device or {}
        )
    if action.verb == "create-join":
        return _dispatch_create_join(writer, action)
    if action.verb == "fill-gap":
        return _dispatch_fill_gap(writer, action)
    if action.verb == "patch-attribute-date":
        return _dispatch_patch_attribute_date(writer, action)
    if action.verb == "patch-attribute-date-to":
        return _dispatch_patch_attribute_date_to(writer, action)
    if action.verb == "patch-attribute-value":
        return _dispatch_patch_attribute_value(writer, action)
    if action.verb == "patch-join-date":
        return _dispatch_patch_join_date(writer, action)
    if action.verb == "delete-attribute-value":
        return _dispatch_delete_attribute_value(writer, action)
    if action.verb == "delete-join":
        return _dispatch_delete_join(writer, action)
    if action.verb == "add-attribute":
        return _dispatch_add_attribute(writer, action)
    if action.verb == "add-attribute-period":
        return _dispatch_add_attribute_period(writer, action)
    if action.verb == "add-visit":
        return _dispatch_add_visit(writer, action)
    if action.verb == "patch-contact-relationship":
        return _dispatch_patch_contact_relationship(writer, action)
    if action.verb == "assign-contact":
        return _dispatch_assign_contact(writer, action)
    if action.verb == "delete-contact-relationship":
        return _dispatch_delete_contact_relationship(writer, action)
    if action.verb == "change-subtype":
        code = action.args[0]
        mapping = subtype_id_by_code or {}
        sid = mapping.get(code)
        if sid is None:
            return ActionResult(
                action=action,
                status="failed",
                detail=(
                    f"unknown subtype code {code!r} — not in TOS's "
                    "/entity_subtypes/ list. Check spelling against the "
                    "vault reference note."
                ),
            )
        try:
            response = writer.update_entity_subtype(action.id_entity, sid)
        except Exception as exc:  # noqa: BLE001
            return ActionResult(
                action=action,
                status="failed",
                detail=f"update_entity_subtype raised: {exc}",
            )
        return ActionResult(
            action=action,
            status="ok",
            detail=(
                f"PUT /admin_entity_row/{action.id_entity} "
                f"id_entity_subtype={sid} ({code!r}) — {response!r}"
            ),
        )
    # Unreachable — parser rejects unknown verbs.
    return ActionResult(
        action=action, status="failed", detail=f"unimplemented verb {action.verb!r}"
    )


# Above this many decommission targets, one global join index (~200 parent
# fetches) is cheaper than per-device parent_history calls; at or below it the
# per-device path wins big (1 fetch each vs the whole-fleet ~110s build). The
# real break-even is ~200 (the parent count); 50 is a safe, conservative floor.
_OPEN_JOINS_FASTPATH_MAX = 50


def _build_open_joins_lookup(client, *, target_ids):
    """Build ``{device_id: open_join_or_None}`` for the decommission apply path.

    We need each target's currently-open join to close it (keyed by
    ``id_entity_connection``). Two ways to get there:

    * **Fast path (small target set):** ``GET /entity/parent_history/{id}`` per
      device — O(targets) calls, no fleet walk. Used when ``len(target_ids) <=``
      :data:`_OPEN_JOINS_FASTPATH_MAX`. A single-device decommission drops from
      ~110s to sub-second, and parent_history is strictly more complete than the
      index (it never omits joins to un-enumerated parents).
    * **Global index (large target set):** :func:`history.build_join_index`
      walks every known parent once (~110s) so a big batch amortises the cost.

    The returned dict has one entry per target id; the value is the device's
    currently-open :class:`Join` or ``None`` if it has no open join.
    """
    from .history import build_join_index, device_timeline_via_parent_history

    targets = [int(t) for t in target_ids]

    if len(targets) <= _OPEN_JOINS_FASTPATH_MAX:
        out: Dict[int, Any] = {}
        for did in targets:
            open_joins = device_timeline_via_parent_history(client, did).open_joins
            out[did] = open_joins[0] if open_joins else None
        return out

    progress_to_stderr = sys.stderr.isatty()
    if progress_to_stderr:
        sys.stderr.write(
            "Building join index to locate open joins for decommission "
            "(~110s on the IMO fleet)...\n"
        )
        sys.stderr.flush()
    index = build_join_index(client)
    out = {}
    for did in targets:
        open_joins = index.timeline(did).open_joins
        out[did] = open_joins[0] if open_joins else None
    return out


def _fetch_subtype_id_by_code(client) -> "Dict[str, int]":
    """Return a ``{code_entity_subtype: id_entity_subtype}`` mapping from TOS.

    Calls ``GET /entity_subtypes/`` once and folds the result. Needed by
    the ``change-subtype`` action verb: the operator types the canonical
    string code (e.g. ``digitizer``) but TOS's admin write path keys on
    the integer FK (``id``). See vault note
    `1778677922-tos-entity-subtype-codes` for the human-readable
    Icelandic ↔ code reference. Returns an empty dict if the endpoint
    is unreachable; callers should report the failure rather than
    silently writing wrong ids.
    """
    try:
        rows = client._make_request("/entity_subtypes/")
    except Exception:  # noqa: BLE001
        rows = None
    out: Dict[str, int] = {}
    for r in rows or []:
        code = r.get("code")
        sid = r.get("id")
        if code and isinstance(sid, int):
            out[code] = sid
    return out


def _fetch_action_meta(client, ids):
    """Return ``{id: {"subtype", "serial", "model"}}`` for each unique id.

    One :meth:`TOSClient.get_entity_history` call per unique id; cached
    in a local dict so repeats are free. A missing/unreadable entity
    yields a dict of ``None`` fields rather than raising — the apply
    runner uses ``?`` placeholders in that case and lets the writer
    decide whether the id is actually valid.

    Reuses the open-period attribute reader from :mod:`tostools.history`
    so we don't duplicate the ``date_to is None`` filtering logic.
    """
    from .history import _open_attribute_value

    meta_by_id: Dict[int, Dict[str, Any]] = {}
    for raw in ids:
        did = int(raw)
        if did in meta_by_id:
            continue
        entry: Dict[str, Any] = {"subtype": None, "serial": None, "model": None}
        try:
            history = client.get_entity_history(did)
        except Exception:  # noqa: BLE001
            history = None
        if history:
            entry["subtype"] = history.get("code_entity_subtype") or None
            attrs = history.get("attributes") or []
            entry["serial"] = _open_attribute_value(attrs, "serial_number")
            entry["model"] = _open_attribute_value(attrs, "model")
        meta_by_id[did] = entry
    return meta_by_id


def _fmt_action_verb(action: "ParsedAction") -> str:
    """Render a verb + its args as a single human-readable token string."""
    return (action.verb + " " + " ".join(action.args)).rstrip()


def _print_apply_preflight_table(actions, meta, *, mode_tag: str) -> None:
    """Print a pre-flight table summarising every action before HTTP runs.

    Operator scans the serial column against the TOS web UI in one pass
    before committing — the dry-run becomes self-sufficient as a
    pre-commit checklist.
    """
    rows = []
    for a in actions:
        m = meta.get(a.id_entity, {})
        rows.append(
            (
                str(a.id_entity),
                m.get("serial") or "?",
                m.get("model") or "?",
                m.get("subtype") or "?",
                _fmt_action_verb(a),
            )
        )
    headers = ("id", "serial", "model", "current_subtype", "→ action")
    widths = [
        max(len(h), max((len(r[i]) for r in rows), default=0))
        for i, h in enumerate(headers)
    ]
    print(f"Pre-flight ({len(actions)} action(s), {mode_tag}):")
    print()
    line = "  " + "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print(line)
    for row in rows:
        print("  " + "  ".join(str(c).ljust(widths[i]) for i, c in enumerate(row)))
    print()


def _fmt_open_singular_conflict(label, subtype: str, ids: "List[int]") -> str:
    """One human-readable line for a station with >1 open join of a subtype."""
    return (
        f"{label}: {len(ids)} open {subtype} joins (devices "
        f"{', '.join(map(str, ids))}) — a station may have only one; the prior "
        f"device's join was not closed during the swap."
    )


def _preflight_open_singular_conflicts(client, actions):
    """Dry-run pre-flight: would this action SET leave a station with >1 open
    join of a singular subtype?

    The complement to :func:`_verify_no_duplicate_open_singular`: that one
    re-reads the post-apply state (catches a close that failed at runtime); this
    one simulates the set's net effect against the *current* state, so a dry-run
    can warn before any write that the operator opened a second receiver without
    closing the first. Conservative — it subtracts the set's own closes
    (``delete-join`` / ``decommission`` / ``patch-join-date … time_to`` /
    ``move`` away) so a correct swap does NOT false-positive.

    Final open set per opened-into station P =
        (current open singular children at P, minus those the set closes at P)
        ∪ (children the set opens at P via create-join / move).
    """
    from .devices import SINGULAR_STATION_SUBTYPES
    from .history import ParentEntity

    def _int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    opens_by_parent: Dict[int, set] = {}
    move_dest: Dict[int, int] = {}
    decommissioned: set = set()
    conn_closes: set = set()
    for a in actions:
        if a.verb == "create-join" and len(a.args) == 2:
            p = _int(a.args[0])
            if p is not None:
                opens_by_parent.setdefault(p, set()).add(a.id_entity)
        elif a.verb == "move" and a.args:
            dest = _int(a.args[0])
            if dest is not None:
                opens_by_parent.setdefault(dest, set()).add(a.id_entity)
                move_dest[a.id_entity] = dest
        elif a.verb == "decommission":
            decommissioned.add(a.id_entity)
        elif a.verb == "delete-join" and a.args:
            cc = _int(a.args[0])
            if cc is not None:
                conn_closes.add(cc)
        elif (
            a.verb == "patch-join-date" and len(a.args) >= 3 and a.args[1] == "time_to"
        ):
            cc = _int(a.args[0])
            if cc is not None:
                conn_closes.add(cc)

    def _subtype(cid: int) -> Optional[str]:
        return (client.get_entity_history(cid) or {}).get("code_entity_subtype")

    warnings: List[str] = []
    for pid, opened in sorted(opens_by_parent.items()):
        h = client.get_entity_history(pid)
        if not h or ParentEntity.from_history(pid, h).role != "station":
            continue
        final: Dict[str, set] = {}
        for conn in h.get("children_connections") or []:
            if conn.get("time_to") is not None:
                continue
            cid = _int(conn.get("id_entity_child"))
            if cid is None:
                continue
            connid = _int(conn.get("id_entity_connection"))
            if cid in decommissioned:
                continue
            if connid is not None and connid in conn_closes:
                continue
            if cid in move_dest and move_dest[cid] != pid:
                continue  # moved away from P by this set
            st = _subtype(cid)
            if st is not None and st in SINGULAR_STATION_SUBTYPES:
                final.setdefault(st, set()).add(cid)
        for cid in opened:
            st = _subtype(cid)
            if st is not None and st in SINGULAR_STATION_SUBTYPES:
                final.setdefault(st, set()).add(cid)
        name = ParentEntity.from_history(pid, h).name or f"id={pid}"
        for st, ids in sorted(final.items()):
            if len(ids) > 1:
                warnings.append(
                    f"{name}: this set would leave {len(ids)} open {st} joins "
                    f"(devices {', '.join(map(str, sorted(ids)))}) — add a close "
                    f"for the prior device (delete-join / decommission / move) "
                    f"or apply will be blocked by the post-apply guard."
                )
    return warnings


def _verify_no_duplicate_open_singular(client, actions):
    """Post-apply guard: no station left with >1 open join of a singular subtype.

    Catches the runtime partial-failure case — an action set whose *intent* is a
    clean swap (close old + open new) but where the close didn't land, so the
    station ends with two open same-subtype devices and apply still prints a
    success-ish summary. A pre-flight set-simulation can't see this (the intent
    was correct); only re-reading the post-apply state can.

    Follows each receiver-opening action's child (`create-join` / `move` /
    `fill-gap`) to its current open parent via parent_history (the fast,
    no-fleet-index path), then re-reads each such parent that is a STATION
    (warehouses / graveyard legitimately hold multiples) and applies the shared
    :func:`devices.open_singular_conflicts` check. Returns human-readable
    violation strings; empty means clean.
    """
    from .devices import open_singular_conflicts
    from .history import ParentEntity, device_timeline_via_parent_history

    opening_verbs = {"create-join", "move", "fill-gap"}
    children = {a.id_entity for a in actions if a.verb in opening_verbs}
    station_ids: set = set()
    for cid in children:
        for j in device_timeline_via_parent_history(client, cid).open_joins:
            station_ids.add(j.id_entity_parent)

    violations: List[str] = []
    for pid in sorted(station_ids):
        h = client.get_entity_history(pid)
        if not h:
            continue
        parent = ParentEntity.from_history(pid, h)
        if parent.role != "station":
            continue  # warehouses / graveyard hold multiples by design
        for subtype, ids in open_singular_conflicts(client, h):
            violations.append(
                _fmt_open_singular_conflict(parent.name or f"id={pid}", subtype, ids)
            )
    return violations


def _apply_main(args) -> int:
    """Handle ``tos audit apply <file>``.

    Strict-then-permissive: parse the whole file first, refuse to send
    any HTTP if a single line is malformed; once all lines parse, run
    them in file order, continuing past individual failures so an
    operator with N independent fixes doesn't see one bad line abort
    the rest.
    """
    import json as _json

    from .api.tos_client import TOSClient
    from .api.tos_writer import TOSWriter
    from .archive import resolve_triage_path

    # cwd-safe: an absolute path or an existing relative path is used as-is;
    # otherwise resolve under the gps-tos-corrections repo (so
    # `tos audit apply vogs/vogs_x.txt` works from any directory).
    path = resolve_triage_path(args.action_file)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read action file: {exc}", file=sys.stderr)
        return 2

    actions, errors = _parse_action_file(text)
    if errors:
        print(
            f"Refusing to apply — {len(errors)} parse error(s) in {path}:",
            file=sys.stderr,
        )
        for err in errors:
            print(
                f"  line {err.line_no}: {err.message}\n    | {err.raw}",
                file=sys.stderr,
            )
        return 2

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    dry_run = not args.apply

    # Pre-flight metadata lookup. Read-only client (no auth needed) — separate
    # from the writer so authentication only happens if we actually need to
    # write. One GET per unique id; failed lookups yield None fields and the
    # row renders with `?` placeholders.
    client = TOSClient(base_url=base_url)
    meta = _fetch_action_meta(client, (a.id_entity for a in actions))

    # Build the subtype code → id resolver lazily — only when at least one
    # action actually needs it. Avoids the GET when every line is `defer`.
    needs_subtypes = any(a.verb == "change-subtype" for a in actions)
    subtype_id_by_code = _fetch_subtype_id_by_code(client) if needs_subtypes else {}

    # Build the open-join lookup lazily — only when decommission or move
    # appears. Both verbs need to close the device's currently-open parent
    # join. The index build is the ~110s cost; once built, the per-device
    # open join is an O(1) dict access. Shared across all such actions in
    # this run.
    _NEEDS_JOIN_INDEX = {"decommission", "move"}
    needs_join_index = any(a.verb in _NEEDS_JOIN_INDEX for a in actions)
    open_joins_by_device: Dict[int, Any] = {}
    if needs_join_index:
        open_joins_by_device = _build_open_joins_lookup(
            client,
            target_ids={a.id_entity for a in actions if a.verb in _NEEDS_JOIN_INDEX},
        )

    writer = TOSWriter(base_url=base_url, dry_run=dry_run)

    results: List[ActionResult] = []
    for action in actions:
        results.append(
            _dispatch_action(
                writer,
                action,
                subtype_id_by_code=subtype_id_by_code,
                open_joins_by_device=open_joins_by_device,
            )
        )

    # Singular-subtype duplicate guard, split by mode:
    #  * dry-run → pre-flight SIMULATION of the action set (no post-state exists);
    #  * apply  → post-apply RE-READ (catches a close that failed at runtime).
    post_violations: List[str] = []
    preflight_warnings: List[str] = []
    try:
        if dry_run:
            preflight_warnings = _preflight_open_singular_conflicts(client, actions)
        else:
            post_violations = _verify_no_duplicate_open_singular(client, actions)
    except Exception as exc:  # noqa: BLE001 — preserve results of writes already sent
        message = f"{'pre-flight' if dry_run else 'post-apply'} guard failed: {exc}"
        if dry_run:
            preflight_warnings = [message]
        else:
            post_violations = [
                message + " (writes may already be committed; re-verify)"
            ]

    if args.json:
        for diagnostic in preflight_warnings + post_violations:
            print(diagnostic, file=sys.stderr)
        payload = {
            "file": str(path),
            "dry_run": dry_run,
            "total_actions": len(actions),
            "results": [
                {
                    "line_no": r.action.line_no,
                    "id_entity": r.action.id_entity,
                    "serial": meta.get(r.action.id_entity, {}).get("serial"),
                    "model": meta.get(r.action.id_entity, {}).get("model"),
                    "current_subtype": meta.get(r.action.id_entity, {}).get("subtype"),
                    "verb": r.action.verb,
                    "args": r.action.args,
                    "status": r.status,
                    "detail": r.detail,
                }
                for r in results
            ],
            "post_apply_violations": post_violations,
            "preflight_warnings": preflight_warnings,
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        mode_tag = "DRY-RUN" if dry_run else "APPLY"
        print(f"Action file: {path}")
        _print_apply_preflight_table(actions, meta, mode_tag=mode_tag)

        for r in results:
            marker = {"ok": "✓", "deferred": "·", "failed": "✗"}.get(r.status, "?")
            m = meta.get(r.action.id_entity, {})
            sn = m.get("serial") or "?"
            model = m.get("model") or "?"
            cur = m.get("subtype") or "?"
            print(
                f"  {marker} line {r.action.line_no}: "
                f"id={r.action.id_entity} SN {sn} ({model}, {cur}) → "
                f"{_fmt_action_verb(r.action)}"
            )
            print(f"      → {r.detail}")
        counts = {"ok": 0, "deferred": 0, "failed": 0}
        for r in results:
            counts[r.status] = counts.get(r.status, 0) + 1
        print(
            f"\nSummary: {counts['ok']} ok, {counts['deferred']} deferred, "
            f"{counts['failed']} failed"
        )
        if dry_run:
            print("(no writes were sent — re-run with --apply to commit)")
        if preflight_warnings:
            print(
                f"\n⚠ PRE-FLIGHT: {len(preflight_warnings)} station(s) would be "
                f"left with a duplicate open singular device:",
                file=sys.stderr,
            )
            for w in preflight_warnings:
                print(f"    {w}", file=sys.stderr)
        if post_violations:
            print(
                f"\n✗ POST-APPLY GUARD: {len(post_violations)} station(s) left "
                f"with a duplicate open singular device:",
                file=sys.stderr,
            )
            for v in post_violations:
                print(f"    {v}", file=sys.stderr)
            print(
                "  Close the stale join (e.g. `cfg move-device --serial <OLD> "
                "--to <warehouse>` or a `decommission` action) and re-verify.",
                file=sys.stderr,
            )

    ok = (
        all(r.status != "failed" for r in results)
        and not post_violations
        and not preflight_warnings
    )

    if getattr(args, "commit", False):
        if dry_run:
            print(
                "  --commit: ignored on dry-run (re-run with --apply to commit).",
                file=sys.stderr,
            )
        else:
            n_ok = sum(1 for r in results if r.status == "ok")
            n_failed = sum(1 for r in results if r.status == "failed")
            guard_flagged = bool(post_violations or preflight_warnings)
            if n_ok == 0:
                # Nothing landed in TOS, so there is no write to account for.
                reason = (
                    f"{n_failed} action(s) failed"
                    if n_failed
                    else "a post-apply guard violation"
                )
                print(
                    f"⚠ --commit: NOT committing {path} — no action was "
                    f"applied ({reason}); there is nothing to record.",
                    file=sys.stderr,
                )
            else:
                # PARTIAL applies are the normal case (deliberate skips,
                # zero-duration periods, ambiguous patches), and they are
                # precisely the runs worth recording: writes DID land in TOS,
                # so refusing to commit leaves those writes with no provenance
                # and the repo accumulating untracked files. Commit, and put
                # the outcome in the subject so the record is not mistaken for
                # a clean run.
                if not ok:
                    print(
                        f"ℹ --commit: apply was PARTIAL ({n_ok} applied, "
                        f"{n_failed} failed) — committing anyway so the "
                        f"applied writes are on record.",
                        file=sys.stderr,
                    )
                msg = args.commit_message or _default_apply_commit_message(
                    path, n_ok, n_failed=n_failed, guard_flagged=guard_flagged
                )
                _git_commit_file(path, message=msg)

    return 0 if ok else 1


def _default_apply_commit_message(
    path: Path,
    n_ok: int,
    *,
    n_failed: int = 0,
    guard_flagged: bool = False,
) -> str:
    """Auto commit subject for ``tos audit apply --commit``.

    ``<station-dir>: apply <file> (<n> action(s))`` — matches the
    gps-tos-corrections per-station commit convention (triage files live one
    level deep, ``<station>/<file>.txt``).

    A PARTIAL apply is still committed (see the caller), so the subject must
    say so — otherwise the record reads as a clean run. ``n_failed`` and
    ``guard_flagged`` are appended when non-default, e.g.
    ``hamr: apply hamr_audit_20260901.txt (168 action(s), 3 failed)``.
    """
    bits = f"{n_ok} action(s)"
    if n_failed:
        bits += f", {n_failed} failed"
    if guard_flagged:
        bits += ", guard flagged"
    return f"{path.parent.name}: apply {path.name} ({bits})"


def _git_commit_file(path: Path, *, message: str) -> bool:
    """Stage and commit ``path`` in its own git repository.

    Best-effort and **non-fatal**: the caller's TOS writes have already
    landed, so any git problem (file not in a repo, nothing staged, git
    missing) is reported as a warning on stderr and returns ``False`` rather
    than raising. Never pushes. All output goes to stderr to keep ``--json``
    stdout clean. Returns ``True`` only when a commit was actually made.
    """
    import subprocess

    parent = str(path.parent)

    def _git(*argv: str) -> "subprocess.CompletedProcess[str]":
        try:
            return subprocess.run(
                ["git", "-C", parent, *argv],
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError:  # git not installed
            return subprocess.CompletedProcess(argv, 127, "", "git not found")

    top = _git("rev-parse", "--show-toplevel")
    if top.returncode != 0:
        print(
            f"⚠ --commit: {path} is not inside a git repository — not committed.",
            file=sys.stderr,
        )
        return False
    repo_root = Path(top.stdout.strip())
    try:
        rel = path.resolve().relative_to(repo_root.resolve())
    except ValueError:
        rel = path

    add = _git("add", "--", str(path))
    if add.returncode != 0:
        print(
            f"⚠ --commit: `git add {rel}` failed: {add.stderr.strip()} "
            "— not committed.",
            file=sys.stderr,
        )
        return False

    # An unchanged file stages nothing → nothing to commit.
    if _git("diff", "--cached", "--quiet", "--", str(path)).returncode == 0:
        print(f"  --commit: {rel} already committed (no changes).", file=sys.stderr)
        return False

    commit = _git("commit", "-m", message)
    if commit.returncode != 0:
        detail = commit.stderr.strip() or commit.stdout.strip()
        print(
            f"⚠ --commit: `git commit` failed: {detail} — file left staged.",
            file=sys.stderr,
        )
        return False
    head = _git("rev-parse", "--short", "HEAD")
    short = head.stdout.strip() if head.returncode == 0 else "?"
    print(f"  --commit: committed {rel} as {short} (not pushed).", file=sys.stderr)
    return True


def _stderr_progress(unit: str):
    """Return a (current, total) callback that overwrites a single stderr line.

    Used by ``tos audit fleet-gaps`` so the operator sees the parent walk
    is alive (the index build is the slow step, ~10s on the live IMO
    fleet). Skipped when stderr isn't a TTY to avoid polluting log files.
    """
    if not sys.stderr.isatty():
        return None

    def cb(current: int, total: int) -> None:
        end = "\n" if current == total else ""
        sys.stderr.write(f"\r  {unit}: {current}/{total}{end}")
        sys.stderr.flush()

    return cb


def _device_report_to_dict(report):
    """Convert a :class:`DeviceAuditReport` to a JSON-serialisable dict."""
    return {
        "kind": "device",
        "id_entity": report.id_entity,
        "subtype": report.subtype,
        "serial": report.serial,
        "current_parent_id": report.current_parent_id,
        "current_parent_name": report.current_parent_name,
        "current_parent_subtype": report.current_parent_subtype,
        "open_joins": [_join_to_dict(j) for j in report.open_joins],
        "invariant_I1_ok": report.invariant_I1_ok,
        "invariant_violations": list(report.invariant_violations),
    }


def _attribute_date_report_to_dict(report):
    """Convert a :class:`StationAttributeDateReport` to a JSON-serialisable dict."""

    def _violation_dict(v):
        return {
            "id_entity": v.id_entity,
            "subtype": v.subtype,
            "serial": v.serial,
            "code": v.code,
            "date_from": v.date_from,
            "value": v.value,
            "earliest_known": v.earliest_known,
            "anchor_source": v.anchor_source,
        }

    return {
        "kind": "attribute-dates",
        "station_id": report.station_id,
        "station_name": report.station_name,
        "audited_devices": report.audited_devices,
        "devices_skipped": report.devices_skipped,
        "unknown_codes": list(report.unknown_codes),
        "violations": [_violation_dict(v) for v in report.violations],
        "suppressed": [
            {
                **_violation_dict(s.violation),
                "suppressions_path": str(s.suppressions_path),
                "line_no": s.line_no,
            }
            for s in report.suppressed
        ],
        "suppressions_path": (
            str(report.suppressions_path) if report.suppressions_path else None
        ),
        "suppressions_disabled": report.suppressions_disabled,
        "suppressions_errors": [
            {"line_no": e.line_no, "message": e.message, "raw": e.raw}
            for e in report.suppressions_errors
        ],
        "included_codes": list(report.included_codes),
        "excluded_codes": list(report.excluded_codes),
        "included_codes_unmatched": list(report.included_codes_unmatched),
    }


def _print_attribute_catalog_report(report) -> None:
    """Render the catalog/schema reconciliation on stdout.

    Phantom codes group by scope and lead with severity, because the count
    (64 of 148 on first run) is far less useful than knowing that none of
    them reach a write path.
    """
    print(
        f"Attribute catalog: {report.catalog_codes} code(s) "
        f"vs {report.schema_codes} defined in TOS"
    )
    if report.catalog_path:
        print(f"  catalog: {report.catalog_path}")

    if not report.has_findings:
        print(
            "✓ CLEAN — every catalog code is defined in TOS, and every code "
            "the live fleet carries is listed."
        )
        return

    if report.phantom:
        errors = report.errors
        print(
            f"\n✗ {len(report.phantom)} PHANTOM code(s) — in the catalog, "
            f"not defined in TOS ({len(errors)} reach a write path):"
        )
        icons = {"error": "‼", "warning": "!", "info": "·"}
        for scope in ("stations", "devices", "locations"):
            rows = [p for p in report.phantom if p.scope == scope]
            if not rows:
                continue
            print(f"\n  [{scope}]")
            for p in rows:
                rename = (
                    f"  → TOS calls this {', '.join(p.same_label_as)}"
                    if p.same_label_as
                    else ""
                )
                gps = " (gps_relevance: yes)" if p.gps_relevant else ""
                print(f"    {icons[p.severity]} {p.code:30s}{gps}{rename}")
                if p.wrong_scope:
                    # The code is real; the SCOPE is wrong. Renaming it would
                    # not fix this, so say so rather than let it read as a
                    # missing name.
                    print(
                        f"        WRONG SCOPE — TOS defines this code, but "
                        f"only for {', '.join(p.defined_for) or '(no entity type)'}, "
                        f"not for {scope}."
                    )
                if p.write_reaching:
                    print(
                        f"        WRITE PATH REACHES THIS via "
                        f"{', '.join(p.write_reaching)} — a proposed write "
                        f"would be rejected by TOS at the boundary."
                    )

    if report.unlisted:
        print(
            f"\n! {len(report.unlisted)} UNLISTED code(s) — defined in TOS and "
            "carried by live entities, absent from the catalog (so "
            "unreachable under `tosGPS search`):"
        )
        for u in report.unlisted:
            label = f"  {u.label}" if u.label else ""
            print(f"    {u.code:30s}{label}")

    if getattr(report, "broken_alias", None):
        print(
            f"\n‼ {len(report.broken_alias)} BROKEN ALIAS — a `form_label_only` "
            "entry whose `api_code` TOS does not define. Such an entry is exempt "
            "from the phantom check precisely because it has no code of its own, "
            "so where it says the label maps to is the one claim left to verify:"
        )
        for a in report.broken_alias:
            print(f"    [{a.scope}] {a.code:30s} → api_code {a.api_code} (undefined)")

    print(
        "\nA phantom code sharing a live code's Icelandic label is a rename, "
        "not a deletion — check each before editing the catalog."
    )


def _print_attribute_date_report(report, *, verbose: bool = False):
    """Render an attribute-dates audit report as plain text on stdout.

    Groups violations under each device for a compact, human-readable layout.
    ``verbose=True`` shows:

    * the anchor source on each line (which signal pinned earliest_known)
    * a copy-pasteable ``SUPPRESS`` hint per violation
    * unknown attribute codes that the catalog doesn't cover yet
    * the suppressed entries that the file silenced, with file:lineno
      references — the only audit trail of silenced violations
    """
    status = "CLEAN" if not report.has_violations else "VIOLATIONS"
    marker = "✓" if not report.has_violations else "✗"
    name = report.station_name or "?"
    print(f"{marker} Station {name!r} (id_entity={report.station_id}) — {status}")
    print(
        f"  audited devices: {report.audited_devices}  "
        f"(skipped {report.devices_skipped} outside requested subtypes)"
    )
    if report.suppressed_count:
        print(
            f"  suppressed: {report.suppressed_count} entry(ies) via "
            f"{report.suppressions_path}"
        )
    elif report.suppressions_disabled:
        print("  suppressions: disabled (--no-suppressions)")
    if report.included_codes:
        print(f"  --include codes: {', '.join(report.included_codes)}")
    if report.excluded_codes:
        print(f"  --exclude codes: {', '.join(report.excluded_codes)}")

    if report.violations:
        # Group by (device_id, subtype, serial) to render a compact block per device.
        by_device: Dict[int, List] = {}
        device_meta: Dict[int, tuple] = {}
        for v in report.violations:
            by_device.setdefault(v.id_entity, []).append(v)
            device_meta[v.id_entity] = (v.subtype, v.serial)
        print()
        print(f"  flagged ({len(report.violations)} period(s)):")
        for did in sorted(by_device):
            subtype, serial = device_meta[did]
            serial_label = f" SN {serial!r}" if serial else ""
            print(f"    {subtype} id_entity={did}{serial_label}")
            for v in by_device[did]:
                value_part = f" value={v.value!r}" if v.value is not None else ""
                if verbose:
                    print(
                        f"      · {v.code:24s} date_from={v.date_from}  "
                        f"(earliest_known={v.earliest_known}, "
                        f"anchor={v.anchor_source}){value_part}"
                    )
                    # Copy-pasteable SUPPRESS line — closes the loop between
                    # detection and committing a suppression.
                    print(
                        f"        suppress: SUPPRESS {v.id_entity} "
                        f"{v.code} {v.date_from}"
                    )
                else:
                    print(
                        f"      · {v.code:24s} date_from={v.date_from}  "
                        f"earliest_known={v.earliest_known}{value_part}"
                    )

    if verbose and report.suppressed:
        print()
        print(f"  suppressed ({len(report.suppressed)} silenced entry(ies)):")
        by_device_s: Dict[int, List] = {}
        device_meta_s: Dict[int, tuple] = {}
        for s in report.suppressed:
            v = s.violation
            by_device_s.setdefault(v.id_entity, []).append(s)
            device_meta_s[v.id_entity] = (v.subtype, v.serial)
        for did in sorted(by_device_s):
            subtype, serial = device_meta_s[did]
            serial_label = f" SN {serial!r}" if serial else ""
            print(f"    {subtype} id_entity={did}{serial_label}")
            for s in by_device_s[did]:
                v = s.violation
                value_part = f" value={v.value!r}" if v.value is not None else ""
                print(
                    f"      · {v.code:24s} date_from={v.date_from}  "
                    f"(suppressed at {s.suppressions_path}:{s.line_no})"
                    f"{value_part}"
                )

    if verbose and report.unknown_codes:
        print()
        print(
            f"  unknown attribute codes (seen in TOS, missing from catalog): "
            f"{len(report.unknown_codes)}"
        )
        for code in report.unknown_codes:
            print(f"    - {code}")
    elif report.unknown_codes and not verbose:
        print()
        print(
            f"  ({len(report.unknown_codes)} unknown attribute code(s); "
            f"re-run with --verbose to list them)"
        )


_STATION_INFO_ANNOUNCED = False


def _resolved_station_info_path(args):
    """station.info for the missing-attributes audits, resolved not hardcoded.

    Previously both call sites passed ``args.station_info`` straight through, so
    WITHOUT the flag there was no enrichment at all — which is why the
    remediation runbook had to spell out
    ``--station-info data/station_config/station.info.sopac.apr05``, a packaged
    2005 snapshot named by hand in a pipeline whose premise is "no hardcoded
    paths". Now the flag is an override on a normal resolution chain
    (flag → env → cfg → mount → packaged) and the default case reads okada's
    live file over the /D/DATABASE export.

    Announces the chosen copy ONCE per process — the fleet loop calls this per
    station and repeating it 173 times would bury it.

    Returns ``(path_or_None, note_or_None)``. When nothing resolves we do NOT
    stay silent: every suggested height/eccentricity then degrades to the
    catalog default and ``antenna_height`` becomes ``<FILL_VALUE>``, which reads
    as "checked, nothing known". The note is threaded into the report so the
    triage file and the JSON say so too.
    """
    global _STATION_INFO_ANNOUNCED
    from .standards.gamit_station_info import resolve_for_audit

    src, note = resolve_for_audit(getattr(args, "station_info", None))
    if not _STATION_INFO_ANNOUNCED:
        _STATION_INFO_ANNOUNCED = True
        if src is None:
            print(f"⚠️  {note}", file=sys.stderr)
        else:
            print(
                f"{'⚠️  ' if src.is_snapshot else ''}station.info: {src.describe()}",
                file=sys.stderr,
            )
    return (str(src.path), None) if src is not None else (None, note)


def _gated_fleet_marker_id(client, marker: str, predicate):
    """Resolve one fleet marker under ``predicate``; ``None`` when ungated.

    Returning ``None`` is what preserves `tos`'s behaviour: the audit then
    resolves ``name=marker`` itself, exactly as before.
    """
    if predicate is None:
        return None
    from .audit import _resolve_station_entity

    gated = _resolve_station_entity(
        client, name=marker, id_entity=None, predicate=predicate
    )
    return int(gated["id_entity"])


def _run_missing_attributes_fleet(client, args, *, predicate=None) -> int:
    """Read-only missing-attributes survey across every station in stations.cfg.

    Deliberately a SURVEY, not a bulk triage generator. The single-station verb
    exists to produce an action file a human then reviews; fanning that out to
    ~194 stations would produce more proposed writes than anyone can read, and
    the ISAK run proved the per-station judgement is the expensive part (which
    monument covers which occupation, whether a value is a composite, whether a
    device is campaign kit). So ``--all`` answers "how big is this, and of what
    kind", and the per-station verb stays the way anything gets fixed.

    Failures are isolated per station: one unreachable history must not abort a
    survey that takes tens of minutes.
    """
    import json as _json

    from . import audit_fleet_sweep as sweep_mod
    from . import audit_missing_attributes as ama_mod
    from . import history as history_mod

    if getattr(args, "triage_path", None):
        print(
            "--all is a read-only survey and does not write triage files. "
            "Run the per-station verb for the stations you want to fix.",
            file=sys.stderr,
        )
        return 2

    cfg_path = (
        str(args.cfg)
        if getattr(args, "cfg", None)
        else (history_mod.default_station_cfg_path())
    )
    if not cfg_path:
        print(
            "Could not locate stations.cfg. Set GPS_CONFIG_PATH or pass --cfg PATH.",
            file=sys.stderr,
        )
        return 2
    try:
        cfg = sweep_mod.parse_stations_cfg(cfg_path)
    except OSError as e:
        print(f"Could not read stations.cfg ({cfg_path}): {e}", file=sys.stderr)
        return 2

    # IMO fleet only — stations.cfg also carries the global IGS reference
    # sites the processing chain points at. They have no TOS entity, so
    # auditing one is a round-trip that can only report an error.
    markers = sweep_mod.imo_fleet_markers(cfg)
    skipped = len(cfg) - len(markers)
    total = len(markers)
    note = f" ({skipped} IGS reference site(s) skipped)" if skipped else ""
    print(f"surveying {total} station(s) from {cfg_path}{note}", file=sys.stderr)

    rows = []
    by_code: Dict[str, int] = {}
    stale_by_code: Dict[str, int] = {}
    for i, marker in enumerate(markers, 1):
        si_path, si_note = _resolved_station_info_path(args)
        try:
            report = ama_mod.audit_station_missing_attributes(
                client,
                name=marker,
                # Gated per marker. The survey already drops IGS reference
                # sites, which is why BRST never reached it; SOHO is not a
                # reference site and DID reach it, surveying the DOAS gas
                # station 5356 instead of the GPS station 4416.
                id_entity=_gated_fleet_marker_id(client, marker, predicate),
                subtypes=args.subtypes,
                catalog_path=args.catalog,
                suppressions_path=args.suppressions,
                use_suppressions=not args.no_suppressions,
                include_closed=getattr(args, "history", False),
                station_info_path=si_path,
                station_info_note=si_note,
            )
        except Exception as e:  # noqa: BLE001 — isolate per-station failures
            rows.append({"marker": marker, "error": str(e)[:120]})
            print(f"  [{i}/{total}] {marker}: ERROR {str(e)[:80]}", file=sys.stderr)
            continue
        for v in report.violations:
            by_code[v.code] = by_code.get(v.code, 0) + 1
        for s in report.stale_open:
            stale_by_code[s.code] = stale_by_code.get(s.code, 0) + 1
        rows.append(
            {
                "marker": marker,
                "violations": len(report.violations),
                "stale_open": len(report.stale_open),
                "audited_entities": report.audited_entities,
            }
        )
        print(
            f"  [{i}/{total}] {marker}: {len(report.violations)} missing, "
            f"{len(report.stale_open)} open-after-removal",
            file=sys.stderr,
        )

    summary = {
        "stations": total,
        "surveyed": len([r for r in rows if "error" not in r]),
        "errors": len([r for r in rows if "error" in r]),
        "missing_total": sum(r.get("violations", 0) for r in rows),
        "stale_open_total": sum(r.get("stale_open", 0) for r in rows),
        "missing_by_code": dict(sorted(by_code.items(), key=lambda kv: -kv[1])),
        "stale_open_by_code": dict(
            sorted(stale_by_code.items(), key=lambda kv: -kv[1])
        ),
        "stations_with_stale_open": sorted(
            r["marker"] for r in rows if r.get("stale_open")
        ),
    }

    if args.json:
        print(
            _json.dumps(
                {"summary": summary, "stations": rows}, ensure_ascii=False, indent=2
            )
        )
        return 0

    print("")
    print(f"=== surveyed {summary['surveyed']}/{total} station(s)", end="")
    print(f", {summary['errors']} error(s)" if summary["errors"] else "")
    print(f"  missing attributes:  {summary['missing_total']}")
    for code, n in summary["missing_by_code"].items():
        print(f"      {code:26} {n}")
    print(f"  open after removal:  {summary['stale_open_total']}")
    for code, n in summary["stale_open_by_code"].items():
        print(f"      {code:26} {n}")
    if summary["stations_with_stale_open"]:
        print(
            "  stations with open-after-removal: "
            + ", ".join(summary["stations_with_stale_open"])
        )
    return 0


def _missing_attributes_report_to_dict(report):
    """Convert a :class:`StationMissingAttributesReport` to a JSON-serialisable dict."""

    def _violation_dict(v):
        return {
            "id_entity": v.id_entity,
            "subtype": v.subtype,
            "name": v.name,
            "code": v.code,
            "scope": v.scope,
            "suggested_value": v.suggested_value,
            "suggested_date_from": v.suggested_date_from,
        }

    return {
        "kind": "missing-attributes",
        "station_id": report.station_id,
        "station_name": report.station_name,
        "audited_entities": report.audited_entities,
        "devices_skipped": report.devices_skipped,
        "violations": [_violation_dict(v) for v in report.violations],
        "suppressed": [
            {
                **_violation_dict(s.violation),
                "suppressions_path": str(s.suppressions_path),
                "line_no": s.line_no,
            }
            for s in report.suppressed
        ],
        "suppressions_path": (
            str(report.suppressions_path) if report.suppressions_path else None
        ),
        "suppressions_disabled": report.suppressions_disabled,
        "suppressions_errors": [
            {"line_no": e.line_no, "message": e.message, "raw": e.raw}
            for e in report.suppressions_errors
        ],
    }


def _print_missing_attributes_report(report, *, verbose: bool = False):
    """Render a missing-attributes audit report as plain text on stdout.

    Groups violations by entity (station first, then devices) for a
    compact, human-readable layout. ``verbose=True`` shows:

    * a copy-pasteable ``SUPPRESS`` hint per violation
    * the suppressed entries that the file silenced, with file:lineno
      references — the only audit trail of silenced violations
    """
    status = "CLEAN" if not report.has_violations else "VIOLATIONS"
    marker = "✓" if not report.has_violations else "✗"
    name = report.station_name or "?"
    print(f"{marker} Station {name!r} (id_entity={report.station_id}) — {status}")
    print(
        f"  audited entities: {report.audited_entities}  "
        f"(skipped {report.devices_skipped} non-GPS device(s))"
    )
    if report.suppressed_count:
        print(
            f"  suppressed: {report.suppressed_count} entry(ies) via "
            f"{report.suppressions_path}"
        )
    elif report.suppressions_disabled:
        print("  suppressions: disabled (--no-suppressions)")

    if report.violations:
        # Group by entity for the same shape as the triage file.
        station_vios: List = []
        by_device: Dict[int, List] = {}
        entity_meta: Dict[int, tuple] = {}
        for v in report.violations:
            if v.id_entity == report.station_id:
                station_vios.append(v)
            else:
                by_device.setdefault(v.id_entity, []).append(v)
            entity_meta[v.id_entity] = (v.subtype, v.name, v.scope)
        print()
        n_hard = len(report.hard_violations)
        n_rec = len(report.recommended_missing)
        header = f"  flagged ({n_hard} required"
        if n_rec:
            header += f", {n_rec} recommended"
        header += " attribute(s)):"
        print(header)

        def _emit_entity(eid: int, vios: List) -> None:
            subtype, label, _scope = entity_meta[eid]
            label_part = f" {label!r}" if label else ""
            print(f"    {subtype} id_entity={eid}{label_part}")
            for v in vios:
                hint_parts = []
                if v.suggested_value is not None:
                    hint_parts.append(f"suggested: {v.suggested_value!r}")
                else:
                    hint_parts.append("suggested: <FILL_VALUE>")
                if v.suggested_date_from is not None:
                    hint_parts.append(f"date hint: {v.suggested_date_from}")
                hint_str = ", ".join(hint_parts)
                tag = "  [recommended]" if v.severity == "recommended" else ""
                print(f"      · {v.code:24s} ({hint_str}){tag}")
                if verbose:
                    print(f"        suppress: SUPPRESS {v.id_entity} {v.code}")

        if station_vios:
            _emit_entity(report.station_id, station_vios)
        for did in sorted(by_device):
            _emit_entity(did, by_device[did])

    if verbose and report.suppressed:
        print()
        print(f"  suppressed ({len(report.suppressed)} silenced entry(ies)):")
        by_device_s: Dict[int, List] = {}
        entity_meta_s: Dict[int, tuple] = {}
        for s in report.suppressed:
            v = s.violation
            by_device_s.setdefault(v.id_entity, []).append(s)
            entity_meta_s[v.id_entity] = (v.subtype, v.name)
        for eid in sorted(by_device_s):
            subtype, label = entity_meta_s[eid]
            label_part = f" {label!r}" if label else ""
            print(f"    {subtype} id_entity={eid}{label_part}")
            for s in by_device_s[eid]:
                v = s.violation
                print(
                    f"      · {v.code:24s} "
                    f"(suppressed at {s.suppressions_path}:{s.line_no})"
                )


def _visit_coverage_report_to_dict(report):
    """Convert a :class:`StationVisitCoverageReport` to JSON-serialisable dict."""

    def _violation_dict(v):
        return {
            "device_id": v.device_id,
            "device_subtype": v.device_subtype,
            "device_label": v.device_label,
            "event_date": v.event_date,
            "coverage_window_days": v.coverage_window_days,
        }

    return {
        "kind": "visit-coverage",
        "station_id": report.station_id,
        "station_name": report.station_name,
        "since": report.since,
        "coverage_window_days": report.coverage_window_days,
        "audited_events": report.audited_events,
        "violations": [_violation_dict(v) for v in report.violations],
        "suppressed": [
            {
                **_violation_dict(s.violation),
                "suppressions_path": str(s.suppressions_path),
                "line_no": s.line_no,
            }
            for s in report.suppressed
        ],
        "suppressions_path": (
            str(report.suppressions_path) if report.suppressions_path else None
        ),
        "suppressions_disabled": report.suppressions_disabled,
        "suppressions_errors": [
            {"line_no": e.line_no, "message": e.message, "raw": e.raw}
            for e in report.suppressions_errors
        ],
    }


def _print_visit_coverage_report(report, *, verbose: bool = False):
    """Render a visit-coverage audit report as plain text on stdout.

    Groups violations by device. ``verbose=True`` adds a copy-pasteable
    ``SUPPRESS`` hint per violation + lists silenced entries with
    file:lineno references.
    """
    status = "CLEAN" if not report.has_violations else "VIOLATIONS"
    marker = "✓" if not report.has_violations else "✗"
    name = report.station_name or "?"
    print(f"{marker} Station {name!r} (id_entity={report.station_id}) — {status}")
    print(
        f"  window: ±{report.coverage_window_days}d  "
        f"since: {report.since}  "
        f"events audited: {report.audited_events}"
    )
    if report.suppressed_count:
        print(
            f"  suppressed: {report.suppressed_count} entry(ies) via "
            f"{report.suppressions_path}"
        )
    elif report.suppressions_disabled:
        print("  suppressions: disabled (--no-suppressions)")

    if report.violations:
        by_device: Dict[int, List] = {}
        device_meta: Dict[int, tuple] = {}
        for v in report.violations:
            by_device.setdefault(v.device_id, []).append(v)
            device_meta[v.device_id] = (v.device_subtype, v.device_label)
        print()
        print(f"  uncovered events ({len(report.violations)}):")
        for did in sorted(by_device):
            subtype, label = device_meta[did]
            label_part = f" {label!r}" if label else ""
            print(f"    {subtype} id_entity={did}{label_part}")
            for v in by_device[did]:
                print(f"      · {v.event_date}")
                if verbose:
                    print(f"        suppress: SUPPRESS {v.device_id} {v.event_date}")

    if verbose and report.suppressed:
        print()
        print(f"  suppressed ({len(report.suppressed)} silenced entry(ies)):")
        by_device_s: Dict[int, List] = {}
        device_meta_s: Dict[int, tuple] = {}
        for s in report.suppressed:
            v = s.violation
            by_device_s.setdefault(v.device_id, []).append(s)
            device_meta_s[v.device_id] = (v.device_subtype, v.device_label)
        for did in sorted(by_device_s):
            subtype, label = device_meta_s[did]
            label_part = f" {label!r}" if label else ""
            print(f"    {subtype} id_entity={did}{label_part}")
            for s in by_device_s[did]:
                v = s.violation
                print(
                    f"      · {v.event_date} "
                    f"(suppressed at {s.suppressions_path}:{s.line_no})"
                )


def _contact_dates_report_to_dict(report):
    """Convert a :class:`StationContactDatesReport` to JSON-serialisable dict."""

    def _violation_dict(v):
        return {
            "id_relationship": v.id_relationship,
            "id_contact": v.id_contact,
            "contact_label": v.contact_label,
            "role": v.role,
            "per_time_from": v.per_time_from,
        }

    return {
        "kind": "contact-dates",
        "station_id": report.station_id,
        "station_name": report.station_name,
        "audited_relationships": report.audited_relationships,
        "violations": [_violation_dict(v) for v in report.violations],
        "suppressed": [
            {
                **_violation_dict(s.violation),
                "suppressions_path": str(s.suppressions_path),
                "line_no": s.line_no,
            }
            for s in report.suppressed
        ],
        "suppressions_path": (
            str(report.suppressions_path) if report.suppressions_path else None
        ),
        "suppressions_disabled": report.suppressions_disabled,
        "suppressions_errors": [
            {"line_no": e.line_no, "message": e.message, "raw": e.raw}
            for e in report.suppressions_errors
        ],
    }


def _print_contact_dates_report(report, *, verbose: bool = False):
    """Render a contact-dates audit report as plain text on stdout."""
    status = "CLEAN" if not report.has_violations else "VIOLATIONS"
    marker = "✓" if not report.has_violations else "✗"
    name = report.station_name or "?"
    print(f"{marker} Station {name!r} (id_entity={report.station_id}) — {status}")
    print(f"  relationships audited: {report.audited_relationships}")
    if report.suppressed_count:
        print(
            f"  suppressed: {report.suppressed_count} entry(ies) via "
            f"{report.suppressions_path}"
        )
    elif report.suppressions_disabled:
        print("  suppressions: disabled (--no-suppressions)")

    if report.violations:
        print()
        print(f"  migration-artifact dates ({len(report.violations)}):")
        for v in report.violations:
            label = f" {v.contact_label!r}" if v.contact_label else ""
            role = f" role={v.role}" if v.role else ""
            print(f"    rel {v.id_relationship} — contact {v.id_contact}{label}{role}")
            print(f"      · per_time_from = {v.per_time_from}  → backdate to `start`")
            if verbose:
                print(f"        suppress: SUPPRESS {v.id_relationship}")

    if verbose and report.suppressed:
        print()
        print(f"  suppressed ({len(report.suppressed)} silenced entry(ies)):")
        for s in report.suppressed:
            v = s.violation
            print(
                f"    rel {v.id_relationship} (per_time_from={v.per_time_from}) "
                f"— suppressed at {s.suppressions_path}:{s.line_no}"
            )


def _station_report_to_dict(report):
    """Convert a :class:`StationAuditReport` to a JSON-serialisable dict."""
    return {
        "kind": "station",
        "id_entity": report.id_entity,
        "name": report.name,
        "subtype": report.subtype,
        "is_real_station": report.is_real_station,
        "open_children_by_subtype": {
            subtype: [_join_to_dict(j) for j in joins]
            for subtype, joins in report.open_children_by_subtype.items()
        },
        "invariant_I2_ok": report.invariant_I2_ok,
        "invariant_violations": list(report.invariant_violations),
        "completeness_warnings": list(report.completeness_warnings),
    }


def _join_to_dict(join):
    if join is None:
        return None
    return {
        "id_entity_parent": join.id_entity_parent,
        "id_entity_child": join.id_entity_child,
        "parent_name": join.parent_name,
        "child_subtype": join.child_subtype,
        "time_from": join.time_from,
        "time_to": join.time_to,
    }


def _fleet_gap_report_to_dict(report, *, top=None):
    """Convert a :class:`history.FleetGapReport` to a JSON-serialisable dict.

    Honors ``top`` by trimming the device list to the N rows with the
    longest gaps (rows are pre-sorted by max-gap descending).

    When the report was built with ``with_timelines=True``, each device
    dict carries a ``timeline`` field with its complete join history;
    otherwise that field is ``None``.
    """
    devices = report.devices if top is None else report.devices[: max(top, 0)]
    return {
        "kind": "fleet-gaps",
        "min_days": report.min_days,
        "build": {
            "parents_walked": report.parents_walked,
            "parents_failed": report.parents_failed,
            "total_joins": report.total_joins,
            "total_devices": report.total_devices,
        },
        "summary": {
            "devices_with_gaps": report.devices_with_gaps,
            "gap_count": report.gap_count,
            "truly_orphan": report.orphan_count,
            "rows_returned": len(devices),
        },
        "parent_names": {
            str(pid): name for pid, name in sorted(report.parent_names.items())
        },
        "devices": [
            {
                "id_entity": d.id_entity,
                "subtype": d.subtype,
                "serial": d.serial,
                "model": d.model,
                "is_truly_orphan": d.is_truly_orphan,
                "last_parent_id": d.last_parent_id,
                "last_parent_name": d.last_parent_name,
                "max_gap_days": d.max_gap_days,
                "gaps": [
                    {
                        "after_parent": g.after.id_entity_parent,
                        "before_parent": g.before.id_entity_parent,
                        "time_from": g.time_from,
                        "time_to": g.time_to,
                        "duration_days": g.duration_days,
                    }
                    for g in d.gaps
                ],
                "timeline": _embedded_timeline_to_dict(d.timeline, report.parent_names),
            }
            for d in devices
        ],
    }


def _embedded_timeline_to_dict(timeline, parent_names):
    """Render an embedded DeviceTimelineReport as a dict, or None.

    Used by the fleet-gaps `--with-timelines` JSON path. Excludes the
    redundant id_entity/subtype/serial/model fields (they're already on
    the surrounding device row) — the embedded view is just the joins
    + every gap, which is what the headline row doesn't carry.
    """
    if timeline is None:
        return None
    return {
        "is_currently_attached": timeline.is_currently_attached,
        "joins": [
            {
                "id_entity_connection": j.id_entity_connection,
                "id_entity_parent": j.id_entity_parent,
                "parent_name": parent_names.get(j.id_entity_parent),
                "time_from": j.time_from,
                "time_to": j.time_to,
                "is_open": j.is_open,
            }
            for j in timeline.joins
        ],
        "all_gaps": [
            {
                "after_parent": g.after.id_entity_parent,
                "before_parent": g.before.id_entity_parent,
                "time_from": g.time_from,
                "time_to": g.time_to,
                "duration_days": g.duration_days,
            }
            for g in timeline.gaps
        ],
    }


def _print_fleet_gap_report(report, *, top=None, verbose: bool = False):
    """Render a fleet-gap report as plain text on stdout.

    Layout: header counts, gap-bearing rows (one line per device, with
    the longest gap inline), then a separate truly-orphan section.
    ``verbose=True`` lists every gap on every gap-bearing device, not
    just the longest. ``top`` trims the gap-bearing rows; orphans are
    always shown in full when present.
    """
    print(
        f"Fleet gap report — min duration {report.min_days:g} days "
        f"(walked {report.parents_walked} parents, "
        f"{report.parents_failed} failed; "
        f"{report.total_joins} joins / {report.total_devices} devices indexed)"
    )

    gap_rows = [d for d in report.devices if d.gaps]
    orphan_rows = [d for d in report.devices if d.is_truly_orphan and not d.gaps]
    print(
        f"  {report.devices_with_gaps} device(s) with gaps ≥{report.min_days:g}d, "
        f"{report.gap_count} gap(s) total"
    )
    if report.orphan_count:
        print(
            f"  {report.orphan_count} device(s) truly orphan (joins exist, none open)"
        )
    print()

    shown_gap_rows = gap_rows if top is None else gap_rows[: max(top, 0)]
    if shown_gap_rows:
        suffix = (
            f" (top {len(shown_gap_rows)} of {len(gap_rows)})"
            if top is not None and len(shown_gap_rows) < len(gap_rows)
            else ""
        )
        print(f"Gaps{suffix}:")
        for d in shown_gap_rows:
            _print_fleet_gap_row(d, verbose=verbose, parent_names=report.parent_names)
    elif gap_rows:
        # `top=0` edge case
        print(f"Gaps: (suppressed by --top {top})")

    if orphan_rows:
        print()
        print("Truly orphan:")
        for d in orphan_rows:
            _print_fleet_orphan_row(d)

    if not gap_rows and not orphan_rows:
        print("No gaps or orphans matched the current filters.")


def _fmt_device_label(d) -> str:
    """Format the leading id/serial/model/subtype block for one device row."""
    serial = d.serial or "?"
    model = d.model or "?"
    subtype = d.subtype or "?"
    return f"id={d.id_entity:<6d} SN {serial:<14s} {model:<18s} {subtype}"


def _fmt_gap(g) -> str:
    """Format a single Gap as ``Nd  from → to  (parent → parent)``."""
    return (
        f"{g.duration_days:>6.0f}d  "
        f"{g.time_from} → {g.time_to}  "
        f"(parent {g.after.id_entity_parent} → {g.before.id_entity_parent})"
    )


def _print_fleet_gap_row(d, *, verbose: bool, parent_names=None) -> None:
    label = _fmt_device_label(d)
    gaps = sorted(d.gaps, key=lambda g: -g.duration_days)
    show_block = verbose or len(gaps) == 1 or d.timeline is not None
    if show_block:
        print(f"  {label}")
        for g in gaps:
            print(f"      {_fmt_gap(g)}")
    else:
        # Headline: one line per device, longest gap inline; mention overflow.
        print(f"  {label}  {_fmt_gap(gaps[0])}  (+{len(gaps) - 1} more)")
    if d.timeline is not None:
        _print_embedded_timeline(d.timeline, parent_names or {})


def _print_embedded_timeline(timeline, parent_names):
    """Render the embedded join history under a fleet-gap row.

    ``parent_names`` is the report-level dict from
    :func:`scan_fleet_gaps`; entries not in it fall back to ``?``.
    """
    joins = timeline.joins
    if not joins:
        print("      (no joins indexed — device unreachable from any walked parent)")
        return
    print(f"      Full history — {len(joins)} join(s):")
    gap_by_after_id: Dict[int, Any] = {id(g.after): g for g in timeline.gaps}
    for i, j in enumerate(joins, 1):
        kind = "open  " if j.is_open else "closed"
        pname = parent_names.get(j.id_entity_parent) or "?"
        end = j.time_to if j.time_to is not None else "—"
        print(
            f"        {i:2d}. [{kind}] {j.time_from} → {end}   "
            f"parent={j.id_entity_parent} ({pname})"
        )
        g = gap_by_after_id.get(id(j))
        if g is not None:
            print(f"              ⚠ gap of {g.duration_days:.0f}d before next join")


def _print_fleet_orphan_row(d) -> None:
    label = _fmt_device_label(d)
    if d.last_parent_id is not None:
        parent = d.last_parent_name or "?"
        tail = f"last at {parent!r} (id_entity={d.last_parent_id})"
    else:
        tail = "no closed-join history available"
    print(f"  {label}  {tail}")


def _timelines_report_to_dict(report):
    """Convert a :class:`history.TimelinesReport` to a JSON-serialisable dict."""
    return {
        "kind": "timeline",
        "build": {
            "parents_walked": report.parents_walked,
            "parents_failed": report.parents_failed,
            "total_joins": report.total_joins,
            "total_devices": report.total_devices,
        },
        "parent_names": {
            str(pid): name for pid, name in sorted(report.parent_names.items())
        },
        "timelines": [
            {
                "id_entity": t.id_entity,
                "subtype": t.subtype,
                "serial": t.serial,
                "model": t.model,
                "is_currently_attached": t.is_currently_attached,
                "is_truly_orphan": t.is_truly_orphan,
                "joins": [
                    {
                        "id_entity_connection": j.id_entity_connection,
                        "id_entity_parent": j.id_entity_parent,
                        "parent_name": report.parent_names.get(j.id_entity_parent),
                        "time_from": j.time_from,
                        "time_to": j.time_to,
                        "is_open": j.is_open,
                    }
                    for j in t.joins
                ],
                "gaps": [
                    {
                        "after_parent": g.after.id_entity_parent,
                        "before_parent": g.before.id_entity_parent,
                        "time_from": g.time_from,
                        "time_to": g.time_to,
                        "duration_days": g.duration_days,
                    }
                    for g in t.gaps
                ],
            }
            for t in report.timelines
        ],
    }


def _print_timelines_report(report):
    """Render a TimelinesReport as plain text on stdout.

    One block per device: header (id / subtype / serial / model / state),
    then a numbered list of every join in chronological order, with the
    gap before each non-first join annotated inline.
    """
    print(
        f"Timeline lookup — walked {report.parents_walked} parents, "
        f"{report.parents_failed} failed; "
        f"{report.total_joins} joins / {report.total_devices} devices indexed"
    )
    for t in report.timelines:
        print()
        _print_one_timeline(t, report.parent_names)


def _print_one_timeline(t, parent_names):
    subtype = t.subtype or "?"
    serial = t.serial or "?"
    model = t.model or "?"
    state_bits = []
    if t.is_currently_attached:
        state_bits.append("currently attached")
    if t.is_truly_orphan:
        state_bits.append("truly orphan (no open join)")
    if not state_bits:
        state_bits.append("no joins indexed" if not t.joins else "state unknown")
    state = "; ".join(state_bits)
    print(
        f"Device id={t.id_entity}  SN {serial!r}  model {model!r}  {subtype}  — {state}"
    )

    if not t.joins:
        print("  (no joins in the walked parent set — device unreachable)")
        return

    print(f"  History — {len(t.joins)} join(s):")
    gap_by_after_id: Dict[int, Any] = {id(g.after): g for g in t.gaps}
    for i, j in enumerate(t.joins, 1):
        kind = "open  " if j.is_open else "closed"
        pname = parent_names.get(j.id_entity_parent) or "?"
        end = j.time_to if j.time_to is not None else "—"
        print(
            f"    {i:2d}. [{kind}] {j.time_from} → {end}   "
            f"parent={j.id_entity_parent} ({pname})"
        )
        g = gap_by_after_id.get(id(j))
        if g is not None:
            print(
                f"          ⚠ gap of {g.duration_days:.0f}d before next join "
                f"({g.time_from} → {g.time_to})"
            )


def _orphan_scan_to_dict(scan):
    """Convert an :class:`OrphanScanResult` to a JSON-serialisable dict."""
    return {
        "kind": "orphans",
        "subtype": scan.subtype,
        "models_searched": list(scan.models_searched),
        "total_audited": scan.total_audited,
        "violation_count": scan.violation_count,
        "orphan_reports": [_device_report_to_dict(r) for r in scan.orphan_reports],
    }


def _print_orphan_scan(scan, *, verbose: bool = False):
    """Render an orphan-scan summary as plain text on stdout.

    Default: one row per orphan. ``verbose=True`` prepends a paragraph
    explaining what an I1 orphan is and how to fix one (shared preamble
    covers every row, since they're all the same violation type).
    """
    from . import audit as audit_mod

    print(
        f"Scanned {scan.total_audited} {scan.subtype} devices "
        f"(models: {', '.join(scan.models_searched)}) — "
        f"{scan.violation_count} I1 violation(s)."
    )
    if not scan.orphan_reports:
        print("  (no orphans found)")
        return
    if verbose:
        print()
        print(audit_mod.orphan_scan_preamble())
        print()
        print("Orphans:")
    for r in scan.orphan_reports:
        serial = r.serial or "?"
        if r.current_parent_id is None:
            tail = "no current parent in TOS"
        else:
            tail = (
                f"last at {r.current_parent_name!r} (id_entity={r.current_parent_id})"
            )
        print(f"  ✗ id_entity={r.id_entity} SN {serial}  {tail}")
    if not verbose:
        print()
        print("(run with --verbose for what this means and how to fix)")


def _print_device_report(report, *, verbose: bool = False):
    """Render a device audit report as plain text on stdout.

    Default: header + structural lines + short tagged violation strings.
    ``verbose=True`` appends a three-block explainer (What this means /
    Expected state / To fix).
    """
    from . import audit as audit_mod

    serial = report.serial or "?"
    if report.current_parent_id is None:
        parent = "<none>"
    else:
        subtype_tag = (
            f", {report.current_parent_subtype}"
            if report.current_parent_subtype
            else ""
        )
        parent = (
            f"id_entity={report.current_parent_id} "
            f"({report.current_parent_name!r}{subtype_tag})"
        )
    status = "I1 OK" if report.invariant_I1_ok else "I1 VIOLATION"
    marker = "✓" if report.invariant_I1_ok else "✗"
    print(
        f"{marker} Device {report.subtype} SN {serial} "
        f"(id_entity={report.id_entity}) — {status}"
    )
    print(f"  current parent: {parent}")
    if not report.open_joins:
        print("  open joins: <none>")
    elif len(report.open_joins) == 1:
        j = report.open_joins[0]
        end = j.time_to or "present"
        print(f"  open join: {j.time_from} → {end}")
    else:
        print(f"  open joins: {len(report.open_joins)} (I1 violation)")
        for j in report.open_joins:
            end = j.time_to or "present"
            print(f"    - {j.time_from} → {end}")
    for v in report.invariant_violations:
        print(f"  · {v}")
    if report.invariant_violations:
        if verbose:
            print()
            print(audit_mod.explain_device_violations(report))
        else:
            print()
            print("  (run with --verbose for what this means and how to fix)")


def _print_station_report(report, *, verbose: bool = False):
    """Render a station audit report as plain text on stdout.

    Default: header + open-children list + short violation/warning strings.
    ``verbose=True`` appends a three-block explainer for I2 violations.
    """
    from . import audit as audit_mod

    subtype_tag = f", {report.subtype}" if report.subtype else ""
    if not report.is_real_station:
        # Warehouse-style entity (e.g. B9 - Kjallari - Jörð). I2 doesn't
        # apply — render an inventory listing instead. No violation marker.
        print(
            f"📦 Inventory at {report.name!r} "
            f"(id_entity={report.id_entity}{subtype_tag})"
        )
        if not report.open_children_by_subtype:
            print("  (no open children)")
        else:
            counts = {k: len(v) for k, v in report.open_children_by_subtype.items()}
            total = sum(counts.values())
            print(f"  {total} open device(s):")
            for st in sorted(counts):
                print(f"    {st:14s} {counts[st]}")
            if verbose:
                print()
                print("  detail:")
                for st in sorted(report.open_children_by_subtype):
                    for j in report.open_children_by_subtype[st]:
                        print(
                            f"    {st:14s} id_entity={j.id_entity_child} "
                            f"from {j.time_from}"
                        )
        return

    status = "I2 OK" if report.invariant_I2_ok else "I2 VIOLATION"
    marker = "✓" if report.invariant_I2_ok else "✗"
    print(
        f"{marker} Station {report.name!r} "
        f"(id_entity={report.id_entity}{subtype_tag}) — {status}"
    )
    if not report.open_children_by_subtype:
        print("  (no open children)")
    else:
        print("  open children:")
        for subtype in sorted(report.open_children_by_subtype):
            joins = report.open_children_by_subtype[subtype]
            for j in joins:
                print(
                    f"    {subtype:14s} id_entity={j.id_entity_child} "
                    f"from {j.time_from}"
                )
    for v in report.invariant_violations:
        print(f"  · {v}")
    for w in report.completeness_warnings:
        print(f"  ⚠ {w}")
    if report.invariant_violations:
        if verbose:
            print()
            print(audit_mod.explain_station_violations(report))
        else:
            print()
            print("  (run with --verbose for what this means and how to fix)")


class SearchUsage(ValueError):
    """A ``tos search`` usage error: a bad expression, selector or flag
    (the command exits 2 with this message)."""


@dataclass
class SearchQuery:
    """What a ``tos search`` command line asks for, before any fetch."""

    predicates: list
    show_codes: list
    coord_frames: list
    show_order: list
    device_must: list
    device_must_not: list


def _search_query(args, profile, _prog) -> SearchQuery:
    """The predicates, --show selectors and device specs of parsed
    ``tos search`` arguments.

    Raises:
        SearchUsage: a bad expression, selector, device spec or date, or a
            selector the profile does not curate.
    """
    from . import search as search_mod

    # ---- Build predicates ----------------------------------------------
    predicates = []
    show_codes = []
    coord_frames = []
    show_order = []
    try:
        for expr in args.expressions:
            for part in search_mod.split_expression_list(expr):
                predicates.append(search_mod.parse_expression(part))
        # --show takes the same selector grammar as an expression's LHS.
        # Validate here so an unknown namespace is a usage error rather
        # than an empty column. The 'coord.' namespace is projection-only
        # and expands to a frame's three axes, so it is intercepted here
        # rather than handed to parse_selector (which would reject it).
        for entry in args.show or []:
            # Attribute codes never contain a comma, so splitting is safe
            # and lets --show take a list the way the sketch wanted.
            for raw in entry.split(","):
                raw = raw.strip()
                if not raw:
                    continue
                frame = search_mod.parse_coord_selector(raw)
                if frame is not None:
                    if not frame:
                        raise ValueError(
                            f"selector {raw!r} has no frame after 'coords.'"
                        )
                    search_mod.coord_frame(frame)  # validates; raises KeyError
                    if frame not in coord_frames:
                        coord_frames.append(frame)
                    show_order.append(("coord", frame))
                    continue
                namespace, code = search_mod.parse_selector(raw)
                show_codes.append(f"{namespace}.{code}" if namespace else code)
                if namespace is None:
                    if code in ("marker", "name"):
                        show_order.append((code,))
                    else:
                        show_order.append(("attr", code))
                elif namespace == search_mod.VISIT_NAMESPACE:
                    show_order.append(("visit", code))
                elif namespace == search_mod.CONTACT_NAMESPACE:
                    show_order.append(("contact", code))
                else:
                    show_order.append(("device", namespace, code))
    except ValueError as exc:
        raise SearchUsage(f"{_prog} search: {exc}")
    except KeyError as exc:
        raise SearchUsage(f"{_prog} search: {exc}")
    except ImportError as exc:
        raise SearchUsage(
            f"{_prog} search: --show coord.* needs the geofunc package "
            f"({exc}); it is not installed"
        )

    # ---- Profile gate -----------------------------------------------------
    # Refuse anything the discipline does not curate, rather than silently
    # answering a question about a field nobody maintains for it.
    if profile is not None:
        offenders = [
            (p.namespace, p.code, p.selector)
            for p in predicates
            if p.namespace
            not in (search_mod.VISIT_NAMESPACE, search_mod.CONTACT_NAMESPACE)
            and not profile.allows(p.namespace, p.code)
        ] + [
            (ns, code, raw)
            for raw in show_codes
            for ns, code in [search_mod.parse_selector(raw)]
            if ns not in (search_mod.VISIT_NAMESPACE, search_mod.CONTACT_NAMESPACE)
            and not profile.allows(ns, code)
        ]
        if offenders:
            raise SearchUsage(
                "\n".join(
                    f"{_prog} search: {_profile_reject(profile, ns, code, raw)}"
                    for ns, code, raw in offenders
                )
            )

    predicates.extend(search_mod.sugar_predicates(args))
    for org in args.owner or []:
        predicates.append(
            search_mod.Predicate(
                "owner", "~", org, namespace=search_mod.CONTACT_NAMESPACE
            )
        )
    for org in args.no_owner or []:
        predicates.append(
            search_mod.Predicate(
                "owner", "!~", org, namespace=search_mod.CONTACT_NAMESPACE
            )
        )

    # Scope: ONLY a profile pins a subtype. Plain `tos search` is the entity
    # layer and is deliberately unconstrained — it predates `tosGPS search`,
    # which now owns the GPS pin, and keeping a silent 'subtype = GPS stöð'
    # here made the layer split untrue: the doc called this the general fleet
    # query while it answered only about 217 of 443 geophysical entities.
    if profile is not None:
        # A profile PINS the subtype: 'tosGPS search' answering about SIL
        # stations would make the tool's name a lie. An explicit subtype
        # expression is refused rather than quietly overridden.
        explicit = [p for p in predicates if p.code == "subtype"]
        conflicting = [
            p
            for p in explicit
            if search_mod.norm_value(p.value) != search_mod.norm_value(profile.subtype)
            or p.op != "="
        ]
        if conflicting:
            raise SearchUsage(
                f"{_prog} search: tos{profile.name} is pinned to "
                f"'subtype = {profile.subtype}' — drop "
                f"{conflicting[0].describe()!r}, or use plain 'tos search' "
                "to query other station types."
            )
        if not explicit:
            predicates.insert(0, search_mod.Predicate("subtype", "=", profile.subtype))

    # ---- Build device specs ---------------------------------------------
    device_must, device_must_not = [], []
    try:
        if args.receiver is not None:
            device_must.append(
                search_mod.parse_device_spec(f"receiver:{args.receiver}", negate=False)
            )
        if args.no_receiver:
            device_must_not.append(
                search_mod.parse_device_spec("receiver:any", negate=True)
            )
        for raw in args.device or []:
            device_must.append(search_mod.parse_device_spec(raw))
        for raw in args.no_device or []:
            device_must_not.append(search_mod.parse_device_spec(raw, negate=True))
    except ValueError as exc:
        raise SearchUsage(f"{_prog} search: {exc}")

    # ---- Time mode -------------------------------------------------------
    if args.at and args.history:
        raise SearchUsage(
            f"{_prog} search: --at and --history are mutually exclusive (--at picks "
            "ONE instant, --history spans them all)"
        )
    if args.at and not _is_iso_day(args.at):
        raise SearchUsage(
            f"{_prog} search: --at {args.at!r} is not a valid YYYY-MM-DD date"
        )

    return SearchQuery(
        predicates, show_codes, coord_frames, show_order, device_must, device_must_not
    )


def _search_parser(_prog: str = "tos") -> argparse.ArgumentParser:
    """The ``tos search`` argument parser (``_prog``: tos, tosGPS, …)."""
    p = argparse.ArgumentParser(
        prog=f"{_prog} search",
        description=(
            "Search the TOS fleet by station attributes and devices.\n\n"
            "DEFAULT SCOPE: none. 'tos search' is the entity layer and spans\n"
            "every subtype in the domain (443 geophysical entities across 17\n"
            "subtypes, not just the 217 GPS stations). Narrow it with\n"
            "'subtype = GPS stöð' or 'subtype = [GPS stöð, SIL stöð, ...]';\n"
            "'--domain' selects geophysical (default) / meteorological /\n"
            "hydrological.\n\n"
            "For GPS work use 'tosGPS search', which pins 'subtype = GPS stöð'\n"
            "and refuses attributes the GPS group does not curate. That pin is\n"
            "why this command no longer carries one.\n\n"
            "ATTRIBUTE EXPRESSIONS (positional, repeatable, AND-ed):\n"
            "  'code = value'    equality (case-insensitive; já/nei fold\n"
            "                    onto true/false)\n"
            "  'code != value'   not equal (absent value also satisfies !=)\n"
            "  'code ~ text'     text match (see PATTERNS below)\n"
            "  'code !~ text'    negated text match\n"
            "  'code = null'     attribute absent / no open period\n"
            "  'code != null'    attribute present\n"
            "  'code = [a, b]'   value is one of a, b (in-list)\n"
            "  'code != [a, b]'  value is none of a, b\n"
            "  'code = all'      match everything (lifts a scope filter)\n"
            "\n"
            "PATTERNS (the ~ and !~ operators only; = stays exact):\n"
            "  plain text        substring, as always ('marker ~ ve')\n"
            "  * ? [ ]           glob, FULLY ANCHORED — 'marker ~ HVE*' is\n"
            "                    starts-with, not contains. Wrap in stars\n"
            "                    for substring: 'name ~ *vík*'\n"
            "  re:PATTERN        regex, unanchored ('name ~ re:vík|dal')\n"
            "A term is never treated as a regex unless it says 're:', so\n"
            "'name ~ a.b' still means a literal a.b.\n"
            "\n"
            "SELECTORS: a bare code addresses a station attribute. A dotted\n"
            "selector addresses an attribute of a currently-joined device:\n"
            "  receiver.firmware_version   the station's GNSS receiver\n"
            "  antenna.serial_number\n"
            "  *.model                     a device of any subtype\n"
            "The namespace takes the same aliases as --device TYPE:MODEL.\n"
            "Selectors work in expressions AND in --show:\n"
            "  tos search --receiver polarx5 \\\n"
            "      --show receiver.firmware_version,receiver.software_version\n"
            "  tos search 'receiver.firmware_version ~ 5.7*'\n"
            "A device selector triggers the per-station device walk, so it\n"
            "costs what --receiver / --device cost. Narrow with station\n"
            "predicates first — they prune the fleet BEFORE the walk.\n"
            "Aggregation is existential: a station matches when ANY device\n"
            "in the namespace satisfies the predicate, so on a two-receiver\n"
            "station 'receiver.firmware_version != 5.7.0' means 'has a\n"
            "receiver that is not on 5.7.0'. Every device in the namespace\n"
            "contributes to a --show cell, comma-joined.\n"
            "\n"
            "VISIT SELECTORS (vitjanir — the visit/maintenance records):\n"
            "  visit.work ~ TEXT     a visit whose work note matches\n"
            "  visit.comment ~ TEXT  ... comment ...\n"
            "  visit.remaining ~ TEXT ... remaining ...\n"
            "  visit.all ~ TEXT      ANY of work/comment/remaining matches\n"
            "                       (aliases: visit.any, visit.text)\n"
            "  visit.type = remote   maintenance_type (on_site / remote)\n"
            "  visit.participants ~ EMAIL  participants or resolved name\n"
            "A visit predicate is existential over the station's visits, but\n"
            "the NEGATED operators are universal — the cross-check shape:\n"
            "  tos search --epos 'visit.all ~ \"TOS reviewed\"'   # onboarded\n"
            "  tos search --epos 'visit.all !~ \"TOS reviewed\"'  # still to do\n"
            "  tos search 'visit.type = remote' 'visit.participants ~ bgo'\n"
            "Multiple POSITIVE visit predicates group onto ONE visit\n"
            "('visit.work ~ TOS' 'visit.type = remote' = a remote visit\n"
            "whose work matches). Text ops take the same patterns as ~\n"
            "elsewhere (substring / glob / re:). A visit selector walks\n"
            "the vitjun list — one call per station, after station\n"
            "predicates have pruned the fleet.\n"
            "\n"
            "CONTACT SELECTORS (owner / operator / data-owner organisations):\n"
            "  contact.owner ~ TEXT       owner org (Eigandi stöðvar) matches\n"
            "  contact.operator ~ TEXT    operator org (Rekstraraðili)\n"
            "  contact.data_owner ~ TEXT  data-owner org (Eigandi gagna)\n"
            "  contact.organization ~ TEXT any contact's organisation\n"
            "  contact.name / contact.email  ... name / email ...\n"
            "The owner org is the CONTACT role, NOT the 'owner' attribute "
            "(which only carries IMO/Cambridge/Czech/ÍSOR) — so exclude the "
            "IES stations with 'contact.owner !~ Háskóli' or "
            "--no-owner Háskóli. A contact selector walks the contact list.\n"
            "\n"
            "Expressions test the currently-open attribute period — the\n"
            "value the TOS UI's Eigindi panel shows today.\n"
            "\n"
            "DEVICE SPECS (currently-joined devices — the Tæki tengd stöð\n"
            "panel):\n"
            "  --receiver MODEL   has a receiver whose model contains MODEL\n"
            "  --device TYPE:MODEL\n"
            "                     has a device of TYPE (receiver, antenna,\n"
            "                     radome, monument, modem, sim, router) with\n"
            "                     model substring MODEL; 'any' = any model.\n"
            "  --no-receiver / --no-device ...\n"
            "                     negated forms (must NOT have)\n"
            "\n"
            "Device filters cost one history walk per surviving station\n"
            "(~1 + N_children HTTP calls each; a fleet-wide device filter\n"
            "takes ~30-60 s — progress is printed to stderr).\n"
            "\n"
            "EXAMPLES\n"
            "  tos search --epos\n"
            "  tos search --no-epos --markers-only\n"
            "  tos search --active-gps --no-receiver   # operational fleet\n"
            "                                          # missing receivers\n"
            "  tos search --discontinued --markers-only  # ended stations\n"
            "  tos search --continuous --no-ice          # continuous bedrock\n"
            "  tos search --campaign --markers-only       # campaign sites\n"
            "  tos search 'in_network_epos = true' 'subtype = GPS stöð'\n"
            "  tos search 'subtype = SIL stöð'            # non-GPS type\n"
            "  tos search 'subtype = [GPS stöð, SIL stöð]'  # multiple types\n"
            "  tos search --markers-only                  # every type (default)\n"
            "  tos search 'iers_domes_number != null'\n"
            "  tos search --epos --receiver polarx5 --show iers_domes_number\n"
            "  tos search --device router:any --device sim:any\n"
            "  tos search --no-receiver --markers-only   # fleet hygiene\n"
            "  tos search --json --epos > epos.json\n"
            "  tos search --epos 'visit.all ~ \"TOS reviewed\"'   # onboarded\n"
            "  tos search --epos 'visit.all !~ \"TOS reviewed\"'  # still to do\n"
            "  tos search 'visit.type = remote' 'visit.participants ~ bgo'\n"
            "  tos search 'visit.remaining != null'    # stations with open items\n"
            "  tos search 'visit.work ~ re:TOS (reviewed|corrected)'\n"
            "  tos search --epos 'contact.owner !~ Háskóli'  # exclude IES\n"
            "  tos search --no-owner Háskóli                # same, as a flag\n"
            "  tos search --owner Cambridge                 # only Cambridge-owned\n"
            "\n"
            "DISCOVERY (before writing a predicate):\n"
            "  tos search --attribute-list          # what codes exist\n"
            "  tos search --attribute continuity --allowed-values\n"
            "                                      # what values it takes\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "expressions",
        nargs="*",
        metavar="EXPRESSION",
        help=(
            "Attribute predicate 'code OP value' (OP = != ~ !~), "
            "repeatable, AND-ed. See examples above."
        ),
    )
    p.add_argument(
        "--epos",
        action="store_true",
        help="Sugar for 'in_network_epos = true'.",
    )
    p.add_argument(
        "--no-epos",
        action="store_true",
        help="Sugar for 'in_network_epos != true' (absent also counts).",
    )
    p.add_argument(
        "--active-gps",
        action="store_true",
        help=(
            "Sugar for the operational IMO GNSS fleet: 'subtype = GPS stöð' "
            "'date_end = null' 'geological_characteristic != ice' "
            "'continuity = continuous'. Composes with every other "
            "flag/expression. NOTE this carries its own subtype pin, so it "
            "is far narrower than a bare 'tos search', which spans every "
            "subtype in the domain."
        ),
    )
    p.add_argument(
        "--discontinued",
        action="store_true",
        help="Sugar for 'date_end != null' (station has an end date).",
    )
    p.add_argument(
        "--continuous",
        action="store_true",
        help=(
            "Sugar for 'continuity = continuous' (strict: Samfella recorded "
            "AND continuous; unrecorded does not pass)."
        ),
    )
    p.add_argument(
        "--campaign",
        action="store_true",
        help="Sugar for 'continuity = campaign'.",
    )
    p.add_argument(
        "--no-ice",
        action="store_true",
        help=(
            "Sugar for 'geological_characteristic != ice' (excludes glacier "
            "sites; stations with unrecorded geology still pass)."
        ),
    )
    p.add_argument(
        "--receiver",
        metavar="MODEL",
        help="Has a receiver (gnss_receiver) whose model contains MODEL.",
    )
    p.add_argument(
        "--no-receiver",
        action="store_true",
        help="Has no receiver among its currently-joined devices.",
    )
    p.add_argument(
        "--device",
        action="append",
        default=None,
        metavar="[TYPE:]MODEL",
        help=(
            "Has a currently-joined device matching TYPE:MODEL (substring,\n"
            "'any' = wildcard). TYPE: receiver, antenna, radome, monument,\n"
            "modem, sim, router. Repeatable (AND)."
        ),
    )
    p.add_argument(
        "--no-device",
        action="append",
        default=None,
        metavar="[TYPE:]MODEL",
        help="Negated --device (must NOT have). Repeatable (AND).",
    )
    p.add_argument(
        "--owner",
        action="append",
        default=None,
        metavar="ORG",
        help=(
            "Owner contact's organisation contains ORG (substring) — sugar "
            "for 'contact.owner ~ ORG'. The owner org is the CONTACT role "
            "(Eigandi stöðvar), not the 'owner' attribute. Repeatable (AND)."
        ),
    )
    p.add_argument(
        "--no-owner",
        action="append",
        default=None,
        metavar="ORG",
        help=(
            "Negated --owner (owner org does NOT contain ORG) — sugar for "
            "'contact.owner !~ ORG'. Use to EXCLUDE an agency, e.g. "
            "--no-owner Háskóli for the IES stations."
        ),
    )
    p.add_argument(
        "--show",
        action="append",
        default=None,
        metavar="SELECTOR",
        help=(
            "Columns to project. When --show is given, ONLY these columns "
            "(plus the fixed MARKER/NAME) are rendered — predicate codes "
            "are NOT auto-projected, so add any filter value you want to "
            "see (e.g. --show coord.wgs84,in_network_epos). Repeatable and "
            "comma-separated; same selector grammar as expressions: bare "
            "attribute, device selectors (receiver.X), contact.*, visit.*, "
            "and coords.<frame> (one geofunc frame → three columns, e.g. "
            "--show coords.itrf2008 → ITRF2008.X/.Y/.Z): wgs84 (lon/lat/h), "
            "itrf2008/itrf2014/itrf2020 (X/Y/Z ECEF), isn93/isn2004/isn2016 "
            "(E/N Lambert). TOS lat/lon/altitude are treated as WGS 84; "
            "'coord.' is an accepted alias."
        ),
    )
    p.add_argument(
        "--only",
        action="store_true",
        help=(
            "Without --show: suppress the auto-projected predicate columns "
            "(e.g. 'tos search --epos --only' lists just MARKER/NAME). "
            "Implied by --show, which already restricts to its columns."
        ),
    )
    time_grp = p.add_argument_group("time")
    time_grp.add_argument(
        "--at",
        metavar="YYYY-MM-DD",
        help=(
            "Evaluate every selector as of this date instead of today. The "
            "period covering the date wins, so 'who ran 5.3.0 in June 2021' "
            "becomes answerable. Default is the open period."
        ),
    )
    time_grp.add_argument(
        "--history",
        action="store_true",
        help=(
            "Expand to one row per period instead of one row per station, "
            "with FROM/TO columns. Filters become existential over time — "
            "'ever held this value' rather than 'holds it now'. Rows are "
            "segmented at the union of every selected column's change "
            "dates, so columns that move on different dates stay correct. "
            "Mutually exclusive with --at."
        ),
    )

    cache_grp = p.add_argument_group("caching and snapshots")
    cache_grp.add_argument(
        "--cache-ttl",
        type=int,
        default=_cache_default_ttl(),
        metavar="SECONDS",
        help=(
            "How long a cached TOS read stays fresh (default: "
            f"{_cache_default_ttl()}). Device selectors cost one history "
            "call per station, so an iterative session re-pays that without "
            "the cache. Every run that serves a cache hit reports the age of "
            "its oldest entry."
        ),
    )
    cache_grp.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the read cache entirely (neither read nor write).",
    )
    cache_grp.add_argument(
        "--refresh",
        action="store_true",
        help="Ignore cached entries and re-fetch, refilling the cache.",
    )
    cache_grp.add_argument(
        "--snapshot",
        metavar="FILE",
        help=(
            "Record everything this run reads from TOS into FILE, replayable "
            "with --from-snapshot. A dated artifact for reproducibility and "
            "audit trails — the snapshot covers exactly what this query "
            "walked, so take it with the widest query you intend to replay."
        ),
    )
    cache_grp.add_argument(
        "--from-snapshot",
        metavar="FILE",
        help=(
            "Replay a --snapshot file instead of reading TOS. No network at "
            "all. The snapshot's recording time is always printed. A lookup "
            "the file does not contain is an error, not an empty result."
        ),
    )
    disc_grp = p.add_argument_group("selector discovery")
    disc_grp.add_argument(
        "--selectors",
        nargs="?",
        const="",
        metavar="WHAT",
        help=(
            "List usable selectors and exit — the vocabulary for expressions "
            "and --show. Ask for ONE thing at a time: 'station' (station "
            "attributes), 'subtypes' (device namespaces), a subtype name "
            "(receiver, antenna, radome, monument, modem, sim, router) for "
            "that subtype's attributes, or 'all'. Bare --selectors prints "
            "the index. Every line starts with the selector exactly as "
            "tos search expects it, so output pastes into the next command; "
            "--json emits a bare array."
        ),
    )
    disc_grp.add_argument(
        "--observed",
        action="store_true",
        help=(
            "With --selectors: also read what the live fleet actually "
            "carries, not just what the catalog classifies. Costs a device "
            "walk (cached), and is the ONLY source for modem/sim/router, "
            "which the catalog says nothing about."
        ),
    )
    p.add_argument(
        "--attribute-list",
        action="store_true",
        help=(
            "Discovery: list every attribute code observed on entities in "
            "the domain (station counts, Icelandic label) and exit. "
            "Answers 'what can I filter on?'"
        ),
    )
    p.add_argument(
        "--attribute",
        metavar="CODE",
        help="Discovery: the attribute code to inspect with --allowed-values.",
    )
    p.add_argument(
        "--allowed-values",
        action="store_true",
        help=(
            "Discovery: with --attribute CODE, list the distinct observed "
            "values (per-station counts) plus TOS's own datatype / "
            "python_constraint, and exit. Answers 'what may I compare "
            "against?'"
        ),
    )
    p.add_argument(
        "--domain",
        default="geophysical",
        help="Station domain to search (default: geophysical).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit a structured JSON payload instead of the table.",
    )
    p.add_argument(
        "--markers-only",
        action="store_true",
        help="Print one 4-char marker per line (pipe/xargs friendly).",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="Cap the number of results (after sorting by marker).",
    )
    p.add_argument(
        "--server",
        default="vi-api.vedur.is",
        help="TOS API host (default: vi-api.vedur.is).",
    )
    p.add_argument("--port", type=int, default=443)
    p.add_argument(
        "--no-progress",
        action="store_true",
        help="Suppress the stderr device-walk progress line.",
    )
    return p


def _search_client(args):
    """The TOS client of a ``tos search`` run: the --from-snapshot replay,
    else the cached live client. Returns ``(client, cached, replay)``.

    Raises:
        SearchUsage: the snapshot cannot be read.
    """
    from .api.client_cache import CachingClient, SnapshotClient
    from .api.tos_client import TOSClient

    scheme = "https" if args.port == 443 else "http"
    base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
    if args.from_snapshot:  # a replay: nothing else may reach the wire
        try:
            replay = SnapshotClient.load(args.from_snapshot)
        except (OSError, ValueError) as exc:
            raise SearchUsage(f"tos search: {exc}") from exc
        return replay, None, replay
    cached = CachingClient(
        TOSClient(base_url=base_url),
        ttl=args.cache_ttl,
        enabled=not args.no_cache,
        refresh=args.refresh,
        # Entity ids are unique only within one TOS instance — a shared
        # cache dir would serve production rows to a test server.
        server=f"{args.server}:{args.port}",
    )
    return cached, cached, None


#: ``tos search`` options that shape the printed report or discover
#: selectors; a library call returns the stations and refuses them
SEARCH_REPORT_OPTIONS = {
    "json": "--json",
    "markers_only": "--markers-only",
    "limit": "--limit",
    "snapshot": "--snapshot",
    "selectors": "--selectors",
    "attribute_list": "--attribute-list",
    "attribute": "--attribute",
    "allowed_values": "--allowed-values",
}


def search_from_argv(argv, *, default_subtype=None, progress=None):
    """Run a ``tos search`` command line as a library call.

    ``argv`` is what follows ``tos search`` (expressions and flags:
    ``["--epos", "subtype = GPS stöð"]``), parsed by the command's own
    parser, so every expression, sugar flag (--epos, --active-gps, …),
    device spec, --domain, --at and the cache options work alike.
    ``default_subtype`` pins ``subtype = <it>`` unless the search names a
    subtype itself (``'subtype = all'`` lifts it). Nothing is printed.

    Returns:
        The :class:`search.SearchResult`; ``.stations`` are the matching
        entities, in the shape of ``TOSClient.list_stations`` rows.

    Raises:
        SearchUsage: a bad search (also for argparse errors and the
            report-only options :data:`SEARCH_REPORT_OPTIONS`).
        Exception: the TOS fetch failed.
    """
    from . import search as search_mod
    from .api.client_cache import SnapshotMiss

    def fail(message):
        raise SearchUsage(f"tos search: {message}")

    parser = _search_parser("tos")
    parser.error = fail  # type: ignore[method-assign]  # raise, not exit
    args = parser.parse_args(list(argv))
    given = [flag for dest, flag in SEARCH_REPORT_OPTIONS.items()
             if getattr(args, dest, None) not in (None, False)]  # fmt: skip
    if given:
        fail(f"{', '.join(given)} shape the printed report; not here")
    query = _search_query(args, None, "tos")
    predicates = list(query.predicates)
    if default_subtype and not any(
        p.code == "subtype" and p.namespace is None for p in predicates
    ):
        predicates.insert(0, search_mod.Predicate("subtype", "=", default_subtype))
    client, _cached, _replay = _search_client(args)
    try:
        return search_mod.search_stations(
            client,
            predicates,
            device_must=query.device_must,
            device_must_not=query.device_must_not,
            show_codes=query.show_codes,
            domain=args.domain,
            progress=progress,
            at=args.at,
            history=args.history,
            coord_frames=query.coord_frames,
            project_only=args.only or bool(args.show),
            show_order=query.show_order,
        )
    except search_mod.UnknownStationCode as exc:
        hints = "; ".join(
            code + (f" (did you mean {', '.join(sugg)}?)" if sugg else "")
            for code, sugg in exc.unknown
        )
        fail(f"not a {exc.domain} station attribute: {hints}")
    except SnapshotMiss as exc:
        fail(str(exc))


def _search_main(argv, profile=None):
    """Handle ``tos search`` — general fleet search by attribute + device.

    ``profile`` (a :class:`search_selectors.Profile`) narrows the command to
    one discipline: the station subtype is pinned and any selector the
    profile does not curate is refused. This is what makes ``tosGPS search``
    a different tool from ``tos search`` rather than an alias.

    One bulk fetch of every geophysical station (the TOS web UI search
    endpoint, bodyless GET), then client-side filtering:

      - attribute predicates (positional expressions + ``--epos`` sugar)
        match the station's **currently-open** attribute period — exactly
        the Eigindi stöðvar panel in the UI;
      - device specs (``--receiver`` / ``--device`` / negations) match the
        station's **currently-joined** devices — the Tæki tengd stöð panel —
        via a per-station history walk that only touches stations surviving
        the attribute stage.

    Exit codes: 0 success (0 hits is still a valid answer), 1 fetch/walk
    error or empty fleet, 2 usage error (bad expression / spec).
    """
    import json as _json

    from rich.console import Console
    from rich.table import Table

    from . import search as search_mod
    from .api.tos_client import TOSClient

    # Diagnostics must name the command the user actually typed — a
    # 'tos search:' prefix under tosGPS sends them to the wrong --help.
    _prog = f"tos{profile.name}" if profile else "tos"

    p = _search_parser(_prog)
    args = p.parse_args(argv)

    # ---- Selector discovery (catalog-driven; no fetch unless --observed) --
    if args.selectors is not None:
        return _selectors_main(args, profile=profile)

    # ---- Discovery modes (no predicates needed) --------------------------
    if args.attribute_list or args.allowed_values:
        if args.allowed_values and not args.attribute:
            print(
                f"{_prog} search: --allowed-values needs --attribute CODE",
                file=sys.stderr,
            )
            return 2
        scheme = "https" if args.port == 443 else "http"
        base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
        client = TOSClient(base_url=base_url)
        try:
            fleet = search_mod.fetch_fleet(client, domain=args.domain)
        except Exception as exc:  # noqa: BLE001
            print(f"{_prog} search: fleet fetch failed: {exc}", file=sys.stderr)
            return 1
        if args.attribute_list:
            inv = search_mod.attribute_inventory(fleet)
            print(
                f"{len(inv)} attribute code(s) observed on {len(fleet)} "
                f"{args.domain} entities (filter with 'code = value' etc.):"
            )
            print(f"  {'CODE':32s} {'STATIONS':>8s}  LABEL")
            for i in inv:
                label = i.name_is or ""
                print(f"  {i.code:32s} {i.station_count:>8d}  {label}")
            return 0
        inv = search_mod.attribute_inventory(fleet, code=args.attribute)
        if not inv:
            print(
                f"{_prog} search: attribute {args.attribute!r} never observed "
                f"on {args.domain} entities — try --attribute-list",
                file=sys.stderr,
            )
            return 1
        i = inv[0]
        print(f"{i.code} — {i.name_is or '(no Icelandic label)'}")
        if i.description_en:
            print(f"  description: {i.description_en}")
        print(f"  datatype: {i.datatype or '?'}   constraint: {i.constraint or '?'}")
        print(f"  carried by {i.station_count} station(s); observed values:")
        for value, n in i.values:
            print(f"    {value!r:24s} {n:>4d} station(s)")
        return 0

    try:
        query = _search_query(args, profile, _prog)
    except SearchUsage as exc:
        print(str(exc), file=sys.stderr)
        return 2
    predicates, show_codes = query.predicates, query.show_codes
    coord_frames, show_order = query.coord_frames, query.show_order
    device_must, device_must_not = query.device_must, query.device_must_not

    # ---- Run pipeline ----------------------------------------------------
    from .api.client_cache import SnapshotMiss

    try:
        client, cached, replay = _search_client(args)
    except SearchUsage as exc:
        print(
            f"{_prog} search: {str(exc).removeprefix('tos search: ')}", file=sys.stderr
        )
        return 2

    progress = search_mod.stderr_progress(args.no_progress, args.json)
    try:
        result = search_mod.search_stations(
            client,
            predicates,
            device_must=device_must,
            device_must_not=device_must_not,
            show_codes=show_codes,
            domain=args.domain,
            progress=progress,
            at=args.at,
            history=args.history,
            coord_frames=coord_frames,
            project_only=args.only or bool(args.show),
            show_order=show_order,
        )
    except SnapshotMiss as exc:
        print(f"{_prog} search: {exc}", file=sys.stderr)
        return 2
    except search_mod.UnknownStationCode as exc:
        # Ordered before the transport handler: this is a usage error (2),
        # not a fetch failure (1).
        if progress is not None:
            sys.stderr.write("\n")
        # Point at the domain the code DOES live in, so a hydrological
        # attribute asked on the default (geophysical) domain is one
        # '--domain <x>' away rather than a dead end.
        cross = search_mod.probe_code_domains(
            client, [code for code, _ in exc.unknown], current_domain=args.domain
        )
        for code, suggestions in exc.unknown:
            domains = cross.get(code)
            if domains:
                where = "; ".join(
                    f"{dom} ({n} station{'s' if n != 1 else ''})"
                    for dom, n in sorted(domains.items())
                )
                hint = (
                    f" It lives in another domain: {where}. Re-run with "
                    f"--domain {'/'.join(sorted(domains))}."
                )
            elif suggestions:
                hint = f" Did you mean {' / '.join(repr(s) for s in suggestions)}?"
            else:
                hint = ""
            print(
                f"{_prog} search: {code!r} is not a {exc.domain} station "
                f"attribute — no {exc.domain} station carries it and the "
                f"catalog does not list it.{hint}",
                file=sys.stderr,
            )
        print(
            f"{_prog} search: list what exists with '--attribute-list'"
            f"{'' if args.domain == 'geophysical' else f' --domain {args.domain}'}.",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:  # noqa: BLE001 — surface any transport failure
        print(f"{_prog} search: fleet fetch failed: {exc}", file=sys.stderr)
        return 1

    if progress is not None:
        sys.stderr.write("\n")  # newline after the \r progress line

    # Provenance BEFORE the results, and on stderr so it survives a pipe to
    # --json/--markers-only without corrupting stdout. Never suppressed:
    # this output drives live TOS writes, so its age is not optional.
    if replay is not None:
        print(f"  {replay.snapshot_note()}", file=sys.stderr)
    elif cached is not None:
        note = cached.cache_note()
        if note:
            print(f"  {note}", file=sys.stderr)

    if args.snapshot and cached is not None:
        try:
            written = cached.write_snapshot(
                args.snapshot,
                criteria=[p.describe() for p in result.predicates],
                domain=args.domain,
            )
            print(f"  snapshot written: {written}", file=sys.stderr)
        except OSError as exc:
            print(f"{_prog} search: snapshot write failed: {exc}", file=sys.stderr)
            return 1
    elif args.snapshot and replay is not None:
        print(
            f"{_prog} search: --snapshot with --from-snapshot is a no-op (nothing "
            "was read from TOS); drop one of them",
            file=sys.stderr,
        )
        return 2

    stations = result.stations
    if args.limit is not None:
        stations = stations[: args.limit]

    # ---- Render ----------------------------------------------------------
    if args.markers_only:
        for st in stations:
            marker = search_mod.open_value(st, "marker")
            print(marker.upper() if marker else st.get("id_entity"))
        return 0

    if args.json:
        payload = {
            "count": len(stations),
            "criteria": {
                "attributes": [pred.describe() for pred in result.predicates],
                "devices": [spec.describe() for spec in result.device_must]
                + [spec.describe() for spec in result.device_must_not],
                "domain": args.domain,
                "at": result.at,
                "history": result.history,
            },
            "stations": [
                {
                    "id_entity": st.get("id_entity"),
                    "marker": search_mod.open_value(st, "marker"),
                    "name": search_mod.open_value(st, "name"),
                    "attributes": {
                        code: search_mod.value_at(st, code, result.at)
                        for code in result.attribute_codes
                    },
                    # Raw period lists, emitted only under --history: the
                    # table's segmented view is for reading, this is for
                    # comparing against another record of the same chains.
                    **(
                        {
                            "attribute_periods": {
                                code: search_mod.attribute_periods(st, code)
                                for code in result.attribute_codes
                            },
                            "device_periods": {
                                f"{ns}.{code}": search_mod.device_periods(
                                    result.station_devices(st), ns, code
                                )
                                for ns, code in result.device_columns
                            },
                        }
                        if result.history
                        else {}
                    ),
                    "device_attributes": {
                        f"{ns}.{code}": search_mod.device_values(
                            result.station_devices(st), ns, code, at=result.at
                        )
                        for ns, code in result.device_columns
                    },
                    "contact_attributes": {
                        f"contact.{code}": result.contact_values(st, code)
                        for code in result.contact_columns
                    },
                    "visit_attributes": {
                        f"visit.{code}": result.visit_values(st, code)
                        for code in result.visit_columns
                    },
                    **(
                        {
                            "coordinates": {
                                frame: {
                                    axis: result.coord_value(st, frame, axis)
                                    for axis in search_mod.coord_frame(frame).axis
                                }
                                for frame in result.coord_frames
                            }
                        }
                        if result.coord_frames
                        else {}
                    ),
                    "devices": (
                        [
                            _device_summary(d)
                            for d in result.devices_by_id.get(st.get("id_entity"), [])
                        ]
                        if result.device_filters_active
                        else []
                    ),
                }
                for st in stations
            ],
        }
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    # Table mode (Rich, matching `tos device list` styling).
    crit_bits = [pred.describe() for pred in result.predicates] + [
        spec.describe() for spec in result.device_must + result.device_must_not
    ]
    crit = "  AND  ".join(crit_bits) if crit_bits else "(all stations)"
    # State the time mode: '0 station(s) match' is a very different claim
    # as-of 2021 than it is today, and the reader cannot see --at otherwise.
    if result.at:
        crit += f"   [as of {result.at}]"
    elif result.history:
        crit += "   [any period, ever]"
    print(f"{len(stations)} station(s) match: {crit}")
    if not stations:
        return 0

    # MARKER (and NAME outside history mode) are already fixed columns, so a
    # predicate on them must not add a second one — 'marker = HVOL' used to
    # render MARKER twice, once uppercased and once raw.
    fixed = {"marker"} if result.history else {"marker", "name"}
    attr_cols = [c for c in result.attribute_codes if c not in fixed]

    table = Table(box=None, show_edge=False, pad_edge=False)

    def _coord_cell(st, frame, axis, at=None):
        v = result.coord_value(st, frame, axis, at=at)
        if v is None:
            return "—"
        kind = search_mod.coord_frame(frame).kind
        return f"{v:.7f}" if kind == "geographic" else f"{v:.3f}"

    if result.history:
        # One row per period: NAME is dropped to make room for the span,
        # which is the point of the mode.
        table.add_column("MARKER", no_wrap=True)
        table.add_column("FROM", no_wrap=True)
        table.add_column("TO", no_wrap=True)
        for code in attr_cols:
            table.add_column(code.upper(), no_wrap=True)
        for namespace, code in result.device_columns:
            table.add_column(f"{namespace}.{code}".upper(), no_wrap=True)
        for code in result.contact_columns:
            table.add_column(f"contact.{code}".upper(), no_wrap=True)
        for code in result.visit_columns:
            table.add_column(f"visit.{code}".upper(), no_wrap=True)
        for frame, axis in result.coord_columns:
            table.add_column(f"{frame}.{axis}".upper(), no_wrap=True)
    else:
        # --show order is authoritative; MARKER/NAME are NOT auto-added.
        for desc in result.ordered_columns:
            table.add_column(result.column_header(desc), no_wrap=True)
        if result.device_filters_active:
            table.add_column("MATCHED DEVICES", no_wrap=True)

    if result.history:
        # The predicates select STATIONS; every period of a selected station
        # is then shown, which is the useful view but leaves "which period
        # did the filter actually match?" invisible. So mark the satisfying
        # segments — but only when the mark DISCRIMINATES. 'marker = HVOL'
        # holds on every row, and a column of solid dots is noise; the
        # column is therefore added only if the marks come out mixed.
        marking = [p for p in result.predicates if p.code != "subtype"]
        rows, marks = [], []
        for st in stations:
            marker = (search_mod.open_value(st, "marker") or "?").upper()
            devices = result.station_devices(st)
            for seg_from, seg_to in result.timeline(st):
                row = [marker, seg_from or "—", seg_to or "open"]
                for code in attr_cols:
                    row.append(search_mod.value_at(st, code, seg_from) or "—")
                for namespace, code in result.device_columns:
                    row.append(
                        result.device_column_value(st, namespace, code, at=seg_from)
                    )
                for code in result.contact_columns:
                    row.append(result.contact_column_value(st, code))
                for code in result.visit_columns:
                    row.append(result.visit_column_value(st, code))
                for frame, axis in result.coord_columns:
                    row.append(_coord_cell(st, frame, axis, at=seg_from))
                rows.append(row)
                marks.append(
                    all(
                        (
                            search_mod.predicate_matches_devices(
                                devices, p, at=seg_from
                            )
                            if p.namespace
                            else search_mod.predicate_matches(st, p, at=seg_from)
                        )
                        for p in marking
                    )
                    if marking
                    else False
                )

        discriminating = marking and len(set(marks)) > 1
        if discriminating:
            table.add_column("✓", no_wrap=True)
        for row, hit in zip(rows, marks):
            table.add_row(*(row + ["●" if hit else ""] if discriminating else row))
        Console().print(table)
        if discriminating:
            print(
                "  ● = period satisfying "
                + "  AND  ".join(p.describe() for p in marking),
                file=sys.stderr,
            )
        return 0

    for st in stations:
        row = [result.column_value(st, desc) for desc in result.ordered_columns]
        if result.device_filters_active:
            devices = result.devices_by_id.get(st.get("id_entity"), [])
            hits = []
            for spec in result.device_must:
                for d in devices:
                    if search_mod.device_spec_matches(d, spec):
                        model = d.get("model") or d.get("subtype") or "?"
                        hits.append(str(model))
                        break
            row.append(", ".join(hits) if hits else "—")
        table.add_row(*row)

    Console().print(table)
    return 0


def _profile_reject(profile, namespace, code, raw, verb: str = "search") -> str:
    """Message for a selector the active profile does not curate."""
    from .search_selectors import aliases_for

    if namespace is None:
        topic = "station"
    else:
        # Suggest the SHORT alias — that is what the user types.
        topic = aliases_for(namespace)[0]
    return (
        f"{raw!r} is not a {profile.name} attribute ({topic} scope). "
        f"tos{profile.name} exposes only what the catalog marks "
        f"gps_relevance=yes — list them with '--selectors {topic}'. "
        f"Use plain 'tos {verb}' for the unconstrained vocabulary."
    )


def _selectors_main(args, profile=None) -> int:
    """``tos search --selectors [WHAT]`` — the selector vocabulary.

    Catalog-driven and instant by default. ``--observed`` additionally
    walks the fleet, which is the only way to see modem/sim/router
    attributes since the catalog classifies none. With a ``profile``, only
    that discipline's attributes are listed, mandatory ones first.
    """
    import json as _json

    from . import search as search_mod
    from . import search_selectors as sel

    _prog = f"tos{profile.name}" if profile else "tos"

    try:
        topic = sel.resolve_topic(args.selectors)
    except ValueError as exc:
        print(f"{_prog} search: {exc}", file=sys.stderr)
        return 2

    # Index: no topic given. Deliberately does NOT dump everything — the
    # whole point of the flag is asking for one thing at a time.
    if topic is None:
        print("tos search --selectors WHAT — ask for one of:\n")
        print(f"  {'station':<12} station attributes (use bare)")
        print(f"  {'subtypes':<12} device subtypes (the namespace before the dot)")
        print(f"  {'visit':<12} vitjanir record selectors (use as 'visit.<code>')")
        print(
            f"  {'contact':<12} owner/operator org selectors (use as 'contact.<code>')"
        )
        for subtype in sel.canonical_subtypes():
            alias = sel.aliases_for(subtype)[0]
            print(f"  {alias:<12} {subtype} attributes (use as '{alias}.<code>')")
        print(f"  {'all':<12} every group above, in sections")
        print("\nAdd --observed to include what the live fleet carries.")
        print("Add --json for a bare array of selectors.")
        return 0

    observed_stations = observed_devices = None
    if args.observed:
        from .api.client_cache import CachingClient
        from .api.tos_client import TOSClient

        scheme = "https" if args.port == 443 else "http"
        base_url = f"{scheme}://{args.server}:{args.port}/tos/internal"
        client = CachingClient(
            TOSClient(base_url=base_url),
            ttl=args.cache_ttl,
            enabled=not args.no_cache,
            refresh=args.refresh,
            server=f"{args.server}:{args.port}",
        )
        progress = search_mod.stderr_progress(args.no_progress, args.json)
        try:
            fleet = search_mod.fetch_fleet(client, domain=args.domain)
            observed_stations = sel.observed_station_codes(fleet)
            if topic != sel.TOPIC_STATION:
                walked = search_mod.walk_devices(
                    client,
                    [s.get("id_entity") for s in fleet if s.get("id_entity")],
                    progress=progress,
                )
                observed_devices = walked
        except Exception as exc:  # noqa: BLE001
            print(f"{_prog} search: observed sweep failed: {exc}", file=sys.stderr)
            return 1
        if progress is not None:
            sys.stderr.write("\n")
        note = client.cache_note()
        if note:
            print(f"  {note}", file=sys.stderr)

    catalog = None
    try:
        catalog = sel._catalog()
    except (OSError, ValueError) as exc:
        # Observed-only still works; the catalog is an enrichment.
        print(f"{_prog} search: attribute catalog unavailable ({exc})", file=sys.stderr)
        catalog = {"stations": {}, "devices": {}}

    groups = []
    if topic in (sel.TOPIC_STATION, sel.TOPIC_ALL):
        groups.append(sel.station_group(catalog, observed_stations, profile=profile))
    if topic in (sel.TOPIC_SUBTYPES, sel.TOPIC_ALL):
        groups.append(
            sel.subtypes_group(
                sel.observed_subtypes(observed_devices) if observed_devices else None
            )
        )
    if topic in (sel.TOPIC_VISIT, sel.TOPIC_ALL):
        groups.append(sel.visit_group())
    if topic in (sel.TOPIC_CONTACT, sel.TOPIC_ALL):
        groups.append(sel.contact_group())
    if topic == sel.TOPIC_ALL:
        # Under a profile, only the subtypes it actually curates.
        for subtype in profile.subtypes() if profile else sel.canonical_subtypes():
            groups.append(
                sel.device_group(
                    subtype,
                    catalog,
                    (
                        sel.observed_device_codes(observed_devices, subtype)
                        if observed_devices
                        else None
                    ),
                    profile=profile,
                )
            )
    elif topic not in (
        sel.TOPIC_STATION,
        sel.TOPIC_SUBTYPES,
        sel.TOPIC_VISIT,
        sel.TOPIC_CONTACT,
    ):
        groups.append(
            sel.device_group(
                topic,
                catalog,
                (
                    sel.observed_device_codes(observed_devices, topic)
                    if observed_devices
                    else None
                ),
                profile=profile,
            )
        )

    if args.json:
        print(
            _json.dumps(
                {
                    "topic": topic,
                    "observed": bool(args.observed),
                    "groups": [
                        {
                            "title": g.title,
                            "selectors": [e.selector for e in g.entries],
                            "entries": [
                                {
                                    "selector": e.selector,
                                    "label": e.label,
                                    "sources": list(e.sources),
                                    "mandatory": e.mandatory,
                                }
                                for e in g.entries
                            ],
                        }
                        for g in groups
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    for i, group in enumerate(groups):
        if i:
            print()
        print(f"# {group.title}")
        width = max((len(e.selector) for e in group.entries), default=0)
        any_mandatory = any(e.mandatory for e in group.entries)
        for e in group.entries:
            bits = [f"  {e.selector:<{width}}"]
            if any_mandatory:
                bits.append("MANDATORY" if e.mandatory else "optional ")
            if e.label:
                bits.append(e.label)
            if args.observed and e.sources:
                bits.append(f"[{e.source_note()}]")
            print("  ".join(bits).rstrip())
        if group.note:
            print(f"  ({group.note})")
    return 0


def _is_iso_day(raw: str) -> bool:
    """Strict YYYY-MM-DD check — rejects 2026-13-45, not just bad shapes."""
    from datetime import datetime

    try:
        datetime.strptime(raw.strip(), "%Y-%m-%d")
    except (ValueError, AttributeError):
        return False
    return True


def _cache_default_ttl() -> int:
    """Default cache TTL — imported lazily so --help stays cheap."""
    from .api.client_cache import DEFAULT_TTL_SECONDS

    return DEFAULT_TTL_SECONDS


def _device_summary(device: dict) -> dict:
    """Public JSON shape for one joined device.

    Projected explicitly rather than dumping the internal dict: the walk
    now carries the device's full ``attributes`` list so device selectors
    can be resolved, and that is an implementation detail, not output.
    """
    return {
        "id_entity": device.get("id_entity"),
        "serial": device.get("serial"),
        "model": device.get("model"),
        "subtype": device.get("subtype"),
        "status": device.get("status"),
        "since": device.get("since"),
    }


def _print_top_level_help() -> None:
    """Umbrella help — lists every subcommand.

    Argparse's per-subparser help only sees its own arguments, so the bare
    ``tos --help`` would otherwise only show what argparse rooted at the
    top-level parser knows. Print our own overview instead.
    """
    print(
        "usage: tos <command> [args...]\n"
        "\n"
        "GPS / GNSS station-metadata tool.\n"
        "\n"
        "Subcommands:\n"
        "  owners     Manage the recognised TOS device-owner allow-list.\n"
        "             Examples: `tos owners list`, `tos owners list --refresh`.\n"
        "\n"
        "  device     Manage device entities (warehouse intake + inspection).\n"
        "             Examples: `tos device add ...`, `tos device list --station SAVI`,\n"
        "             `tos device show --id N`.\n"
        "\n"
        "  station    Top-level station orchestration. Subverbs:\n"
        "               station add --marker M --name N ...\n"
        "                                       Create a geophysical station\n"
        "                                       shell + find-or-create its land\n"
        "                                       site + join. Dry-run default.\n"
        "               station triage <STN>    Generate combined triage file\n"
        "                                       (commented ACTION lines).\n"
        "               station verify <STN>    Re-run audits; exit 0 clean,\n"
        "                                       1 findings, 2 failure.\n"
        "               station show <STN>      Show station identity, open\n"
        "                                       attributes, joined devices.\n"
        "\n"
        "  location   Manage `land` site entities (the required parent of any\n"
        "             land station; one site can host colocated GPS + SIL).\n"
        "               location add --name N --lat .. --lon .. --altitude ..\n"
        "                            --date-start DATE\n"
        "                                       Find-or-create a site. Idempotent:\n"
        "                                       reuses an existing site (shows\n"
        "                                       what's attached) instead of\n"
        "                                       duplicating. Dry-run default;\n"
        "                                       --no-dry-run commits.\n"
        "\n"
        "  contact    Inspect TOS contact records (id_contact namespace).\n"
        "               contact show --id N     One contact record.\n"
        "               contact list --station S  Contacts for a station.\n"
        "               contact patch-relationship <id_rel> --time-from DATE\n"
        "                                       Correct a contact↔station\n"
        "                                       relationship date/role (dry-run\n"
        "                                       default; --no-dry-run commits).\n"
        "               contact assign / remove   Open / delete a relationship.\n"
        "               contact create --name … Create a new contact entity.\n"
        "               contact patch-entity <id> …  Edit a contact (FLEET-GLOBAL).\n"
        "\n"
        "  attribute  Drill down on an id_attribute_value — the cyan id every\n"
        "             station / device table prints. Entity-agnostic (GPS,\n"
        "             hydrological, SIM, warehouse) and the only read that\n"
        "             returns period boundaries at FULL precision.\n"
        "               attribute show ID [ID …]   One or more rows, labelled\n"
        "                                          AS OF each row's date_from.\n"
        "               attribute show --entity N  Every row of one entity —\n"
        "                                          the OTHER id namespace.\n"
        "\n"
        "  visit      Inspect or create TOS vitjun (visit / maintenance) records.\n"
        "               visit list --station S         Vitjanir for a station.\n"
        "               visit list --device <id>       Vitjanir for a device.\n"
        "               visit show <id_maintenance>    One vitjun's full detail.\n"
        "               visit add  --station S --start DATE [opts]\n"
        "                                              Create a new vitjun (dry-run\n"
        "                                              default; --no-dry-run commits).\n"
        "             Filters (list): --type, --reason, --since, --participants,\n"
        "                             --open / --completed.\n"
        "\n"
        "  fleet      Fleet-wide orchestrators (loop station verbs over\n"
        "             every GNSS station in stations.cfg ~173 sites).\n"
        "               fleet status            Bulk verify oracle —\n"
        "                                       exit 0 clean / 1 findings\n"
        "                                       / 2 audit failure. No\n"
        "                                       disk writes. Suitable\n"
        "                                       for cron / CI.\n"
        "               fleet triage            Generate per-station\n"
        "                                       triage files for\n"
        "                                       `tos audit apply` (skips\n"
        "                                       clean stations by\n"
        "                                       default).\n"
        "               fleet contact-dates     Sweep contact-dates audit\n"
        "                                       fleet-wide; --triage emits a\n"
        "                                       combined fix file.\n"
        "             Filters: --include / --exclude STN1 STN2 …,\n"
        "                      --limit N, --with-archive, --json.\n"
        "             Use `tos fleet --help` for the full operator guide.\n"
        "\n"
        "  audit      Read-only invariants + history reconstruction.\n"
        "             Subverbs:\n"
        "               audit device --id N | --serial SN --subtype TYPE\n"
        "                            I1 single-device audit (current parent +\n"
        "                            open joins).\n"
        "               audit station NAME | --id N\n"
        "                            I2 single-station audit; inventory view\n"
        "                            for warehouses.\n"
        "               audit orphans --subtype TYPE\n"
        "                            Fleet I1-orphan scan (model-search\n"
        "                            enumeration).\n"
        "               audit fleet-gaps [--min-days N] [--subtype TYPE]\n"
        "                            Fleet-wide gap-detection report from\n"
        "                            the global join index.\n"
        "               audit timeline ID [ID ...]\n"
        "                            Per-device complete join history.\n"
        "               audit show --id N | --serial SN --subtype TYPE\n"
        "                            Full device record (attributes +\n"
        "                            optional join chronology).\n"
        "               audit apply <file> [--apply]\n"
        "                            Operator-edited action file —\n"
        "                            change-subtype / decommission / defer.\n"
        "                            Dry-run by default.\n"
        "\n"
        "  search     Fleet-wide station search by attribute + device criteria.\n"
        "               search --epos               stations in EPOS\n"
        "               search --no-epos --markers-only\n"
        "               search 'bedrock_type = igneous'\n"
        "               search 'iers_domes_number != null'\n"
        "               search --receiver polarx5    device-type filters\n"
        "             One bulk TOS fetch + client-side filtering;\n"
        "             --json / --markers-only for scripting.\n"
        "\n"
        "Per-subcommand help: `tos <subcommand> --help`.\n"
    )


def _dispatch(argv=None):
    """Entry point — dispatches to `tos <subcommand> ...`.

    ``tos --help`` / ``tos -h`` prints a custom umbrella help listing every
    subcommand. Unknown / missing subcommands print the umbrella and exit 2.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        _print_top_level_help()
        return 0 if argv else 2
    if argv[0] in KNOWN_SUBCOMMANDS:
        subcmd = argv[0]
        rest = argv[1:]
        if subcmd == "owners":
            return _owners_main(rest)
        if subcmd == "device":
            return _device_main(rest)
        if subcmd == "audit":
            return _audit_main(rest)
        if subcmd == "station":
            return _station_main(rest)
        if subcmd == "location":
            return _location_main(rest)
        if subcmd == "contact":
            return _contact_main(rest)
        if subcmd == "attribute":
            return _attribute_main(rest)
        if subcmd == "fleet":
            return _fleet_main(rest)
        if subcmd == "visit":
            return _visit_main(rest)
        if subcmd == "search":
            return _search_main(rest)
    print(f"tos: unknown subcommand {argv[0]!r}\n", file=sys.stderr)
    _print_top_level_help()
    return 2


# ---------------------------------------------------------------------------
# Device-record display (REPL/scripting helper)
# ---------------------------------------------------------------------------


def display_device_record(
    client=None,
    *,
    serial: "str | None" = None,
    id_entity: "int | None" = None,
    subtype: "str | None" = None,
    with_joins: bool = True,
    file=None,
) -> None:
    """Print everything TOS knows about one device.

    Accepts either ``id_entity`` (preferred) **or** ``(serial, subtype)``
    — same contract as :func:`tostools.audit.audit_device`. Useful from
    the REPL after a write to verify TOS state matches intent (status
    transitions, decommissions, subtype changes — all visible in one
    block).

    Output sections:

    1. **Header** — id, subtype, currently-open serial / model.
    2. **Attribute periods** — every attribute code grouped together,
       periods sorted chronologically. Shows closed AND open periods so
       the historical record is visible (status transitions land here).
    3. **Join history** — when ``with_joins=True`` (default), uses the
       global join index to dump every join the device has ever had,
       chronologically. **Triggers a ~110s index build** on first call;
       pass ``with_joins=False`` to skip when you only want attributes.

    Reuses :func:`tostools.audit._resolve_device_entity` for the lookup
    path and :func:`tostools.history.build_join_index` for the
    chronology. The on-screen rendering mirrors
    :func:`_print_one_timeline` so the visual shape is consistent
    across the ``tos audit timeline`` and ``device`` CLI verbs.

    Args:
        client: An unauthenticated :class:`TOSClient`. If omitted, one
            is constructed against the default ``vi-api.vedur.is`` host
            — useful for one-line REPL invocations.
        serial: Device serial number; requires ``subtype``.
        id_entity: Device primary key (preferred when known).
        subtype: Required with ``serial`` to disambiguate (a serial can
            legitimately collide across device types).
        with_joins: Whether to build the join index and print the join
            chronology. Off-by-default mode (False) is the fast path:
            no parent walk, just attribute periods.
        file: Output stream; defaults to ``sys.stdout``. Pass an
            ``io.StringIO`` to capture for tests.
    """
    import sys as _sys

    from .api.tos_client import TOSClient
    from .devices import (
        attribute_periods as _attribute_periods,
    )
    from .devices import (
        find_device as _find_device,
    )
    from .devices import (
        open_attribute as _open_attribute,
    )

    if file is None:
        file = _sys.stdout
    if client is None:
        client = TOSClient()

    history = _find_device(client, serial=serial, id_entity=id_entity, subtype=subtype)
    did = int(history["id_entity"])
    dev_subtype = history.get("code_entity_subtype") or "?"

    open_serial = _open_attribute(history, "serial_number") or "?"
    open_model = _open_attribute(history, "model") or "?"
    open_status = _open_attribute(history, "status") or "<no status attribute>"
    parent_id = history.get("id_entity_parent")

    print(
        f"Device id={did}  subtype={dev_subtype}  SN {open_serial!r}  "
        f"model {open_model!r}",
        file=file,
    )
    print(
        f"  current status: {open_status}  id_entity_parent (stale field): {parent_id}",
        file=file,
    )

    # ---- Attribute periods ------------------------------------------------
    by_code = _attribute_periods(history)
    total_periods = sum(len(v) for v in by_code.values())
    print(file=file)
    print(f"Attribute periods ({total_periods}):", file=file)
    for code in sorted(by_code):
        print(f"  {code}:", file=file)
        for p in by_code[code]:
            df = p.get("date_from") or "?"
            dt = p.get("date_to") or "open"
            v = p.get("value")
            marker = "·" if p.get("date_to") is None else " "
            print(
                f"    {marker} {df} → {dt:24s} value={v!r}",
                file=file,
            )

    # ---- Join history -----------------------------------------------------
    if not with_joins:
        print(file=file)
        print(
            "(join history skipped — pass with_joins=True for the full "
            "chronology, costs ~110s for the index build)",
            file=file,
        )
        return

    from .history import build_join_index, enumerate_known_parents

    print(file=file)
    print(
        "Building join index for chronology (~110s on the IMO fleet)...",
        file=_sys.stderr,
    )
    parents = enumerate_known_parents(client)
    parent_names: Dict[int, "str | None"] = {p.id_entity: p.name for p in parents}
    index = build_join_index(client, parents=parents)
    timeline = index.timeline(did)

    state_bits = []
    if timeline.is_currently_attached:
        state_bits.append("currently attached")
    if timeline.is_truly_orphan:
        state_bits.append("truly orphan (no open join)")
    if not timeline.joins:
        state_bits.append("no joins indexed")
    state = "; ".join(state_bits) if state_bits else "state unknown"

    print(f"Join history — {state}:", file=file)
    if not timeline.joins:
        print("  (device unreachable from any walked parent)", file=file)
        return
    gaps = timeline.gaps(min_days=0.0)
    gap_by_after_id = {id(g.after): g for g in gaps}
    for i, j in enumerate(timeline.joins, 1):
        kind = "open  " if j.is_open else "closed"
        pname = parent_names.get(j.id_entity_parent) or "?"
        end = j.time_to if j.time_to is not None else "—"
        print(
            f"  {i:2d}. [{kind}] {j.time_from} → {end:24s} "
            f"parent={j.id_entity_parent} ({pname})",
            file=file,
        )
        g = gap_by_after_id.get(id(j))
        if g is not None:
            print(
                f"        ⚠ gap of {g.duration_days:.0f}d before next join "
                f"({g.time_from} → {g.time_to})",
                file=file,
            )


def main(argv=None):
    """Console-script entry point.

    Thin wrapper over :func:`_dispatch` whose only job is to turn a
    :class:`TOSConnectionError` back into a clean exit code. Library code now
    RAISES on an unreachable TOS instead of calling ``sys.exit(1)`` itself, so
    a long-running caller can decide whether one failed request should end the
    run — but an operator at a terminal should still see a one-line error and
    exit 1, not a traceback. Keeping the public name ``main`` matters:
    ``receivers.cli.cfg`` imports and calls it directly.
    """
    try:
        return _dispatch(argv)
    except TOSConnectionError as exc:
        print(f"tos: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
