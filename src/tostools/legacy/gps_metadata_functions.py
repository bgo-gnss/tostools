#!/usr/bin/python3.1
#
# Project: gps_metadata_functions
# Authors: Benedikt Ǵunnar Ófeigsson
#          parts are edited TOSTools authored by Tryggvi Hjörvar
# Date: april 2022
#
#

import json
import logging
import os
from datetime import datetime as dt
from datetime import timedelta
from operator import itemgetter
from pathlib import Path, PurePath

import pandas as pd
from gtimes import timefunc as tf
from gtimes.timefunc import datefRinex
from tabulate import tabulate

# F1 step 4: this is the LIVE site-log renderer, and it now takes its QC
# helpers from the top-level module so `legacy/gps_metadata_qc.py` can be
# deleted. site_log() uses exactly three symbols from here —
# get_station_metadata (logger-shim diff only), URL_REST_TOS and
# wgs84toitrf08 (both verified identical) — so a published log is
# unaffected. See docs/architecture/legacy-fork-unification-plan.md.
from .. import gps_metadata_qc as gpsqc
from ..device import (
    PUBLISHED_UNKNOWN_ANTENNA_SERIAL,
    is_synthetic_serial,
    published_radome_serial,
)
from ..exceptions import IdenticalRenderSessionsError
from ..utils.data_quality import IssueSeverity, IssueType, data_quality_manager


def normalize_icelandic_for_gamit(text):
    """
    Convert Icelandic characters to ASCII equivalents for GAMIT format compatibility.

    Args:
        text: String that may contain Icelandic characters

    Returns:
        String with Icelandic characters replaced by ASCII equivalents
    """
    if not text:
        return text

    # Icelandic to ASCII character mapping
    icelandic_to_ascii = {
        "á": "a",
        "Á": "A",  # a with acute accent
        "é": "e",
        "É": "E",  # e with acute accent
        "í": "i",
        "Í": "I",  # i with acute accent
        "ó": "o",
        "Ó": "O",  # o with acute accent
        "ú": "u",
        "Ú": "U",  # u with acute accent
        "ý": "y",
        "Ý": "Y",  # y with acute accent
        "þ": "th",
        "Þ": "Th",  # thorn
        "ð": "d",
        "Ð": "D",  # eth
        "æ": "ae",
        "Æ": "Ae",  # ae ligature
        "ö": "o",
        "Ö": "O",  # o with diaeresis
    }

    # Apply character replacements
    normalized = text
    for icelandic_char, ascii_char in icelandic_to_ascii.items():
        normalized = normalized.replace(icelandic_char, ascii_char)

    return normalized


def get_data_file_path(filename):
    """Absolute path to a ``data/station_config/`` file, checkout or wheel.

    Delegates to :func:`tostools.data_files.data_path`, which checks the repo
    root first (a source checkout's edits must win) and the packaged copy
    second.

    The old ``Path(__file__).parent…`` arithmetic resolved to the repo root for
    an editable install and to ``<venv>/lib/pythonX.Y`` for a wheel, so on
    rek-d01 the site-log renderer died with::

        No such file or directory:
        '<venv>/lib/python3.13/data/station_config/antenna_arp.list'

    i.e. site logs had never been generatable from a wheel install — the same
    shape as the attribute-catalog bug that ``data_files`` was written to fix.
    """
    from ..data_files import data_path

    return str(data_path("station_config", filename))


def print_station_history(*args, **kwargs):
    """Delegator to the WORKING implementation in :mod:`tostools.gps_metadata_functions`.

    F2 step 2. This is the one place in the fork where the live copy was the
    WRONG one to keep, so the delegation points the opposite way to
    :func:`site_log` and :func:`print_station_info` in the sibling module.

    The 161-line implementation that stood here is what ``tosGPS``'s
    ``PrintTOS --format table`` executed, and it raised on every station tried
    — 8/8, ``ValueError: Unknown format code 'f' for object of type 'str'`` at
    the old ``print(string.format(*value))``, or ``IndexError``. The top-level
    copy had already replaced that hand-rolled format-string rendering with
    ``tabulate`` ("avoiding string formatting bugs", its own comment) and
    rendered all of them — but nothing executed it, because ``tosGPS`` imports
    THIS module and only ``__init__._LAZY_EXPORTS`` published the other.

    Both routes now resolve to one implementation. The contact table keeps its
    Icelandic rendering by default, so this is a crash fix and not also a
    silent re-languaging of operator output; ``language="en"`` selects the
    English one.

    Function-local import: the top-level module imports ``gps_metadata_qc``,
    which this package's import graph routes back through here.
    """
    from ..gps_metadata_functions import print_station_history as _live

    return _live(*args, **kwargs)


def getSession(station, session_nr, loglevel=logging.WARNING):
    """ """

    # logging
    module_logger = get_logger(name=__name__)

    session = {key: value for key, value in station.items() if key != "device_history"}
    module_logger.info("Station information: {}".format(session))
    session["device_history"] = station["device_history"][session_nr]
    module_logger.info("session dictionary: {}".format(session))

    return session


def print_station_info(station, loglevel=logging.WARNING, skip_validation=False):
    """
    print station metadata information
    """

    # logging
    module_logger = get_logger(name=__name__)
    module_logger.setLevel(loglevel)

    # print(header)

    stationInfo_list = []
    for item in station["device_history"]:
        module_logger.debug("item: %s", json_print(item))
        try:
            time_from = item["time_from"].strftime("%Y %j %H %M %S")
        except:
            module_logger.warning(
                "time_from has wrong type should be datetime, format is {0}: exiting program ...".format(
                    type(item["time_from"])
                )
            )
            quit()

        try:
            time_to = item["time_to"].strftime("%Y %j %H %M %S")
        except:
            time_to = "9999 999 00 00 00"

        # receiver type

        if "antenna" in item.keys():
            if item["antenna"]["model"] is None:
                antenna_type = "---------------"
            else:
                antenna_type = item["antenna"]["model"]

            # receiver sn
            if item["antenna"]["serial_number"] is None:
                antenna_SN = "---------------"
            elif is_synthetic_serial(item["antenna"]["serial_number"]):
                # TOS mints a synthetic serial ("antenna-<station>-<date>") only
                # because serial_number must be non-empty on every device. Those
                # are INTERNAL KEYS -- move-device --serial matches units by them
                # -- and must never be published as equipment data: only the first
                # 5 characters reach SINEX, so "antenna-eldc-20200129" would be
                # distributed as "anten". The site-log path already translates
                # this (see the antenna branch below, bisected against the live
                # API 2026-08-20); station.info did not, so the raw placeholder
                # leaked into every GAMIT station.info session.
                antenna_SN = PUBLISHED_UNKNOWN_ANTENNA_SERIAL
            else:
                antenna_SN = item["antenna"]["serial_number"]

            # Antenna height and offsets - with data quality monitoring
            antenna_height_base = data_quality_manager.get_antenna_height_safe(
                item, station["marker"]
            )
            monument_height = data_quality_manager.get_monument_height_safe(
                item, station["marker"]
            )
            antenna_height = antenna_height_base + monument_height

            # Safe offset extraction with fallbacks
            try:
                antenna_N = (
                    item["antenna"]["antenna_offset_north"]
                    + item["monument"]["monument_offset_north"]
                )
                antenna_E = (
                    item["antenna"]["antenna_offset_east"]
                    + item["monument"]["monument_offset_east"]
                )
            except KeyError:
                # Handle missing monument offset data
                antenna_N = item["antenna"].get("antenna_offset_north", 0.0)
                antenna_E = item["antenna"].get("antenna_offset_east", 0.0)
                if "monument" not in item:
                    data_quality_manager.report_issue(
                        station=station["marker"],
                        issue_type=IssueType.MISSING_MONUMENT,
                        description="Monument offset data missing - using antenna offsets only",
                        impact="Antenna positioning may be less accurate",
                        fallback_used="monument_offsets = 0.0",
                        session_start=(
                            item.get("time_from", "").strftime("%Y-%m-%d")
                            if item.get("time_from")
                            else None
                        ),
                    )

            if item["antenna"]["antenna_reference_point"] is None:
                antenna_reference_point = "-----"
            else:
                antenna_reference_point = item["antenna"]["antenna_reference_point"]

        else:
            antenna_height = 0.0000
            monument_height = 0.0
            antenna_reference_point = "DHARP"
            antenna_N = 0.0000
            antenna_E = 0.0000
            antenna_type = "---------------"
            antenna_SN = "---------------"

        # Receiver information - with data quality monitoring
        receiver_info = data_quality_manager.get_receiver_info_safe(
            item, station["marker"]
        )
        receiver_type = receiver_info["model"]
        receiver_SN = receiver_info["serial_number"]
        # Same synthetic-serial guard as the antenna above: a placeholder minted
        # for TOS's non-empty constraint is an internal key, not equipment data.
        if is_synthetic_serial(receiver_SN):
            receiver_SN = PUBLISHED_UNKNOWN_ANTENNA_SERIAL
        firmware_version = receiver_info["firmware_version"]

        # Software version with fallback
        try:
            software_version = item["gnss_receiver"].get("software_version", "-----")
            if software_version is None:
                software_version = "-----"
        except KeyError:
            software_version = "-----"

        # radome
        if "radome" in item.keys():
            dome = item["radome"]["model"]
        else:
            dome = "NONE"

        # Validate critical fields before creating GAMIT session line (unless skipped)
        # Skip sessions with missing critical data to prevent GPS processing errors
        critical_data_missing = False
        skip_reasons = []

        if not skip_validation:
            # Check receiver type (critical)
            if receiver_type is None or receiver_type in ["UNKNOWN", "None", ""]:
                critical_data_missing = True
                skip_reasons.append("missing receiver type")

            # Check antenna type (critical)
            if antenna_type is None or antenna_type in ["---------------", "None", ""]:
                critical_data_missing = True
                skip_reasons.append("missing antenna type")

            # Check antenna height (critical - must be valid float)
            if antenna_height is None or not isinstance(antenna_height, (int, float)):
                critical_data_missing = True
                skip_reasons.append("invalid antenna height")

            # Check if monument height was missing (critical for accuracy)
            if monument_height == 0.0 and "monument" not in item:
                critical_data_missing = True
                skip_reasons.append("missing monument data")

        if critical_data_missing:
            # Log the skipped session and report to data quality system
            session_period = f"{time_from} to {time_to}"
            skip_reason_str = ", ".join(skip_reasons)

            data_quality_manager.report_issue(
                station=station["marker"],
                issue_type=IssueType.MISSING_CRITICAL_DATA,
                severity=IssueSeverity.CRITICAL,
                description=f"GAMIT session skipped due to {skip_reason_str}",
                impact="Session excluded from GPS processing to prevent 5cm+ positioning errors",
                fallback_used="session_line_excluded",
                session_start=(
                    item.get("time_from", "").strftime("%Y-%m-%d")
                    if item.get("time_from")
                    else None
                ),
                session_end=(
                    item.get("time_to", "").strftime("%Y-%m-%d")
                    if item.get("time_to")
                    else None
                ),
                context={
                    "session_period": session_period,
                    "receiver_type": receiver_type,
                    "antenna_type": antenna_type,
                    "antenna_height": antenna_height,
                    "monument_height": monument_height,
                },
            )

            module_logger.warning(
                f"Skipping GAMIT session {session_period} for {station['marker']}: {skip_reason_str}"
            )
            continue  # Skip this session - don't add to stationInfo_list

        # header='*SITE  Station Name      Session Start      Session Stop       Ant Ht   HtCod  Ant N    Ant E    Receiver Type         Vers                  SwVer  Receiver SN           Antenna Type     Dome   Antenna SN'
        sessionLine = " {0:4.4}  {1:17.17} {2:17.17}  {3:17.17}  {4: 1.4f}  {5:5.5}  {6: 1.4f}  {7: 1.4f}  {8:20.20}  {9:20.20}  {10:>5.5}  {11:20.20}  {12:15.15}  {13:5.5}  {14:20.20}".format(
            station["marker"].upper(),
            normalize_icelandic_for_gamit(station["name"])[:18],
            time_from,
            time_to,
            antenna_height,
            antenna_reference_point,
            antenna_N,
            antenna_E,
            receiver_type[:21],
            firmware_version[:21],
            software_version[:6],
            receiver_SN[:21],
            antenna_type[:16],
            dome[:6],
            antenna_SN,
        )
        stationInfo_list.append(sessionLine)

    return stationInfo_list

    return session


def sessionsList(station, date_format="%Y-%m-%d %H:%M:%S"):
    """ """

    devices_list = []

    for item in station["device_history"]:
        if date_format:
            if item["time_from"] is None:
                time_from = "None"
            else:
                time_from = item["time_from"].strftime(date_format)

            if item["time_to"] is None:
                time_to = "None"
            else:
                time_to = item["time_to"].strftime(date_format)
        else:
            time_from = item["time_from"]
            time_to = item["time_to"]

        devices_list.append([time_from, time_to])

    return devices_list


def getStationList(subsets={}):
    """ """

    station_list = []
    keyorder = [
        "marker",
        "name",
        "date_from",
        "lon",
        "lat",
        "altitude",
        "operational_class",
        "date_to",
    ]
    stations = gpsqc.search_station(
        "GPS stöð", code="subtype", domains="geophysical", loglevel=logging.WARNING
    )
    for station in stations:
        sta_dict = {}
        for attribute in station["attributes"]:
            if attribute["code"] in ["marker", "operational_class", "name"]:
                sta_dict[attribute["code"]] = attribute["value"]
                if attribute["code"] == "marker":
                    try:
                        sta_dict["date_from"] = dt.strptime(
                            attribute["date_from"], "%Y-%m-%dT%H:%M:%S"
                        )
                    except:
                        sta_dict["date_from"] = None
                    try:
                        sta_dict["date_to"] = dt.strptime(
                            attribute["date_to"], "%Y-%m-%dT%H:%M:%S"
                        )
                    except:
                        sta_dict["date_to"] = None

            elif attribute["code"] in ["lat", "lon", "altitude"]:
                sta_dict[attribute["code"]] = float(attribute["value"])
        station_list.append({k: sta_dict[k] for k in keyorder if k in sta_dict})

    if subsets:
        LMI_station_list = [
            "akur",
            "gusk",
            "heid",
            "hofn",
            "isaf",
            "myva",
            "reyk",
            "alhv",
            "bjtv",
        ]
        HI_station_list = ["krac", "gonh", "ste2", "syrf", "thrc"]
        uknown_station_list = ["s001", "7058"]
        remove_list = LMI_station_list + HI_station_list + uknown_station_list

        tmp_list = []
        for item in station_list:
            if item["marker"] not in remove_list:
                tmp_list.append(item)

        station_list[:] = tmp_list

    return station_list


def print_station_list(station_list, sortby="marker"):
    """ """

    station_list[:] = sorted(station_list, key=itemgetter(sortby))
    [list(item.values()) for item in station_list]

    # print(tabulate(value_list, headers=keylist))

    return station_list


def count_GPS_stations(station_list):
    """ """

    station_list[:] = sorted(station_list, key=itemgetter("date_from"))

    station_count = []
    station_counter = 0
    yearly_addition = total_in_year = 0
    last_item = station_list[0]["date_from"]
    for item in station_list:
        if item["date_from"].year > last_item.year:
            yearly_addition = station_counter - total_in_year
            # print("Total number of stations {}:\t{} stations added in {}".format(station_counter,yearly_addition, last_item.year))
            total_in_year = station_counter
            station_count.append([last_item.year, station_counter, yearly_addition])

        station_counter += 1
        last_item = item["date_from"]
    else:
        yearly_addition = station_counter - total_in_year
        station_count.append([item["date_from"].year, station_counter, yearly_addition])
        # print("Total number of stations {}:\t{} of stations added in {}".format(station_counter,yearly_addition, item['date_from'].year))

    keylist = ["Year", "Total #", "New #"]
    print(tabulate(station_count, headers=keylist))


def _fmt_unit(value, unit: str, placeholder: str) -> str:
    """``30`` → ``"30 m"``; a non-number is kept as given; absent → placeholder."""
    if value in (None, ""):
        return placeholder
    try:
        return f"{float(value):g} {unit}"
    except (TypeError, ValueError):
        return str(value).strip()


def get_radome(device_iter, date_from, date_to, loglevel=logging.WARNING):
    """Radome ``(model, serial)`` for the antenna window ``date_from..date_to``.

    The serial comes from the SAME session that supplies the model, through
    :func:`tostools.device.published_radome_serial` — a TOS placeholder
    (``radome-<STID>-<date>``) or a missing serial publishes blank.
    """

    module_logger = get_logger(name=__name__)
    module_logger.setLevel(loglevel)
    # NOTE: default radome is NONE
    antenna_radome = "NONE"
    antenna_radome_serial = ""

    for item in device_iter:
        module_logger.debug("item: \n%s", json_print(item))
        device = item["device"]
        session_start = device["date_from"]
        session_end = device["date_to"]
        module_logger.debug("-" * 50)
        module_logger.debug("date input: %s - %s", date_from, date_to)
        module_logger.debug("current session: %s - %s", session_start, session_end)

        if date_to:
            if date_to > session_start:
                if session_end and date_from > session_end:
                    pass
                else:
                    antenna_radome = device["model"]
                    antenna_radome_serial = published_radome_serial(
                        device.get("model"), device.get("serial_number")
                    )
                    module_logger.debug("model: %s", antenna_radome)
        else:
            if session_end and session_end <= date_from:
                pass
            else:
                if date_from >= session_start:
                    antenna_radome = device["model"]
                    antenna_radome_serial = published_radome_serial(
                        device.get("model"), device.get("serial_number")
                    )
                    module_logger.debug("model: %s", antenna_radome)

    module_logger.debug("%s", "+" * 50)

    return antenna_radome, antenna_radome_serial


def get_monument_height(device_iter, date_from, date_to, loglevel=logging.WARNING):
    """
    return monument_heigt for given interval
    """

    module_logger = get_logger(name=__name__)
    module_logger.setLevel(loglevel)
    # NOTE: monument_height defaults to 0.0
    monument_height = 0.0

    for item in device_iter:
        module_logger.debug("monument_item: \n%s", json_print(item))
        device = item["device"]
        session_start = device["date_from"]
        session_end = device["date_to"]
        module_logger.debug("date_to: %s ", date_to)
        module_logger.debug("-" * 50)
        module_logger.debug("date input: %s - %s", date_from, date_to)
        module_logger.debug("current session: %s - %s", session_start, session_end)

        raw_height = device.get("monument_height")
        if date_to:
            if date_to > session_start:
                if session_end and date_from > session_end:
                    pass
                else:
                    monument_height = (
                        float(raw_height) if raw_height is not None else 0.0
                    )
                    module_logger.debug("monument_height: %s", raw_height)
        else:
            if session_end and session_end < date_from:
                pass
            else:
                if date_from >= session_start:
                    monument_height = (
                        float(raw_height) if raw_height is not None else 0.0
                    )
                    module_logger.debug("monument_height: %s", raw_height)

    module_logger.debug("%s", "+" * 50)

    return monument_height


def _igs_agency_section(header, data):
    """Render a §11/§12 agency block from an injected agency dict.

    ``data`` is the shape produced by receivers' ``resolve_sitelog_agencies``:
    ``{"name_lines": [...], "abbrev": str, "address": [...], "contact_name": str,
    "phone": str, "email": str}`` — or None for the empty (template) block, as
    M3G renders an unused §12. Multi-line Agency / Mailing Address use the IGS
    continuation form (``                              : line2``).
    """
    cont = "                              : "
    if data is None:
        agency_lines = "     Agency                   : (multiple lines)\n"
        abbrev = "(A10)"
        address_lines = "     Mailing Address          : (multiple lines)\n"
        contact_name = phone = email = ""
    else:
        names = [ln for ln in (data.get("name_lines") or []) if ln] or [""]
        agency_lines = f"     Agency                   : {names[0]}\n"
        for ln in names[1:]:
            agency_lines += f"{cont}{ln}\n"
        abbrev = data.get("abbrev") or ""
        addr = [ln for ln in (data.get("address") or []) if ln] or [""]
        address_lines = f"     Mailing Address          : {addr[0]}\n"
        for ln in addr[1:]:
            address_lines += f"{cont}{ln}\n"
        contact_name = data.get("contact_name") or ""
        phone = data.get("phone") or ""
        email = data.get("email") or ""
    return (
        f"\n{header}\n\n"
        f"{agency_lines}"
        f"     Preferred Abbreviation   : {abbrev}\n"
        f"{address_lines}"
        f"     Primary Contact\n"
        f"       Contact Name           : {contact_name}\n"
        f"       Telephone (primary)    : {phone}\n"
        f"       Telephone (secondary)  : \n"
        f"       Fax                    : \n"
        f"       E-mail                 : {email}\n"
        f"     Secondary Contact\n"
        f"       Contact Name           : \n"
        f"       Telephone (primary)    : \n"
        f"       Telephone (secondary)  : \n"
        f"       Fax                    : \n"
        f"       E-mail                 : \n"
        f"     Additional Information   : (multiple lines)"
    )


def _fmt_igs_date(value, placeholder="CCYY-MM-DDThh:mmZ"):
    """TOS date string/None → IGS ``CCYY-MM-DDThh:mmZ`` (tolerant parse)."""
    if not value:
        return placeholder
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.strptime(str(value)[:19], fmt).strftime("%Y-%m-%dT%H:%MZ")
        except ValueError:
            continue
    return placeholder


def dialable_tos_phone(value, country_code="+354"):
    """Render a TOS-sourced phone number so it is dialable from abroad.

    TOS stores Icelandic numbers bare (``"5226000"``); an IGS site log is read
    worldwide, so §11-§13 must carry the country code. §11 got this right by
    hardcoding ``+354 `` into its f-string, §12 did not and published the bare
    number whenever the responsible agency differed from the point of contact.

    **Idempotent** — a value that already starts with ``+`` is returned
    unchanged, so this cannot produce ``+354 +354 5226000``. Empty stays empty
    (the site log's own "unknown field" convention is a blank, not a
    placeholder).

    Deliberately NOT applied to the ``agencies`` rendering path: those values
    come from ``gps-config-data/agencies.yaml``, which owns its own formatting
    (its comment makes the country code REQUIRED in the value) and can carry
    non-Icelandic agencies, where a ``+354`` default would be wrong.
    """
    text = str(value or "").strip()
    if not text or text.startswith("+"):
        return text
    return f"{country_code} {text}"


# GNSS constellation attribute codes, canonical order (baseline first).
_CONSTELLATION_CODES = ("GPS", "GLO", "GAL", "BDS", "QZSS", "SBAS", "IRN")


def satellite_system_from_toggles(device):
    """Compose the IGS site-log §3.3 Satellite System string from a receiver
    device dict's constellation toggles (those set ``'true'``), joined with
    ``+``. ``tos audit constellations`` populates the toggles from the recorded
    data. Falls back to the ``"GPS"`` fleet baseline when none are set — so an
    un-populated receiver renders no worse than the historical hardcoded value.
    """
    codes = [
        c
        for c in _CONSTELLATION_CODES
        if str(device.get(c) or "").strip().lower() == "true"
    ]
    return "+".join(codes) if codes else "GPS"


# TOS monument `model` → (IGS §3.1 "Monument Description", "Monument Foundation").
# IS→EN translation — attribute_codes.yaml `infrastructure_type` documents this gap
# (the renderer used to hardcode STEEL MAST / STEEL RODS for every monument).
# Foundation values are best-effort — confirm per-mark (mostly basalt bedrock in IS).
MONUMENT_MODEL_TO_IGS = {
    "GPS stál-fjórfótur": ("STEEL QUADRIPOD", "BEDROCK"),
    "GPS stál-staur": ("STEEL MAST", "BEDROCK"),
    "steyptur stöpull": ("PILLAR", "CONCRETE"),
    "pinni": ("ROCK PIN", "BEDROCK"),
    "Shallow Drilled Braced Monument": (
        "SCIGN SHORT DRILL-BRACED STAINLESS STEEL",
        "BASALT BEDROCK",
    ),
    "Short Drilled Braced Monument (SDBM)": (
        "SCIGN SHORT DRILL-BRACED STAINLESS STEEL",
        "BASALT BEDROCK",
    ),
    "stál stöng": ("STEEL ROD", "BEDROCK"),
    "GPS stöng á þaki": ("STEEL ROD", "ROOF"),
    "stöng á bolta á hrauni": ("STEEL ROD", "LAVA BEDROCK"),
}


def site_log(
    station_identifier,
    loglevel=logging.WARNING,
    report_type="UPDATE",
    previous_log="",
    modified_sections="1",
    agencies=None,
    prepared_by="GNSS Operator",
    prepared_email="gnss-epos@vedur.is",
    monument_number="00",
    country_code="ISL",
    station=None,
    device_sessions=None,
):
    """Render the IGS v2.0 site log for ``station_identifier`` from TOS.

    This is the canonical site-log renderer (proven M3G-identical format).
    New keyword args keep it the single source of truth for both the
    ``tos sitelog`` CLI and receivers' EPOS dissemination:

    - ``agencies``: role-guided §11/§12/§13 data (receivers
      ``resolve_sitelog_agencies`` shape: poc/responsible/data_center).
      None keeps the legacy TOS-contact rendering (CLI behaviour).
    - ``previous_log``/``modified_sections``: §0 M3G dated-series chain.
    - ``monument_number``/``country_code``: the nine-character ID parts.
    - ``station``/``device_sessions``: injectable pre-fetched metadata
      (offline tests / callers with their own TOS access); both default to
      a live TOS fetch when None.
    """

    module_logger = get_logger(name=__name__)
    module_logger.setLevel(loglevel)

    module_logger.info(station_identifier)

    if station is None or device_sessions is None:
        # station = gps_metadata(station_identifier, url_rest_tos, loglevel=logging.CRITICAL)
        station, devices_history = gpsqc.get_station_metadata(
            station_identifier, gpsqc.URL_REST_TOS, loglevel=loglevel
        )
        # [NOTE: testing device history]
        module_logger.debug("devices_history: %s", json_print(devices_history))
        # §3 constellation sub-periods: build the flat device-session list via
        # the new devices composer with the full site-log attribute set
        # (SITELOG_GPS_ATTRIBUTE_CODES — adds GAL/BDS/QZSS/SBAS/IRN + azimuth on
        # top of the legacy GPS/GLO). A mid-tenure constellation change (e.g. a
        # GAL toggle added part-way through a receiver's tenure) then surfaces
        # as a distinct §3 receiver block. The legacy get_device_sessions
        # slicer drops such misaligned sub-windows via its pair-based dedup
        # (docs/architecture/synthesis-legacy-divergence.md, Bug 1).
        from ..api.tos_client import TOSClient
        from ..devices import SITELOG_GPS_ATTRIBUTE_CODES
        from ..devices import device_sessions as _compose_device_sessions

        client = TOSClient(base_url=gpsqc.URL_REST_TOS)
        device_sessions = _compose_device_sessions(
            client, devices_history, codes=SITELOG_GPS_ATTRIBUTE_CODES
        )

    # devices_used = ["gnss_receiver", "antenna", "radome", "monument"]
    module_logger.debug("deveces_sessions: %s", json_print(device_sessions))
    module_logger.debug("station: %s", json_print(station))

    # sessions_start = iter(sorted(session["device"]["date_from"] for session in device_sessions if session["device"]["code_entity_subtype"] == "gnss_receiver"))
    # sessions = list(
    #     session
    #     for session in device_sessions
    #     if session["device"]["code_entity_subtype"] == "gnss_receiver"
    # )
    # sessions.sort(key=lambda x: x["device"]["date_from"])
    # for session in sessions:
    #     module_logger.debug(
    #         "session: %s\n%s",
    #         session["device"]["code_entity_subtype"],
    #         json_print(session),
    #     )

    # NOTE: 1.   Site Identification of the GNSS Monument
    site_name = station.get("name") or ""
    marker = (station.get("marker") or "").upper()
    nine_char = f"{marker}{monument_number}{country_code}"
    iers_domes = station.get("iers_domes_number") or ""
    cdp_num = station.get("cdp_num") or "(A4)"
    monument_height = "(m)"
    monument_inscription = ""
    monument_marker_description = ""
    monument_description = ""
    foundation = ""
    foundation_depth = "(m)"
    # Monument offsets default to 0.0 — a station with no (open) monument
    # session must not NameError in the antenna loop below.
    monument_offset_north_fl = 0.0
    monument_offset_east_fl = 0.0

    monument_iter = (
        session
        for session in device_sessions
        if session["device"]["code_entity_subtype"] == "monument"
    )
    for item in monument_iter:
        if item["time_to"] is None:
            device = item.get("device", {})

            # monument_height_fl = float(device.get("monument_height", 0.0))
            monument_height_fl = device["monument_height"]
            if monument_height_fl is None:
                monument_height_fl = device["antenna_height"]

            if monument_height_fl is None:
                monument_height_fl = 0.0
            else:
                monument_height_fl = float(monument_height_fl)

            monument_offset_north = device["antenna_offset_north"]
            if monument_offset_north is None:
                monument_offset_north_fl = 0.0
            else:
                monument_offset_north_fl = float(monument_offset_north)

            monument_offset_east = device["antenna_offset_east"]
            if monument_offset_east is None:
                monument_offset_east_fl = 0.0
            else:
                monument_offset_east_fl = float(monument_offset_east)

            monument_height = f"{monument_height_fl} m"
            monument_inscription = device.get("inscription") or ""
            monument_marker_description = device.get("marker_description") or ""
            monument_description, foundation = MONUMENT_MODEL_TO_IGS.get(
                device.get("model") or "", ("STEEL MAST", "STEEL RODS")
            )
            # `or`, not `.get(code, default)`: the composer now REQUESTs these
            # codes (devices.SITELOG_GPS_ATTRIBUTE_CODES), so an absent attribute
            # arrives as an explicit None value rather than a missing key. The
            # default-form returned that None and then did `None + " m"`
            # (TypeError) / rendered the literal string "None".
            foundation_depth = device.get("foundation_depth") or "(m)"
            if foundation_depth != "(m)":
                foundation_depth = foundation_depth + " m"

    # The survey mark is part of the monument, so TOS keeps it there (code
    # created 2026-11-28); a station-level value is a legacy fallback only.
    marker_description = (
        monument_marker_description
        or station.get("marker_description")
        or "(CHISELLED CROSS/DIVOT/BRASS NAIL/etc)"
    )
    station_start_date = _fmt_igs_date(
        station.get("date_start"), placeholder="(CCYY-MM-DDThh:mmZ)"
    )
    geological_characteristic = (station.get("geological_characteristic") or "").upper()
    bedrock_type = (station.get("bedrock_type") or "").upper()
    bedrock_condition = (station.get("bedrock_condition") or "").upper()
    fracture_spacing = (
        station.get("fracture_spacing")
        or "(0 cm/1-10 cm/11-50 cm/51-200 cm/over 200 cm)"
    )
    fault_zone = (station.get("is_near_fault_zones") or "NO").upper()
    # IGS wants YES/NO. TOS types this attribute as a boolean (constraint
    # ^(true|false)$) and ~100 of 118 GPS stations store true/false, which
    # used to publish "TRUE"/"FALSE"; older rows hold Icelandic já/nei.
    if fault_zone in ("NEI", "FALSE"):
        fault_zone = "NO"
    elif fault_zone in ("JÁ", "JA", "TRUE"):
        fault_zone = "YES"
    # Keep YES/NO unchanged

    # NOTE: 2.   Site Location Information
    # None-guard: a station missing surveyed coordinates renders placeholders
    # instead of crashing in the ITRF transform / float formatting.
    llh = (station.get("lat"), station.get("lon"), station.get("altitude"))
    if all(v is not None for v in llh):
        itrf = gpsqc.wgs84toitrf08.transform(*llh)
        coord_keys = ["X", "Y", "Z", "lat", "lon", "alt"]
        coordinates = dict(zip(coord_keys, (*itrf, *llh)))
    else:
        coordinates = {}

    city = station.get("city", station.get("name") or "")
    state = station.get("state", "N/A")
    # Country name/code translation table for IGS compliance
    country_translation = {
        # Icelandic names
        "Ísland": "ISL",
        "Island": "ISL",
        # English names
        "Iceland": "ISL",
        # Nordic countries (common in region)
        "Norge": "NOR",
        "Norway": "NOR",
        "Danmark": "DNK",
        "Denmark": "DNK",
        "Sverige": "SWE",
        "Sweden": "SWE",
        "Suomi": "FIN",
        "Finland": "FIN",
        # Add more as needed
    }

    raw_country = station.get("country", "Iceland")
    # If it's already a 3-letter ISO code, use it; otherwise translate
    if len(raw_country) == 3 and raw_country.isupper():
        country = raw_country  # Already ISO 3166-1 alpha-3 code
    else:
        country = country_translation.get(raw_country, "ISL")  # Default to ISL
    # TOS `tectonic_plate` (authoritative since 2026-08-19) carries a human
    # name — "North America" / "Eurasia". Map it to the IGS site-log plate name;
    # fall back to the legacy station-plate file (EURA/NOAM codes) only when TOS
    # has no value (or a value we do not recognise).
    _tos_plate = (station.get("tectonic_plate") or "").strip().lower()
    _tos_plate_names = {
        "north america": "NORTH AMERICAN",
        "eurasia": "EURASIAN",
    }
    tectonic_plate = _tos_plate_names.get(_tos_plate, "")
    if tectonic_plate == "":
        plate_name = {
            "EURA": "EURASIAN",
            "NOAM": "NORTH AMERICAN",
        }
        try:
            plate_short = grep_line_aslist(get_data_file_path("station-plate"), marker)[
                1
            ]
            tectonic_plate = plate_name[plate_short] if plate_short != "" else "UNKNOWN"
        except (IndexError, KeyError, OSError):
            tectonic_plate = "UNKNOWN"

    def decimal_to_dms(decimal_deg, is_longitude=False):
        """Convert decimal degrees to IGS ±DDMMSS.SS (lat) / ±DDDMMSS.SS (lon)."""
        if not decimal_deg:
            return ""

        is_negative = decimal_deg < 0
        abs_deg = abs(decimal_deg)

        degrees = int(abs_deg)
        minutes = int((abs_deg - degrees) * 60)
        seconds = ((abs_deg - degrees) * 60 - minutes) * 60

        # Longitude degrees are always three digits (e.g. -0155648.15).
        if is_longitude:
            dms_str = f"{degrees:03d}{minutes:02d}{seconds:05.2f}"
        else:
            dms_str = f"{degrees:02d}{minutes:02d}{seconds:05.2f}"

        return f"{'-' if is_negative else '+'}{dms_str}"

    # Pre-format so a missing-coordinate station renders blanks, not a crash.
    def _fmt_m(key):
        v = coordinates.get(key)
        return f"{v:.3f}" if v is not None else ""

    x_coordinate = _fmt_m("X")
    y_coordinate = _fmt_m("Y")
    z_coordinate = _fmt_m("Z")
    latitude = decimal_to_dms(coordinates.get("lat"))
    longitude = decimal_to_dms(coordinates.get("lon"), is_longitude=True)
    alt_v = coordinates.get("alt")
    elevation = f"{alt_v:.1f}" if alt_v is not None else ""

    # NOTE: 3.   GNSS Receiver Information
    receiver_list = list(
        session
        for session in device_sessions
        if session["device"]["code_entity_subtype"] == "gnss_receiver"
    )
    receiver_list.sort(key=lambda x: x["device"]["date_from"])
    from ..devices import (
        absorb_short_boundary_sessions,
        coalesce_render_sessions,
        find_identical_render_sessions,
    )

    # Record — but do NOT yet refuse — identical adjacent slices in the RAW list.
    # The coalescer below legitimately absorbs these (NYLA's GPS-toggle day,
    # ISAK's firmware/QZSS day), so they are not fatal here; they are still a TOS
    # date misalignment the operator should learn about. The FINAL list is
    # re-checked after the repairs and that check IS fatal — see below.
    _check_identical_render_sessions(
        find_identical_render_sessions(
            receiver_list, _receiver_render_signature, section="3"
        ),
        station_identifier=station_identifier,
        section="3",
        logger=module_logger,
        strict=False,
    )
    # Coalesce phantom sub-windows: a TOS attribute period misaligned by a
    # day or two from the real equipment change (e.g. NYLA's GPS constellation
    # toggle entered with date_from one day after the receiver install) splits
    # one physical receiver into adjacent §3 blocks that render identically.
    # Merge adjacent contiguous rows whose render signature — receiver type,
    # serial, firmware, and the fallback-resolved satellite system — is equal.
    # Real constellation changes (GPS+GLO → GPS+GLO+GAL) differ in the
    # satellite-system component and are preserved. See
    # devices.coalesce_render_sessions.

    receiver_list = coalesce_render_sessions(
        receiver_list,
        lambda d: (
            d.get("id_entity"),
            d.get("model"),
            satellite_system_from_toggles(d),
            d.get("serial_number"),
            d.get("firmware_version"),
        ),
    )
    # Then absorb slivers the signature match cannot reach: a constellation
    # period entered a day or two off the equipment change leaves a one-day
    # block between two states of the SAME box. ISAK's firmware bump
    # (2026-08-01) and QZSS/SBAS closure (2026-08-02) produced exactly that.
    # Identity here deliberately excludes the satellite system — its
    # disagreement is the artifact being absorbed — so a real receiver swap or
    # firmware upgrade is still never merged.
    receiver_list = absorb_short_boundary_sessions(
        receiver_list,
        lambda d: (
            d.get("id_entity"),
            d.get("model"),
            d.get("serial_number"),
            d.get("firmware_version"),
        ),
    )
    # The list that will actually be rendered. Anything still identical here is a
    # phantom era in the site log itself, so refuse to emit it.
    _check_identical_render_sessions(
        find_identical_render_sessions(
            receiver_list, _receiver_render_signature, section="3"
        ),
        station_identifier=station_identifier,
        section="3",
        logger=module_logger,
        strict=True,
    )
    receiver_info = "\n3.   GNSS Receiver Information\n\n"
    for session_nr, session in enumerate(receiver_list):
        device = session["device"]
        device_type = device.get("model") or ""
        satellite_system = satellite_system_from_toggles(device)
        serial_number = device.get("serial_number") or "000000"
        # A synthetic serial (<subtype>-<STID>-<YYYYMMDD>) is a TOS-INTERNAL key,
        # minted only because TOS requires serial_number to be non-empty (radomes
        # never have a factory serial; antennas and steel monuments frequently do
        # not either). Only the first 5 characters of this field reach SINEX, so
        # publishing ELDC's "antenna-eldc-20200129" would distribute "anten"
        # worldwide as though it were equipment data. The IGS instructions define
        # no placeholder for an unknown serial -- the only guidance is "if an
        # answer in an optional field is unknown, try to learn the answer for the
        # next log update" -- so the correct published value is an empty field.
        if is_synthetic_serial(serial_number):
            serial_number = "000000"
        firmware_version = device.get("firmware_version") or ""
        # TOS code `elevation_cutoff` (receiver tracking mask). The renderer
        # used to read the misspelt `elevation_cuttoff`, which no TOS code
        # matches. Absent → 0 deg: the fleet's PolaRx5s track to the horizon.
        elevation_cuttoff = _fmt_unit(
            device.get("elevation_cutoff") or device.get("elevation_cuttoff"),
            "deg",
            "0 deg",
        )
        date_installed = _fmt_igs_date(device.get("date_from"))
        date_removed = _fmt_igs_date(device.get("date_to"))
        temperature_stab = device.get("temperature_stab") or "(deg C) +/- (deg C)"
        add_information = device.get("add_information") or "(multiple lines)"

        # Fixed 5-column label field so the colons stay aligned with the 5-space
        # continuation rows once the number reaches two digits (3.10+). Writing
        # "3.{n}  " is correct only for 3.1-3.9; ISAK reached 3.17.
        receiver_info += (
            f"{f'3.{session_nr + 1}':<5}Receiver Type            : {device_type}\n"
            f"     Satellite System         : {satellite_system}\n"
            f"     Serial Number            : {serial_number}\n"
            f"     Firmware Version         : {firmware_version}\n"
            f"     Elevation Cutoff Setting : {elevation_cuttoff}\n"
            f"     Date Installed           : {date_installed}\n"
            f"     Date Removed             : {date_removed}\n"
            f"     Temperature Stabiliz.    : {temperature_stab}\n"
            f"     Additional Information   : {add_information}\n\n"
        )
    receiver_info += (
        "3.x  Receiver Type            : (A20, from rcvr_ant.tab; see instructions)\n"
        "     Satellite System         : (GPS+GLO+GAL+BDS+QZSS+IRNSS+SBAS)\n"
        "     Serial Number            : (A20, but note the first A5 is used in SINEX)\n"
        "     Firmware Version         : (A11)\n"
        "     Elevation Cutoff Setting : (deg)\n"
        "     Date Installed           : (CCYY-MM-DDThh:mmZ)\n"
        "     Date Removed             : (CCYY-MM-DDThh:mmZ)\n"
        "     Temperature Stabiliz.    : (none or tolerance in degrees C)\n"
        "     Additional Information   : (multiple lines)\n\n"
    )

    # NOTE: 4.   GNSS Antenna Information
    antenna_list = list(
        session
        for session in device_sessions
        if session["device"]["code_entity_subtype"] == "antenna"
    )
    antenna_list.sort(key=lambda x: x["device"]["date_from"])
    module_logger.debug("antenna_list: \n%s", json_print(antenna_list))
    # §4 has NO coalescing repair (that asymmetry is exactly how HRIC's 16-hour
    # duplicate reached M3G), so this is the only thing between a misaligned TOS
    # attribute period and a published phantom antenna era.
    _check_identical_render_sessions(
        find_identical_render_sessions(
            antenna_list, _antenna_render_signature, section="4"
        ),
        station_identifier=station_identifier,
        section="4",
        logger=module_logger,
        strict=True,
    )
    antenna_info = "\n4.   GNSS Antenna Information\n\n"
    for session_nr, session in enumerate(antenna_list):
        # antenna_height = 0.0
        device = session["device"]
        module_logger.debug("device: \n%s", json_print(device))

        device_type = device.get("model") or ""
        serial_number = device.get("serial_number") or "000000"
        # A synthetic serial (<subtype>-<STID>-<YYYYMMDD>) is a TOS-INTERNAL key,
        # minted only because TOS requires serial_number to be non-empty (radomes
        # never have a factory serial; antennas and steel monuments frequently do
        # not either). Only the first 5 characters of this field reach SINEX, so
        # publishing ELDC's "antenna-eldc-20200129" would distribute "anten"
        # worldwide as though it were equipment data. The IGS instructions define
        # no placeholder for an unknown serial -- the only guidance is "if an
        # answer in an optional field is unknown, try to learn the answer for the
        # next log update" -- so the correct published value is an empty field.
        # Publish "0000", NOT an empty field. The IGS instruction to leave an
        # unknown optional answer empty is overridden here by the publishing
        # target: M3G REFUSES an empty antenna serial with HTTP 422 'check the
        # "Antenna" section'. Proved by bisecting VMEY's site log against the
        # live API (2026-08-20) with every other field held constant — see
        # PUBLISHED_UNKNOWN_ANTENNA_SERIAL. This is the generator `tosGPS
        # sitelog` publishes through, so fixing only core/site_log.py would
        # leave the published artefact unchanged.
        if is_synthetic_serial(serial_number):
            serial_number = PUBLISHED_UNKNOWN_ANTENNA_SERIAL
        arp = device.get("antenna_reference_point") or "BPA"
        if arp == "DHARP":
            arp = grep_line_aslist(get_data_file_path("antenna_arp.list"), device_type)[
                1
            ]

        if device["monument_height"]:
            antenna_height = device["monument_height"]
        else:
            antenna_height = device["antenna_height"]

        if antenna_height is None:
            antenna_height = 0.0
        else:
            antenna_height = float(antenna_height)

        module_logger.debug("antenna_height: %s", antenna_height)
        monument_iter = (  # go through monent an pick the right monument_height
            session
            for session in device_sessions
            if session["device"]["code_entity_subtype"] == "monument"
        )
        monument_height_fl = get_monument_height(
            monument_iter, device["date_from"], device["date_to"]
        )
        module_logger.debug("monument_height_fl: %s", monument_height_fl)

        antenna_height = "{0:.4f}".format(antenna_height + monument_height_fl)

        antenna_offset_north = device["antenna_offset_north"]
        if antenna_offset_north is None:
            antenna_offset_north_fl = 0.0
        else:
            antenna_offset_north_fl = float(antenna_offset_north)
        antenna_offset_north = "{0:.4f}".format(
            antenna_offset_north_fl + monument_offset_north_fl
        )

        antenna_offset_east = device["antenna_offset_east"]
        if antenna_offset_east is None:
            antenna_offset_east_fl = 0.0
        else:
            antenna_offset_east_fl = float(antenna_offset_east)
        antenna_offset_east = "{0:.4f}".format(
            antenna_offset_east_fl + monument_offset_east_fl
        )

        # §4 Alignment from True N — antenna azimuth (Áttarhorn). Absent → 0.0
        # (north-aligned default; the rare non-zero survey is a
        # `tos audit missing-attributes` recommended reminder).
        _az = device.get("azimuth")
        if _az in (None, ""):
            _az = device.get("antenna_alignment")  # legacy field, if ever set
        try:
            alignment = f"{float(_az):.1f}" if _az not in (None, "") else "0.0"
        except (TypeError, ValueError):
            alignment = "0.0"
        # NOTE: radome is moved to the end of for loop as it needs end dates

        # TOS codes `cable_type` / `cable_length` (device scope). The renderer
        # used to read `antenna_cable_*`, which no TOS code matches.
        cable_type = (
            device.get("cable_type")
            or device.get("antenna_cable_type")
            or "(vendor & type number)"
        )
        cable_length = _fmt_unit(
            device.get("cable_length") or device.get("antenna_cable_length"),
            "m",
            "(m)",
        )

        date_installed = _fmt_igs_date(device.get("date_from"))
        date_removed = _fmt_igs_date(device.get("date_to"))

        add_information = device.get("add_information") or "(multiple lines)"

        # NOTE: checking RADOME
        radome_iter = (
            session
            for session in device_sessions
            if session["device"]["code_entity_subtype"] == "radome"
        )

        antenna_radome, antenna_radome_serial = get_radome(
            radome_iter,
            device["date_from"],
            device["date_to"],
            loglevel=logging.WARNING,
        )
        module_logger.debug("antenna_radome: %s", antenna_radome)
        module_logger.debug("antenna_radome_serial: %s", antenna_radome_serial)

        antenna_info += (
            # Fixed 5-column label field — same reason as §3 above.
            f"{f'4.{session_nr + 1}':<5}Antenna Type             : {device_type:<16}{antenna_radome}\n"
            # ASH701073.1     SNOW
            f"     Serial Number            : {serial_number}\n"
            f"     Antenna Reference Point  : {arp[-3:]}\n"
            f"     Marker->ARP Up Ecc. (m)  :   {antenna_height}\n"
            f"     Marker->ARP North Ecc(m) :   {antenna_offset_north}\n"
            f"     Marker->ARP East Ecc(m)  :   {antenna_offset_east}\n"
            f"     Alignment from True N    : {alignment}\n"
            f"     Antenna Radome Type      : {antenna_radome}\n"
            f"     Radome Serial Number     : {antenna_radome_serial}\n"
            f"     Antenna Cable Type       : {cable_type}\n"
            f"     Antenna Cable Length     : {cable_length}\n"
            f"     Date Installed           : {date_installed}\n"
            f"     Date Removed             : {date_removed}\n"
            f"     Additional Information   : {add_information}\n\n"
        )
    antenna_info += (
        "4.x  Antenna Type             : (A20, from rcvr_ant.tab; see instructions)\n"
        "     Serial Number            : (A*, but note the first A5 is used in SINEX)\n"
        '     Antenna Reference Point  : (BPA/BCR/XXX from "antenna.gra"; see instr.)\n'
        "     Marker->ARP Up Ecc. (m)  : (F8.4)\n"
        "     Marker->ARP North Ecc(m) : (F8.4)\n"
        "     Marker->ARP East Ecc(m)  : (F8.4)\n"
        "     Alignment from True N    : (deg; + is clockwise/east)\n"
        "     Antenna Radome Type      : (A4 from rcvr_ant.tab; see instructions)\n"
        "     Radome Serial Number     : \n"
        "     Antenna Cable Type       : (vendor & type number)\n"
        "     Antenna Cable Length     : (m)\n"
        "     Date Installed           : (CCYY-MM-DDThh:mmZ)\n"
        "     Date Removed             : (CCYY-MM-DDThh:mmZ)\n"
        "     Additional Information   : (multiple lines)\n\n"
    )

    other_info = (
        "\n"
        "5.   Surveyed Local Ties\n"
        "\n"
        "5.x  Tied Marker Name         : \n"
        "     Tied Marker Usage        : (SLR/VLBI/LOCAL CONTROL/FOOTPRINT/etc)\n"
        "     Tied Marker CDP Number   : (A4)\n"
        "     Tied Marker DOMES Number : (A9)\n"
        "     Differential Components from GNSS Marker to the tied monument (ITRS)\n"
        "       dx (m)                 : (m)\n"
        "       dy (m)                 : (m)\n"
        "       dz (m)                 : (m)\n"
        "     Accuracy (mm)            : (mm)\n"
        "     Survey method            : (GPS CAMPAIGN/TRILATERATION/TRIANGULATION/etc)\n"
        "     Date Measured            : (CCYY-MM-DDThh:mmZ)\n"
        "     Additional Information   : (multiple lines)\n"
        "\n"
        "\n"
        "6.   Frequency Standard\n"
        "\n"
        "6.x  Standard Type            : (INTERNAL or EXTERNAL H-MASER/CESIUM/etc)\n"
        "       Input Frequency        : (if external)\n"
        "       Effective Dates        : (CCYY-MM-DD/CCYY-MM-DD)\n"
        "       Notes                  : (multiple lines)\n"
        "\n"
        "\n"
        "7.   Collocation Information\n"
        "\n"
        "7.x  Instrumentation Type     : (GPS/GLONASS/DORIS/PRARE/SLR/VLBI/TIME/etc)\n"
        "       Status                 : (PERMANENT/MOBILE)\n"
        "       Effective Dates        : (CCYY-MM-DD/CCYY-MM-DD)\n"
        "       Notes                  : (multiple lines)\n"
        "\n"
        "\n"
        "8.   Meteorological Instrumentation\n"
        "\n"
        "8.1.x  Humidity Sensor Model  : \n"
        "       Manufacturer           : \n"
        "       Serial Number          : \n"
        "       Data Sampling Interval : (sec)\n"
        "       Accuracy (% rel h)     : (% rel h)\n"
        "       Aspiration             : (UNASPIRATED/NATURAL/FAN/etc)\n"
        "       Height Diff to Ant     : (m)\n"
        "       Calibration date       : (CCYY-MM-DD)\n"
        "       Effective Dates        : (CCYY-MM-DD/CCYY-MM-DD)\n"
        "       Notes                  : (multiple lines)\n"
        "\n"
        "8.2.x  Pressure Sensor Model  : \n"
        "       Manufacturer           : \n"
        "       Serial Number          : \n"
        "       Data Sampling Interval : (sec)\n"
        "       Accuracy               : (hPa)\n"
        "       Height Diff to Ant     : (m)\n"
        "       Calibration date       : (CCYY-MM-DD)\n"
        "       Effective Dates        : (CCYY-MM-DD/CCYY-MM-DD)\n"
        "       Notes                  : (multiple lines)\n"
        "\n"
        "8.3.x  Temp. Sensor Model     : \n"
        "       Manufacturer           : \n"
        "       Serial Number          : \n"
        "       Data Sampling Interval : (sec)\n"
        "       Accuracy               : (deg C)\n"
        "       Aspiration             : (UNASPIRATED/NATURAL/FAN/etc)\n"
        "       Height Diff to Ant     : (m)\n"
        "       Calibration date       : (CCYY-MM-DD)\n"
        "       Effective Dates        : (CCYY-MM-DD/CCYY-MM-DD)\n"
        "       Notes                  : (multiple lines)\n"
        "\n"
        "8.4.x  Water Vapor Radiometer : \n"
        "       Manufacturer           : \n"
        "       Serial Number          : \n"
        "       Distance to Antenna    : (m)\n"
        "       Height Diff to Ant     : (m)\n"
        "       Calibration date       : (CCYY-MM-DD)\n"
        "       Effective Dates        : (CCYY-MM-DD/CCYY-MM-DD)\n"
        "       Notes                  : (multiple lines)\n"
        "\n"
        "8.5.x  Other Instrumentation  : (multiple lines)\n"
        "\n"
        "\n"
        "9.   Local Ongoing Conditions Possibly Affecting Computed Position\n"
        "\n"
        "9.1.x  Radio Interferences    : (TV/CELL PHONE ANTENNA/RADAR/etc)\n"
        "       Observed Degradations  : (SN RATIO/DATA GAPS/etc)\n"
        "       Effective Dates        : (CCYY-MM-DD/CCYY-MM-DD)\n"
        "       Additional Information : (multiple lines)\n"
        "\n"
        "9.2.x  Multipath Sources      : (METAL ROOF/DOME/VLBI ANTENNA/etc)\n"
        "       Effective Dates        : (CCYY-MM-DD/CCYY-MM-DD)\n"
        "       Additional Information : (multiple lines)\n"
        "\n"
        "9.3.x  Signal Obstructions    : (TREES/BUILDINGS/etc)\n"
        "       Effective Dates        : (CCYY-MM-DD/CCYY-MM-DD)\n"
        "       Additional Information : (multiple lines)\n"
        "\n"
        "\n"
        "10.  Local Episodic Effects Possibly Affecting Data Quality\n"
        "\n"
        "10.x  Date                    : (CCYY-MM-DD/CCYY-MM-DD)\n"
        "      Event                   : (TREE CLEARING/CONSTRUCTION/etc)\n\n"
    )

    if agencies is not None:
        # Role-guided §11/§12/§13 (receivers resolve_sitelog_agencies shape):
        # §11 = the disseminating agency (IMO), §12 = owner when different,
        # §13 = data-center primary/secondary + URL.
        contact_info = _igs_agency_section(
            "11.  On-Site, Point of Contact Agency Information",
            agencies.get("poc"),
        )
        operator_info = "\n\n\n\n" + _igs_agency_section(
            "12.  Responsible Agency (if different from 11.)",
            agencies.get("responsible"),
        )
        _dc = agencies.get("data_center") or {}
        primary_data_center = _dc.get("primary") or ""
        secondary_data_center = _dc.get("secondary") or ""
        main_url = _dc.get("url") or ""
        map_url = ""

    else:
        # NOTE: 11.  On-Site, Point of Contact Agency Information
        contact = station["contact"]["contact"]
        module_logger.debug("contact: \n%s", json_print(contact))

        agency = contact.get("name_en", "")
        address = contact.get("address_en", "")
        abbreviation = contact.get("abbreviation", "")
        phone_primary = contact.get("phone_primary", "")
        email = contact.get("email", "")
        primary_contact = contact.get("primary_contact", "")
        department = contact.get("department", "")

        contact_info = (
            f"\n11.   On-Site, Point of Contact Agency Information\n\n"
            f"     Agency                   : {agency}\n"
            f"                              : {department}\n"
            f"     Preferred Abbreviation   : {abbreviation}\n"
            f"     Mailing Address          : {address}\n"
            f"     Primary Contact            \n"
            f"       Contact Name           : {primary_contact}\n"
            f"       Telephone (primary)    : {dialable_tos_phone(phone_primary)}\n"
            f"       Telephone (secondary)  : \n"
            f"       Fax                    : \n"
            f"       E-mail                 : {email}\n"
            f"     Secondary Contact          \n"
            f"       Contact Name           : \n"
            f"       Telephone (primary)    : \n"
            f"       Telephone (secondary)  : \n"
            f"       Fax                    : \n"
            f"       E-mail                 : \n"
            f"     Additional Information   : (multiple lines)"
        )

        # NOTE: 12. Responsible Agency (if different from 11.)
        if (
            station["contact"]["contact"]["id_entity"]
            == station["contact"]["operator"]["id_entity"]
        ):
            # Empty by design: when the responsible agency IS the point of
            # contact, §12 renders the IGS template placeholders rather than
            # repeating §11. Every .get() below therefore takes its default.
            contact = {}

            agency = contact.get("name_en", "(multiple lines)")
            address = contact.get("address_en", "(multiple lines)")
            abbreviation = contact.get("abbreviation", "(A10)")
            phone_primary = contact.get("phone_primary", "")
            email = contact.get("email", "")
            primary_contact = contact.get("primary_contact", "")
            department = contact.get("department", "")
        else:
            contact = station["contact"]["operator"]
            module_logger.debug("contact: \n%s", json_print(contact))

            agency = contact.get("name_en", "")
            address = contact.get("address_en", "")
            abbreviation = contact.get("abbreviation", "")
            phone_primary = contact.get("phone_primary", "")
            email = contact.get("email", "")
            primary_contact = contact.get("primary_contact", "")
            department = contact.get("department", "")

        operator_info = (
            f"\n\n12.  Responsible Agency (if different from 11.)\n\n"
            f"     Agency                   : {agency}\n"
            f"     Preferred Abbreviation   : {abbreviation}\n"
            f"     Mailing Address          : {address}\n"
            f"     Primary Contact            \n"
            f"       Contact Name           : {primary_contact}\n"
            f"       Telephone (primary)    : {dialable_tos_phone(phone_primary)}\n"
            f"       Telephone (secondary)  : \n"
            f"       Fax                    : \n"
            f"       E-mail                 : {email}\n"
            f"     Secondary Contact          \n"
            f"       Contact Name           : \n"
            f"       Telephone (primary)    : \n"
            f"       Telephone (secondary)  : \n"
            f"       Fax                    : \n"
            f"       E-mail                 : \n"
            f"     Additional Information   : (multiple lines)"
        )

        # NOTE: 13.  More Information
        operator = station["contact"]["operator"]
        primary_data_center = operator.get("abbreviation", "")
        primary_contact = operator.get("primary_contact", "")
        email = operator.get("email", "")

        if (
            station["contact"]["operator"]["id_entity"]
            != station["contact"]["owner"]["id_entity"]
        ):
            secondary_data_center = station["contact"]["owner"].get("abbreviation", "")
        else:
            secondary_data_center = ""
        main_url = operator["main_url_en"]
        map_url = ""

    more_info = (
        f"\n\n\n13.  More Information\n\n"
        f"     Primary Data Center      : {primary_data_center}\n"
        f"     Secondary Data Center    : {secondary_data_center}\n"
        f"     URL for More Information : {main_url}\n"
        f"     Hardcopy on File\n"
        f"       Site Map               : {map_url or '(Y or URL)'}\n"
        f"       Site Diagram           : (Y or URL)\n"
        f"       Horizon Mask           : (Y or URL)\n"
        f"       Monument Description   : (Y or URL)\n"
        f"       Site Pictures          : (Y or URL)\n"
        f"     Additional Information   : (multiple lines)\n"
        f"     Antenna Graphics with Dimensions\n\n\n"
    )

    module_logger.debug("monument_height: %s", monument_height)

    ascii_site_log = (
        f"     {nine_char} Site Information Form (site log v2.0)\n"
        f"     International GNSS Service\n"
        f"     See Instructions at:\n"
        f"       https://files.igs.org/pub/station/general/sitelog_instr_v2.0.txt\n\n\n"
        f"0.   Form\n\n"
        f"     Prepared by (full name)  : {prepared_by} ({prepared_email})\n"
        f"     Date Prepared            : {dt.now().strftime('%Y-%m-%d')}\n"
        f"     Report Type              : {report_type}\n"
        f"     If Update:\n"
        f"      Previous Site Log       : {previous_log}\n"
        f"      Modified/Added Sections : {modified_sections}\n\n\n"
        f"1.   Site Identification of the GNSS Monument\n\n"
        f"     Site Name                : {site_name}\n"
        f"     Nine Character ID        : {nine_char}\n"
        f"     Monument Inscription     : {monument_inscription}\n"
        f"     IERS DOMES Number        : {iers_domes}\n"
        f"     CDP Number               : {cdp_num}\n"
        f"     Monument Description     : {monument_description}\n"
        f"       Height of the Monument : {monument_height}\n"
        f"       Monument Foundation    : {foundation}\n"
        f"       Foundation Depth       : {foundation_depth}\n"
        f"     Marker Description       : {marker_description}\n"
        f"     Date Installed           : {station_start_date}\n"
        f"     Geologic Characteristic  : {geological_characteristic}\n"
        f"       Bedrock Type           : {bedrock_type}\n"
        f"       Bedrock Condition      : {bedrock_condition}\n"
        f"       Fracture Spacing       : {fracture_spacing}\n"
        f"       Fault zones nearby     : {fault_zone}\n"
        f"         Distance/activity    : (multiple lines)\n"
        f"     Additional Information   : (multiple lines)\n\n\n"
        f"2.   Site Location Information\n\n"
        f"     City or Town             : {city}\n"
        f"     State or Province        : {state}\n"
        f"     Country or Region        : {country}\n"
        f"     Tectonic Plate           : {tectonic_plate}\n"
        f"     Approximate Position (ITRF)\n"
        f"       X coordinate (m)       : {x_coordinate}\n"
        f"       Y coordinate (m)       : {y_coordinate}\n"
        f"       Z coordinate (m)       : {z_coordinate}\n"
        f"       Latitude (N is +)      : {latitude}\n"
        f"       Longitude (E is +)     : {longitude}\n"
        f"       Elevation (m,ellips.)  : {elevation}\n"
        f"     Additional Information   : (multiple lines)\n\n"
        f"{receiver_info}"
        f"{antenna_info}"
        f"{other_info}"
        f"{contact_info}"
        f"{operator_info}"
        f"{more_info}"
    )

    # print(ascii_site_log)
    return ascii_site_log


def domes_info_form(station_identifier, loglevel=logging.WARNING):
    """
    print domes info form
    """

    module_logger = get_logger(name=__name__)
    module_logger.setLevel(loglevel)

    module_logger.info(station_identifier)

    # station = gps_metadata(station_identifier, url_rest_tos, loglevel=logging.CRITICAL)
    station, devices_history = gpsqc.get_station_metadata(
        station_identifier, gpsqc.URL_REST_TOS, loglevel=loglevel
    )
    # codes= is explicit because the top-level get_device_sessions defaults
    # to the NARROW era list, while this path historically got the wide
    # site-log list from the legacy copy's default. The call mutates
    # devices_history in place (connection["device"]), so the discarded
    # return value does not make it a no-op.
    from ..devices import SITELOG_GPS_ATTRIBUTE_CODES

    gpsqc.get_device_sessions(
        devices_history,
        gpsqc.URL_REST_TOS,
        loglevel=loglevel,
        codes=SITELOG_GPS_ATTRIBUTE_CODES,
    )

    # devices_used = ["gnss_receiver", "antenna", "radome", "monument"]
    module_logger.info("station: %s", json_print(station))

    # DOMES INFORMATION FORM (DIF)

    # 1. Request from (full name) : Mr. Thorarinn Sigurdsson
    #     Agency                   : National Land Survey of Iceland
    #     E-mail                   : thorarinn.sigurdsson@lmi.is or lmi@lmi.is
    #     Date                     : 28.10.2021
    #
    # 2. Site Name                 : Fiflholt
    # 3. Country                   : Iceland
    # 4. Point Description         : The station is at the east site of Iceland on the
    #                              : North America tectonic plate. The antenna is mounted
    #                              : on a stainless steel quadripod, that is bolted
    #                              : and cemented into stable bedrock. The top of
    #                              : the quadripod is the ARP.
    #
    #  5. DOMES Number             :
    #  6. Local Number             : FIHO
    #  7. 4-Char Code              :
    #  8. Approximate Position
    #     Latitude (deg min)       : 064° 41.661'
    #     Longitude (deg min)      : 337° 51.121'
    #     Elevation (m)            : 125.2 m
    #  9. Instrument               : Rec.: Trimble NetR5, serial nr. 4806K53396
    #                  : Ant.: Navxperience 3G+C, serial nr. NA02473
    #
    #
    # 10. Date of Installation     : 18.06.2021
    # 11. Operation Contact Name   : Mr. Thorarinn Sigurdsson
    #     Agency                   : National Land Survey of Iceland
    #     E-mail                   : thorarinn.sigurdsson@lmi.is
    # 12. Site Contact Name        : Same as the operation contact person
    #     Agency                   :
    #     E-mail                   :


def file_list(
    station,
    pdir,
    start=None,
    end=None,
    freqd="15s_24hr",
    rawdir="rinex",
    fform="#Rin2",
    DZend="D.Z",
    loglevel=logging.WARNING,
):
    """
    Returns a list of potential station RINEX files from a given station dictionary as returned by gps_metadata()
    grouped according to station sessions.
    input:
        station:
    """

    # logging settings
    module_logger = get_logger(name=__name__)
    module_logger.setLevel(loglevel)

    filesList = []
    stat = station["marker"].upper()
    formatString = (
        pdir
        + "/%Y/#b/"
        + stat
        + "/"
        + freqd
        + "/"
        + rawdir
        + "/"
        + stat
        + fform
        + DZend
    )

    module_logger.info("Initial period: {}\t{}\n".format(start, end) + "*" * 50)

    for item in station["device_history"]:
        module_logger.info(
            "Session period: {}\t{}".format(item["time_from"], item["time_to"])
        )

        flist = []
        session_flag = True
        if item["time_to"] is None:
            time_to = tf.currDatetime(days=-1)
        else:
            time_to = item["time_to"]

        if item["time_from"] is not None:
            time_from = item["time_from"]

        if start is not None:
            if time_to < start:
                session_flag = False

            if time_from <= start:
                time_from = start

        if end is not None:
            if end < time_from:
                session_flag = False

            if end < time_to:
                time_to = end

        module_logger.info("Current period: {}\t{}".format(time_from, time_to))
        session_nr = station["device_history"].index(item)
        module_logger.info("Index number: {}".format(session_nr))

        if session_flag:
            flist = tf.datepathlist(
                formatString, "1D", time_from, time_to, closed="left"
            )
            # Add one day to compensate for edge effect of open 'right' boundaries used in datepathlist
            # But not if last day is to day i.e end is
            endfile = PurePath(flist[-1]).name
            endfile_date = datefRinex([endfile])[0]
            if (
                time_to - endfile_date == timedelta(1)
                and time_to != item["time_to"]
                and end is not None
            ):
                module_logger.debug("{}".format(time_to - endfile_date))
                flist.append(
                    tf.datepathlist(formatString, "1D", end, end, closed="left")[0]
                )

            filesList.append(
                {
                    "marker": stat,
                    "session_number": session_nr,
                    "time_from": item["time_from"],
                    "time_to": item["time_to"],
                    "filelist": flist,
                }
            )

    if module_logger.getEffectiveLevel() <= 10 and filesList:
        for flist in filesList:
            module_logger.debug(
                "Station: {}, Session number: {}".format(
                    flist["marker"], flist["session_number"]
                )
            )
            module_logger.debug("{}\t{}".format(flist["time_from"], flist["time_to"]))

            if flist["filelist"]:
                module_logger.debug(flist["filelist"][0])
                module_logger.debug(flist["filelist"][-1])
            else:
                module_logger.debug(flist["filelist"])
    else:
        module_logger.debug(
            "filesList empty, logging level: {}\tfilesList: {}".format(
                module_logger.getEffectiveLevel(), filesList
            )
        )

    return filesList


# NOTE: extra functions
def get_logger(name=__name__, level=logging.WARNING):
    """
    logger to use within the modules
    """

    # Create log handler
    logHandler = logging.StreamHandler()
    logHandler.setLevel(level)

    # Set handler format
    logFormat = logging.Formatter("[%(levelname)s] %(funcName)s: %(message)s")
    logHandler.setFormatter(logFormat)

    # Create logger
    logger = logging.getLogger(name)
    logger.setLevel(level)

    if logger.hasHandlers():
        logger.handlers.clear()
    # Add handler to logger
    logger.addHandler(logHandler)

    # Stop propagating the log messages to root logger
    logger.propagate = False

    return logger


def grep_line_aslist(listf, text):
    """
    grep a line from list
    """
    with open(listf, "r") as f:
        for line in f:
            if text in line:
                return line.split()
        else:
            return [text, ""]


def json_print(json_struct):
    """
    print json nicely
    """
    return json.dumps(json_struct, cls=CustomeJSONEncoder, indent=2)


class CustomeJSONEncoder(json.JSONEncoder):
    """
    encoder for dealing with posixpath in json.dumps
    """

    def default(self, obj):
        if isinstance(obj, Path):
            return str(obj)
        if isinstance(obj, dt):
            return obj.isoformat()
        # Let the base class default method raise the TypeError
        return super().default(obj)


def main():
    """ """

    station_list = getStationList()

    sorted_station_list = print_station_list(station_list, sortby="marker")
    ISGPS = pd.DataFrame(sorted_station_list)
    ISGPS.set_index("marker", inplace=True)
    # isgps["date_from"] = pd.to_datetime(isgps["date_from"], errors="coerce")
    # isgps = isgps[isgps["date_from"] < dt(2018, 1, 1)]
    print(ISGPS[["name", "date_from", "lon", "lat"]])
    ISGPS[["name", "date_from", "lon", "lat"]].to_csv("stations.list", sep="\t")

    # count_GPS_stations(station_list)

    # marker = "TREE"
    # platefile = "./station-plate"
    # print(grep_line_aslist(platefile, marker))


#: Set to a truthy value to render a site log that contains identical adjacent
#: sections anyway. Only for the case where an operator has investigated the
#: reported pair and concluded the duplicate is intentional or unavoidable —
#: publishing a phantom era to M3G/EPOS is otherwise worse than stopping, since
#: M3G's own subsection-count guard means it cannot be removed through the API.
_IDENTICAL_SESSIONS_ENV = "TOSTOOLS_ALLOW_IDENTICAL_SESSIONS"


#: Fields that distinguish two §3 receiver blocks. Deliberately the SAME tuple
#: ``coalesce_render_sessions`` merges on, so the detector sees exactly what the
#: repair would otherwise have hidden.
_RECEIVER_RENDER_SIGNATURE_KEYS = (
    "id_entity",
    "model",
    "serial_number",
    "firmware_version",
)


#: Fields that distinguish two §4 antenna blocks. The monument terms are included
#: because the renderer folds ``monument_height``/offsets into the Marker->ARP
#: values, so a monument change is a real difference and must not be flagged.
_ANTENNA_RENDER_SIGNATURE_KEYS = (
    "id_entity",
    "model",
    "serial_number",
    "antenna_reference_point",
    "monument_height",
    "antenna_height",
    "antenna_offset_north",
    "antenna_offset_east",
    "azimuth",
)


def _receiver_render_signature(device):
    """§3 render-distinguishing fields, including the resolved satellite system.

    The satellite system is resolved through ``satellite_system_from_toggles``
    rather than read raw, matching the coalescer: an unset-GPS sub-window and a
    set-GPS one both resolve to ``"GPS"`` and must therefore count as
    identical, while a genuine ``GPS`` -> ``GPS+GLO`` change must not.
    """
    return tuple(device.get(k) for k in _RECEIVER_RENDER_SIGNATURE_KEYS) + (
        satellite_system_from_toggles(device),
    )


def _antenna_render_signature(device):
    """§4 render-distinguishing fields."""
    return tuple(device.get(k) for k in _ANTENNA_RENDER_SIGNATURE_KEYS)


def _identical_sessions_allowed():
    return (os.environ.get(_IDENTICAL_SESSIONS_ENV) or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _check_identical_render_sessions(
    pairs, *, station_identifier, section, logger, strict
):
    """Stop — or shout — when adjacent slices in a section render identically.

    ``strict=False`` is for the pre-repair §3 list: the coalescer/absorber
    legitimately smooths those, but the operator should still learn that TOS is
    misaligned. ``strict=True`` is for the list that will actually be rendered:
    if two entries are still identical there, the site log itself is wrong and
    we refuse to produce it.
    """
    if not pairs:
        return
    detail = "\n".join(f"     - {p.describe()}" for p in pairs)
    body = (
        f"{station_identifier} §{section}: {len(pairs)} pair(s) of adjacent "
        f"device slices render identically — a phantom era.\n{detail}\n"
        "     This is a TOS DATE MISALIGNMENT, not an equipment change: an\n"
        "     attribute period whose date_to lands at midnight (or whose\n"
        "     date_from lands off the real change) against a join that ended at\n"
        "     a different time partitions one configuration into two eras.\n"
        "     Fix the TOS rows so the boundaries agree. Use\n"
        "     tostools.api.tos_writer.TOSWriter.patch_attribute_value with a\n"
        "     FULL TIMESTAMP — the audited verb 'patch-attribute-date-to'\n"
        "     truncates to YYYY-MM-DD and would recreate the midnight boundary."
    )
    if not strict:
        logger.warning(
            "%s\n     (§%s repairs absorb this — recorded, not fatal)", body, section
        )
        return
    if _identical_sessions_allowed():
        logger.warning(
            "%s\n     (%s is set — rendering anyway)",
            body,
            _IDENTICAL_SESSIONS_ENV,
        )
        return
    raise IdenticalRenderSessionsError(
        body + f"\n     Refusing to render. Fix the TOS rows, or set "
        f"{_IDENTICAL_SESSIONS_ENV}=1 to render anyway once you have investigated."
    )


if __name__ == "__main__":
    main()
