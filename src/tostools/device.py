"""Helpers for the ``tos device add`` CLI — warehouse intake of GNSS hardware.

The CLI in ``tostools.tos._device_main`` is the user-facing entrypoint; the
helpers here exist so the validation, attribute shaping, and IGS lookup logic
can be unit-tested without spinning up argparse or hitting the TOS API.

A "device" in TOS is an entity with ``code_entity_subtype`` of
``gnss_receiver``, ``antenna``, ``radome``, or ``monument``. Warehouse intake
creates the entity with the required attributes (serial, model, owner,
location) and then layers optional attributes (firmware, comment, galvos) via
:meth:`tostools.api.tos_writer.TOSWriter.upsert_attribute_value`.

Extending to seismic / non-GPS devices
--------------------------------------
The required/optional attribute codes and the dry-run flow are intentionally
domain-agnostic — adding a seismometer or digitizer subtype is a two-line
change:

1. Append the new ``code_entity_subtype`` to :data:`VALID_SUBTYPES`.
2. Add a case in :func:`validate_model`. If the new subtype has no IGS lookup
   (most non-GPS instruments don't), fall through to the ``monument`` branch's
   pass-through behaviour. If it does have a standard model list, add a lookup
   table in :mod:`tostools.standards` and a dispatch branch here.

The CLI itself (``_device_main`` in ``tostools.tos``) needs no change beyond
broadening its ``--subtype`` argparse ``choices``.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from .standards.igs_equipment import (
    ANTENNA_IGS,
    RADOME_IGS,
    RECEIVER_IGS,
    to_igs_antenna,
    to_igs_radome,
    to_igs_receiver,
)

VALID_SUBTYPES: Tuple[str, ...] = (
    "gnss_receiver",
    "antenna",
    "radome",
    "monument",
    # Telemetry hardware. modem_gsm carries the canonical device shape
    # (serial/model/owner/status/date_start — same as gnss_receiver, so
    # build_required_attributes fits). sim_card carries only ip_address +
    # phone_number (see build_sim_card_attributes). router is accepted for
    # completeness; no builder yet (add when a router-as-distinct-entity
    # use case appears — most fleet sites model the unit as modem_gsm).
    "modem_gsm",
    "sim_card",
    "router",
)

REQUIRED_ATTR_CODES: Tuple[str, ...] = (
    "serial_number",
    "model",
    "owner",
    "status",
    "date_start",
)

# Order here drives the iteration order in :func:`iter_optional_attributes`
# and therefore the order of ``upsert_attribute_value`` calls in the CLI.
OPTIONAL_ATTR_CODES: Tuple[str, ...] = (
    "firmware_version",
    "comment",
    "galvos",
)

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")


def normalize_date_start(raw: str) -> str:
    """Normalise ``--date-start`` to ``YYYY-MM-DDTHH:MM:SS``.

    Accepts a calendar date (``YYYY-MM-DD``, expanded to midnight) or a full
    ISO-8601 datetime without timezone. Anything else raises ``ValueError``.
    ``TOSWriter._tos_date`` will still strip a trailing ``Z`` / ``+HH:MM`` from
    the wire payload if one slips through.
    """
    if not raw:
        raise ValueError("date_start must be a non-empty string")
    if _DATE_ONLY_RE.match(raw):
        candidate = f"{raw}T00:00:00"
    elif _DATETIME_RE.match(raw):
        candidate = raw
    else:
        raise ValueError(
            f"date_start must be YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS, got {raw!r}"
        )
    # Calendar sanity check (catches 2026-02-30 etc.).
    datetime.strptime(candidate, "%Y-%m-%dT%H:%M:%S")
    return candidate


def _format_known_models(table: Dict[str, str], header: str) -> str:
    """Render an IGS lookup table as ``IGS_NAME (aliases: a, b, c)`` lines."""
    aliases_by_value: Dict[str, List[str]] = {}
    for alias, igs in table.items():
        aliases_by_value.setdefault(igs, []).append(alias)
    lines = [header]
    for igs in sorted(aliases_by_value):
        extras = [a for a in aliases_by_value[igs] if a != igs]
        if extras:
            lines.append(f"  {igs}    (aliases: {', '.join(sorted(extras))})")
        else:
            lines.append(f"  {igs}")
    return "\n".join(lines)


# Public alias — receivers.cli.cfg renders the known-model list in its --help epilog.
format_known_models = _format_known_models


def validate_model(subtype: str, raw: str) -> str:
    """Return the IGS-standard model string for *raw*, or raise ``ValueError``.

    For ``gnss_receiver`` and ``antenna`` the IGS lookup is authoritative: an
    unknown model is rejected and the error message lists the known IGS values
    (with accepted aliases) so the user can either fix the typo or extend
    :mod:`tostools.standards.igs_equipment`. ``radome`` defers to the IGS table
    but the table maps unknown radomes to ``"NONE"`` rather than raising.
    ``monument`` has no IGS table — the raw string is returned unchanged after
    a non-empty check.
    """
    if not raw:
        raise ValueError(f"--model is required for subtype {subtype!r}")

    if subtype == "gnss_receiver":
        result = to_igs_receiver(raw)
        if result is None:
            raise ValueError(
                _format_known_models(
                    RECEIVER_IGS,
                    f"Unknown gnss_receiver model: {raw!r}.\n"
                    "Known IGS receiver names (accepted aliases in parentheses):",
                )
                + "\n\nAdd the alias in tostools/standards/igs_equipment.py "
                "if your model is missing."
            )
        return result

    if subtype == "antenna":
        result = to_igs_antenna(raw)
        if result is None:
            raise ValueError(
                _format_known_models(
                    ANTENNA_IGS,
                    f"Unknown antenna model: {raw!r}.\n"
                    "Known IGS antenna names (accepted aliases in parentheses):",
                )
                + "\n\nAdd the alias in tostools/standards/igs_equipment.py "
                "if your model is missing."
            )
        return result

    if subtype == "radome":
        # to_igs_radome silently coerces unknown values to "NONE" — we
        # surface the available codes when the caller passed something that
        # was not an exact alias, so the coercion never happens behind a
        # warehouse-intake user's back.
        if raw not in RADOME_IGS and raw.upper() not in {k.upper() for k in RADOME_IGS}:
            raise ValueError(
                _format_known_models(
                    RADOME_IGS,
                    f"Unknown radome model: {raw!r}.\n"
                    "Known IGS radome codes (accepted aliases in parentheses):",
                )
                + "\n\nUse 'NONE' for no radome, or add the alias in "
                "tostools/standards/igs_equipment.py."
            )
        return to_igs_radome(raw) or "NONE"

    if subtype in ("monument", "modem_gsm", "sim_card", "router"):
        # No IGS table for monuments or telemetry hardware — accept the raw
        # string (e.g. "Teltonika RUT200", "Conel"). The model is free-text
        # vendor naming, not a standards-governed code.
        return raw

    raise ValueError(
        f"Unknown subtype {subtype!r}. Valid subtypes: {', '.join(VALID_SUBTYPES)}"
    )


def build_required_attributes(
    serial: str,
    model: str,
    owner: str,
    date_start: str,
) -> List[Dict[str, Optional[str]]]:
    """Build the attribute list passed to :meth:`TOSWriter.create_device`.

    Each attribute carries an explicit ``date_to: None`` — the TOS ``/entities``
    endpoint treats the field as required-present even when the period is open.

    Returns the canonical warehouse-device attribute set verified against
    existing open children of B9 - Kjallari - Jörð (id_entity=4) on
    2026-05-21:

    - ``serial_number``, ``model``, ``owner`` — device identity
    - ``status`` = ``"virkt"`` (active) — canonical "device is alive" marker
    - ``date_start`` — separate from the per-attribute ``date_from`` field;
      stored as its own attribute_value row by TOS

    Note: ``location`` was previously written here as a free-text attribute
    on the device. It has been removed — TOS represents "device at
    location" via an ``entity_connection`` row joining the device entity
    to the location entity, not via a string attribute on the device.
    Callers must call :meth:`TOSWriter.create_entity_connection` after
    :meth:`TOSWriter.create_device` to record the placement; see
    :meth:`TOSWriter.connect_device_to_location` for the resolve + connect
    convenience wrapper.
    """
    return [
        {
            "code": "serial_number",
            "value": serial,
            "date_from": date_start,
            "date_to": None,
        },
        {
            "code": "model",
            "value": model,
            "date_from": date_start,
            "date_to": None,
        },
        {
            "code": "owner",
            "value": owner,
            "date_from": date_start,
            "date_to": None,
        },
        {
            "code": "status",
            "value": "virkt",
            "date_from": date_start,
            "date_to": None,
        },
        {
            "code": "date_start",
            "value": date_start,
            "date_from": date_start,
            "date_to": None,
        },
    ]


def synthetic_serial(subtype: str, station: str, date_start: str) -> str:
    """Build a synthetic serial for a serial-less device.

    TOS (:meth:`TOSWriter.create_device`) requires every device to carry a
    **non-empty** ``serial_number`` — it is the duplicate-check and lookup key.
    Some devices genuinely have no factory serial (radomes always; antennas
    frequently, when the serial was never recorded at install). The fleet
    convention, verified against existing TOS data, is a synthetic serial of
    the form ``<subtype>-<STATION>-<YYYYMMDD>`` (e.g. ``radome-REYK-20130502``).
    This mirrors that convention so a serial-less antenna/radome stays unique
    per station+install and is visibly a placeholder.

    Args:
        subtype: Device subtype (e.g. ``"antenna"``, ``"radome"``).
        station: 4-char station marker the device installs at.
        date_start: Install date — ``YYYY-MM-DD`` or full ISO datetime; only
            the date part is used.

    Returns:
        ``f"{subtype}-{station}-{YYYYMMDD}"``.
    """
    date_part = normalize_date_start(date_start)[:10].replace("-", "")
    return f"{subtype}-{station}-{date_part}"


#: Matches a serial minted by :func:`synthetic_serial`. Case-insensitive because
#: both spellings exist in TOS: the convention documented above uses an
#: uppercase marker (``radome-REYK-20130502``) while older rows carry lowercase
#: (``antenna-eldc-20200129``, ELDC).
#:
#: The date part is ``\d{6,8}``, not ``\d{8}``, so a **truncated** placeholder
#: still reads as one. RINEX gives ``ANT # / TYPE`` an A20 field, and
#: ``antenna-VMEY-20230111`` is 21 characters — writing it drops the last digit,
#: leaving ``antenna-VMEY-2023011``. A strict ``\d{8}`` classifies that survivor
#: as a *real* serial, which is exactly how 66 VMEY headers defeated the
#: reconstruct dup-guard: the truncated value could never match TOS, so the verb
#: proposed minting a duplicate antenna.
#:
#: Six is the lower bound because it is the worst truncation the convention can
#: actually produce, not a round number: ``monument-`` (22 chars) loses two
#: digits, ``antenna-`` (21) loses one, ``radome-`` (20) fits exactly. Going
#: lower starts eating real serials — ``antenna-part-1234`` is a genuine one.
_SYNTHETIC_SERIAL_RE = re.compile(
    r"^(antenna|radome|monument|receiver|tripod)-[a-z0-9]{4}-\d{6,8}$", re.IGNORECASE
)


#: What a SUPPRESSED antenna serial is published as in an IGS/M3G site log.
#:
#: The synthetic ``<subtype>-<STID>-<YYYYMMDD>`` key must never be published —
#: only the first 5 characters reach SINEX, so ``antenna-eldc-20200129`` would
#: go out worldwide as ``anten``. The original fix blanked the field, following
#: the IGS instruction that an unknown optional answer is left empty.
#:
#: **M3G rejects an empty antenna serial.** Measured against the live API on
#: 2026-08-20 by bisecting VMEY's site log — every variable held constant except
#: this one field::
#:
#:     M3G's own stored copy, verbatim        -> HTTP 200
#:     …with the antenna serial emptied       -> HTTP 422  "check the Antenna section"
#:     …with the radome changed NONE->SCIS    -> HTTP 200
#:     our site log, blank serial             -> HTTP 422
#:     our site log, serial "0000"            -> HTTP 200
#:
#: ``0000`` satisfies both constraints: non-empty for M3G, and in SINEX it reads
#: as ``0000`` rather than a misleading word fragment. It is already the fleet's
#: RINEX-header convention for an unknown antenna serial, and okada's GAMIT
#: station.info carries exactly ``0000`` for this antenna — so publishing it
#: agrees with the two artefacts the site log sits between.
#:
#: Receivers are deliberately NOT covered: a real receiver serial is numeric and
#: cannot match the synthetic pattern, so that branch is defensive only.
PUBLISHED_UNKNOWN_ANTENNA_SERIAL = "0000"


def is_synthetic_serial(value: Optional[str]) -> bool:
    """True when ``value`` is a placeholder minted by :func:`synthetic_serial`.

    These exist only because TOS requires a non-empty ``serial_number`` on every
    device, and radomes never have a factory serial (antennas and steel monuments
    frequently do not either). They are internal keys — ``move-device --serial``
    matches units by them — and must never be published as if they were real
    equipment serials.

    The IGS site log is the case that matters: only the **first 5 characters** of
    the serial reach SINEX, so ``antenna-eldc-20200129`` would be distributed
    worldwide as ``anten``. The IGS instructions give no placeholder for an
    unknown serial — the only guidance is "if an answer in an optional field is
    unknown, try to learn the answer for the next log update" — so the correct
    published value is an empty field, not a stand-in.

    A value truncated by a fixed-width field (RINEX ``ANT # / TYPE`` is A20) is
    still a placeholder and answers ``True`` — see :data:`_SYNTHETIC_SERIAL_RE`
    for why treating the survivor as a real serial is the more expensive error.
    """
    if not value:
        return False
    return bool(_SYNTHETIC_SERIAL_RE.match(value.strip()))


def published_radome_serial(model: Optional[str], serial: Optional[str]) -> str:
    """The radome serial as an IGS site log publishes it: real, or blank.

    Blank — never ``NONE``/``UNKNOWN``/``0000`` — when there is no radome
    (model ``NONE``), no serial, or only a TOS placeholder
    (``radome-<STID>-<date>``, see :func:`is_synthetic_serial`). Radomes rarely
    carry a factory serial: 52 of the fleet's 57 TOS radomes hold a placeholder
    (2026-11-28; the 5 real ones are Septentrio ``A0xxx``).

    Why blank, unlike the antenna's ``0000``
    (:data:`PUBLISHED_UNKNOWN_ANTENNA_SERIAL`): the IGS blank form gives this
    field no hint text and the instructions leave an unknown optional answer
    empty; a 106-log sample of the IGS archive has 35 of 59 current radomes
    blank (20 real, 4 a misleading ``NONE``). And M3G accepted VMEY with a SCIS
    radome and a blank radome serial during the 2026-08-20 bisection — it is
    the *antenna* serial it refuses empty.
    """
    if not model or model.strip().upper() == "NONE":
        return ""
    value = (serial or "").strip()
    if not value or is_synthetic_serial(value):
        return ""
    return value


#: Valid GAMIT ``station.info`` height codes — the ``HtCod`` column vocabulary.
#: ``antenna_reference_point`` feeds that column VERBATIM (see
#: :func:`build_antenna_attributes`), so only these values may be stored.
#: Measured across the 18,297-row canonical ``station.info.sopac.apr05``:
#: DHARP 17,549 - DHPAB 471 - DHBCR 267 - DHTCR 4.
GAMIT_HEIGHT_CODES = frozenset({"DHARP", "DHPAB", "DHBCR", "DHTCR"})

#: What a new antenna gets when the caller does not say otherwise. Nearly the
#: whole fleet is DHARP — the height is measured directly to the antenna
#: reference point.
DEFAULT_ANTENNA_REFERENCE_POINT = "DHARP"


def build_antenna_attributes(
    serial: str,
    model: str,
    owner: str,
    date_start: str,
    antenna_height: Optional[str] = None,
    antenna_reference_point: str = DEFAULT_ANTENNA_REFERENCE_POINT,
) -> List[Dict[str, Optional[str]]]:
    """Build the attribute list for a new ``antenna`` device.

    Reuses :func:`build_required_attributes` for the canonical device shape
    (serial/model/owner/status/date_start) and appends ``antenna_height`` when
    supplied. The ARP height is **optional** in TOS — a brand-new antenna whose
    height was never recorded is created without it (the RINEX ``ANTENNA: DELTA
    H`` defaults to 0.0 until corrected). The TOS attribute code is
    ``antenna_height`` (read back by ``tos_adapter.current_antenna_height`` and
    the RINEX header builders).

    Args:
        serial: Antenna serial (real, or :func:`synthetic_serial` placeholder).
        model: IGS-standard antenna model (run through :func:`validate_model`).
        owner: Owner label (must match the TOS OwnersCache).
        date_start: Install date — ``YYYY-MM-DD`` or full ISO datetime.
        antenna_height: ARP height in metres as a string, or ``None`` to omit.
        antenna_reference_point: GAMIT height code for the ``HtCod`` column.
            Must be one of :data:`GAMIT_HEIGHT_CODES`. ALWAYS emitted.

    Raises:
        ValueError: ``antenna_reference_point`` is not a GAMIT height code —
            the guard against the IGS vocabulary described below.

    Returns:
        Attribute-value dicts ready for :meth:`TOSWriter.create_device`.

    Note:
        **Why this attribute is emitted here, and why it is validated.** It was
        previously left unset by every intake verb, so a new antenna carried
        whatever a human typed into the TOS web UI — or nothing. Both break
        GAMIT, because ``legacy.gps_metadata_functions.print_station_info``
        (the renderer ``tosGPS syncMeta`` actually uses) copies this attribute
        **verbatim** into ``station.info``'s ``HtCod`` column: unset renders
        ``-----`` (VOTT carries that on 6 rows), and an IGS ARP code lands a
        non-GAMIT token in a GAMIT field.

        The latter happened on VFLS/VFLN, 2026-10-03: both antennas held
        ``BPA`` and the GAMIT run failed. ``BPA`` is the **IGS site-log** ARP
        code for their model — ``data/station_config/antenna_arp.list`` has
        ``SEPVC6150L BPA NOM``, and that file's whole vocabulary (BAM, BPA,
        TOP, BCR, TGP, TCR) comes from ``antenna.gra``. **One TOS attribute,
        two incompatible vocabularies.**

        The intended direction is the opposite: the site-log generator expects
        ``DHARP`` stored and translates OUTWARD to the IGS code using that same
        file (``if arp == "DHARP": arp = grep_line_aslist(antenna_arp.list,
        device_type)[1]``). So the GAMIT code belongs in TOS and an IGS code
        here is the outward form leaking back in — hence the refusal rather
        than passing it through.
    """
    arp = (antenna_reference_point or "").strip().upper()
    if arp not in GAMIT_HEIGHT_CODES:
        raise ValueError(
            f"antenna_reference_point {antenna_reference_point!r} is not a GAMIT "
            f"height code. Valid: {', '.join(sorted(GAMIT_HEIGHT_CODES))}. "
            f"NOTE an IGS ARP code (BPA/BAM/BCR/TOP/TGP/TCR, from antenna.gra) "
            f"is NOT valid here — station.info's HtCod column takes the GAMIT "
            f"code, and the site log translates DHARP outward to the IGS form."
        )

    attrs = build_required_attributes(serial, model, owner, date_start)
    if antenna_height is not None and str(antenna_height) != "":
        attrs.append(
            {
                "code": "antenna_height",
                "value": str(antenna_height),
                "date_from": date_start,
                "date_to": None,
            }
        )
    attrs.append(
        {
            "code": "antenna_reference_point",
            "value": arp,
            "date_from": date_start,
            "date_to": None,
        }
    )
    return attrs


def build_monument_attributes(
    serial: str,
    owner: str,
    date_start: str,
    monument_height: str,
    comment: Optional[str] = None,
    model: Optional[str] = None,
) -> List[Dict[str, Optional[str]]]:
    """Build the attribute list for a new ``monument`` device.

    A monument is the survey mark/pillar the antenna sits on; in TOS it carries
    the ``monument_height`` offset (mark → antenna reference point) and a minimal
    identity. The ``model`` is the physical mark *type* — a free-text descriptor
    (e.g. ``"GPS stál-fjórfótur"`` (steel quadripod), ``"GPS stál-staur"`` (steel
    post), ``"steyptur stöpull"`` (concrete pillar)) — and is optional: omit it
    when the mark type is unknown.

    The height attribute code is ``monument_height`` — the monument-scoped code
    the metadata readers use (``gps_metadata_qc``: ``device["monument_height"]``
    with ``antenna_height`` only as a *legacy* fallback). The ``antenna_height``
    code is scoped to the ``antenna`` entity type and the TOS ``/entities`` POST
    rejects it on a ``monument`` (null ``id_attribute`` → 400), even though old
    records (e.g. ``monument-REYK-19980913``) stored it that way. Serial is
    typically synthetic (:func:`synthetic_serial` → ``monument-<STID>-<YYYYMMDD>``).

    Args:
        serial: Monument serial (real or synthetic placeholder).
        owner: Owner label (must match the TOS OwnersCache).
        date_start: Install/epoch date — ``YYYY-MM-DD`` or full ISO datetime.
        monument_height: Mark → ARP height in metres as a string (e.g. ``"0.0"``).
        comment: Free-text note (e.g. the synthetic-serial provenance).
        model: Physical mark type (free text), or None to omit the attribute.

    Returns:
        Attribute-value dicts ready for :meth:`TOSWriter.create_device`.
    """
    attrs: List[Dict[str, Optional[str]]] = [
        {
            "code": "serial_number",
            "value": serial,
            "date_from": date_start,
            "date_to": None,
        },
        {"code": "owner", "value": owner, "date_from": date_start, "date_to": None},
        {
            "code": "date_start",
            "value": date_start,
            "date_from": date_start,
            "date_to": None,
        },
        {
            "code": "monument_height",
            "value": str(monument_height),
            "date_from": date_start,
            "date_to": None,
        },
    ]
    if model:
        attrs.append(
            {
                "code": "model",
                "value": model,
                "date_from": date_start,
                "date_to": None,
            }
        )
    if comment:
        attrs.append(
            {
                "code": "comment",
                "value": comment,
                "date_from": date_start,
                "date_to": None,
            }
        )
    return attrs


# Telemetry attribute vocabularies — the set of attribute codes operators may
# set on each subtype, discovered by a fleet-wide TOS scan on 2026-06-06
# (B9 warehouse 641 children + 226 deployed units across 194 stations).
# System-managed fields (``voltage`` — a live measurement; ``created_by_user``
# — set by TOS) are intentionally excluded: they are never hand-entered.
SIM_CARD_ATTR_CODES: Tuple[str, ...] = (
    "ip_address",
    "phone_number",
    "serial_number",
    "provider",
    "model",
    "owner",
    "status",
    "date_start",
    "date_end",
    "comment",
)
MODEM_GSM_ATTR_CODES: Tuple[str, ...] = (
    "serial_number",
    "model",
    "owner",
    "status",
    "date_start",
    "ip_address",
    "phone_number",
    "provider",
    "mac_address",
    "manufacturer",
    "io_type",
    "subtype",
    "comment",
)


def attributes_from_mapping(
    mapping: Dict[str, Optional[str]],
    date_start: str,
) -> List[Dict[str, Optional[str]]]:
    """Turn a ``{code: value}`` mapping into the TOS attribute-dict list.

    Falsy values (``None`` / ``""``) are dropped so callers can pass a wide
    mapping with optional fields left unset. Each emitted attribute carries
    ``date_from=date_start`` and an explicit ``date_to: None`` (open period),
    matching :func:`build_required_attributes` and the ``/entities``
    endpoint's required-present-field expectation.

    This is the generic builder underneath the typed telemetry builders; it is
    also what backs the CLI's generic ``--attr code=value`` escape hatch.

    Args:
        mapping: ``{attribute_code: value}``. Insertion order is preserved in
            the output (Python dicts are ordered), so callers control ordering.
        date_start: ISO-8601 date/datetime; the ``date_from`` for every row.

    Returns:
        Attribute-dict list for :meth:`TOSWriter.create_device`.
    """
    return [
        {"code": code, "value": value, "date_from": date_start, "date_to": None}
        for code, value in mapping.items()
        if value
    ]


def build_sim_card_attributes(
    ip_address: str,
    date_start: str,
    phone_number: Optional[str] = None,
    *,
    serial_number: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    owner: Optional[str] = None,
    status: Optional[str] = "virkt",
    comment: Optional[str] = None,
    extra: Optional[Dict[str, Optional[str]]] = None,
) -> List[Dict[str, Optional[str]]]:
    """Build the attribute list for a ``sim_card`` device.

    A ``sim_card`` does NOT use the canonical device shape — verified against
    the live TOS schema (fleet scan 2026-06-06). ``ip_address`` is the only
    required field (the address the scheduler/probe reaches the station
    through); every other attribute in :data:`SIM_CARD_ATTR_CODES` is optional
    and omitted when falsy.

    ``status`` defaults to ``"virkt"`` (active) — the canonical "device is
    alive" marker, matching :func:`build_required_attributes`. Pass
    ``status=None`` to omit it.

    ``extra`` is an escape hatch for any code not covered by the named
    parameters (backs the CLI ``--attr code=value`` flag); it is merged last so
    it can also override a named value.

    Returns:
        Attribute-dict list for :meth:`TOSWriter.create_device`.
    """
    mapping: Dict[str, Optional[str]] = {
        "ip_address": ip_address,
        "phone_number": phone_number,
        "serial_number": serial_number,
        "provider": provider,
        "model": model,
        "owner": owner,
        "status": status,
        # date_start is its own attribute_value row (matches build_required_
        # attributes + the existing fleet convention / web-UI "Upphafsdagsetning").
        "date_start": date_start,
        "comment": comment,
    }
    if extra:
        mapping.update(extra)
    return attributes_from_mapping(mapping, date_start)


def build_modem_gsm_attributes(
    serial: str,
    model: str,
    owner: str,
    date_start: str,
    *,
    status: Optional[str] = "virkt",
    ip_address: Optional[str] = None,
    phone_number: Optional[str] = None,
    provider: Optional[str] = None,
    mac_address: Optional[str] = None,
    manufacturer: Optional[str] = None,
    io_type: Optional[str] = None,
    modem_subtype: Optional[str] = None,
    comment: Optional[str] = None,
    extra: Optional[Dict[str, Optional[str]]] = None,
) -> List[Dict[str, Optional[str]]]:
    """Build the attribute list for a ``modem_gsm`` (router/modem) device.

    ``modem_gsm`` carries the canonical device core (serial/model/owner/
    status/date_start) plus telemetry-specific optionals discovered by the
    fleet scan (:data:`MODEM_GSM_ATTR_CODES`): ip_address, phone_number,
    provider, mac_address, manufacturer, io_type, subtype, comment.

    ``serial``, ``model``, ``owner`` are required (the device identity);
    everything else is optional and omitted when falsy. ``status`` defaults to
    ``"virkt"``. ``modem_subtype`` maps to the TOS ``subtype`` attribute (e.g.
    ``"3G"``/``"4G"``) — named ``modem_subtype`` here to avoid colliding with
    the entity ``code_entity_subtype``. ``extra`` is the override/escape hatch.

    Returns:
        Attribute-dict list for :meth:`TOSWriter.create_device`.
    """
    mapping: Dict[str, Optional[str]] = {
        "serial_number": serial,
        "model": model,
        "owner": owner,
        "status": status,
        # date_start is its own attribute_value row (matches build_required_
        # attributes + the existing fleet convention / web-UI "Upphafsdagsetning").
        "date_start": date_start,
        "ip_address": ip_address,
        "phone_number": phone_number,
        "provider": provider,
        "mac_address": mac_address,
        "manufacturer": manufacturer,
        "io_type": io_type,
        "subtype": modem_subtype,
        "comment": comment,
    }
    if extra:
        mapping.update(extra)
    return attributes_from_mapping(mapping, date_start)


def iter_optional_attributes(
    firmware: Optional[str] = None,
    comment: Optional[str] = None,
    galvos: Optional[str] = None,
) -> List[Tuple[str, str]]:
    """Return ``(code, value)`` pairs for the supplied optional attributes.

    Empty / ``None`` inputs are dropped so the caller can iterate the result
    directly and call ``upsert_attribute_value`` once per pair. Order matches
    :data:`OPTIONAL_ATTR_CODES`.
    """
    by_code: Dict[str, Optional[str]] = {
        "firmware_version": firmware,
        "comment": comment,
        "galvos": galvos,
    }
    pairs: List[Tuple[str, str]] = []
    for code in OPTIONAL_ATTR_CODES:
        value = by_code[code]
        if value:
            pairs.append((code, value))
    return pairs


def firmware_to_software(firmware: str) -> tuple:
    """Convert a Septentrio firmware version to the TOS ``software_version`` form.

    TOS carries the SAME physical quantity on two attribute codes:
    ``firmware_version`` (Útgáfa fastbúnaðar) and ``software_version``
    (Útgáfa hugbúnaðar). The software chain uses a legacy 2-decimal form —
    the firmware with the patch dot removed: ``5.7.0`` → ``5.70``,
    ``5.3.2`` → ``5.32``. A trailing ``-patch1`` / ``-beta2`` is dropped
    (``5.4.0-patch1`` → ``5.40``).

    Settled from the fleet's own pre-existing values, not from reasoning:
    BUDH and GRVM carry ``5.12`` for ``5.1.2``, GFUM ``5.32`` for ``5.3.2``.
    A 2026-08-19 attempt to read the form as "drop the patch component"
    (``5.1.2`` → ``5.10``) was wrong and put the fleet's only ``5.10`` on
    VMEY; corrected in the 2026-08-22 sweep.

    Returns ``(software_version, warning_or_None)``. Anything that is not a
    clean ``MAJOR.MINOR.PATCH`` passes through unchanged with a warning, so
    a Trimble string — where the two codes are genuinely DIFFERENT
    quantities, not two spellings of one — is never silently mangled.

    Lives here rather than in receivers because both a writer
    (``receivers cfg``) and a reader (:mod:`tostools.audit_version_chains`)
    need it, and tostools cannot import receivers.
    """
    base = firmware.strip()
    for sep in ("-", "_"):
        if sep in base:
            base = base.split(sep, 1)[0]
    parts = base.split(".")
    if len(parts) >= 3 and all(p.isdigit() for p in parts[:3]):
        return parts[0] + "." + "".join(parts[1:]), None
    return (
        firmware,
        f"firmware {firmware!r} is not a clean X.Y.Z version — passing it "
        f"through to software_version unchanged; override with the actual "
        f"value if the receiver uses a different software string.",
    )
