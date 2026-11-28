"""Site-log fields backed by the TOS codes created 2026-11-28.

§1 Marker Description (monument ``marker_description``), §1 Fracture Spacing
(station ``fracture_spacing``), §3 Elevation Cutoff Setting (receiver
``elevation_cutoff``) and §4 Antenna Cable Type/Length (antenna ``cable_type``,
and the pre-existing ``cable_length`` the renderer used to miss by reading
``antenna_cable_length``).
"""

from __future__ import annotations

import copy

from tostools.devices import SITELOG_GPS_ATTRIBUTE_CODES
from tostools.legacy.gps_metadata_functions import site_log

from .test_site_log_legacy_unify import AGENCIES, SESSIONS, STATION

MONUMENT = {
    "time_to": None,
    "device": {
        "code_entity_subtype": "monument",
        "model": "GPS stál-fjórfótur",
        "monument_height": 1.2,
        "antenna_height": None,
        "antenna_offset_north": None,
        "antenna_offset_east": None,
        "date_from": "2012-08-28T00:00:00",
        "date_to": None,
    },
}


def _render(*, station=None, receiver=None, antenna=None, monument=None):
    sessions = copy.deepcopy(SESSIONS) + [copy.deepcopy(MONUMENT)]
    for subtype, extra in (
        ("gnss_receiver", receiver),
        ("antenna", antenna),
        ("monument", monument),
    ):
        for s in sessions:
            if s["device"]["code_entity_subtype"] == subtype:
                s["device"].update(extra or {})
    st = dict(STATION)
    st.update(station or {})
    return site_log("TEST", station=st, device_sessions=sessions, agencies=AGENCIES)


def _field(log, label):
    for line in log.splitlines():
        if line.strip().startswith(label) and "x " not in line[:5]:
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"{label} not rendered")


def test_the_composer_requests_the_new_codes():
    for code in (
        "marker_description",
        "elevation_cutoff",
        "cable_type",
        "cable_length",
    ):
        assert code in SITELOG_GPS_ATTRIBUTE_CODES, code


def test_station_metadata_whitelist_carries_fracture_spacing():
    import inspect

    from tostools import gps_metadata_qc

    assert '"fracture_spacing"' in inspect.getsource(
        gps_metadata_qc.get_station_metadata
    )


def test_values_present_render():
    log = _render(
        station={"fracture_spacing": "51-200 cm"},
        receiver={"elevation_cutoff": "5.0"},
        antenna={"cable_type": "LMR400", "cable_length": "30.0"},
        monument={"marker_description": "BRASS NAIL"},
    )
    assert _field(log, "Marker Description") == "BRASS NAIL"
    assert _field(log, "Fracture Spacing") == "51-200 cm"
    assert _field(log, "Elevation Cutoff Setting") == "5 deg"
    assert _field(log, "Antenna Cable Type") == "LMR400"
    assert _field(log, "Antenna Cable Length") == "30 m"


def test_values_absent_keep_the_defaults():
    log = _render()
    assert _field(log, "Marker Description") == "(CHISELLED CROSS/DIVOT/BRASS NAIL/etc)"
    assert _field(log, "Elevation Cutoff Setting") == "0 deg"
    assert _field(log, "Antenna Cable Type") == "(vendor & type number)"
    assert _field(log, "Antenna Cable Length") == "(m)"


def test_an_explicit_none_from_the_composer_is_absent_not_the_string_none():
    """A requested code arrives as None when TOS holds nothing (cf. 7764198)."""
    log = _render(
        receiver={"elevation_cutoff": None},
        antenna={"cable_type": None, "cable_length": None},
        monument={"marker_description": None},
    )
    assert "None" not in log


def test_a_zero_cutoff_renders_as_zero():
    log = _render(receiver={"elevation_cutoff": "0"})
    assert _field(log, "Elevation Cutoff Setting") == "0 deg"


def test_the_monument_value_wins_over_a_legacy_station_value():
    log = _render(
        station={"marker_description": "OLD"},
        monument={"marker_description": "CHISELLED CROSS"},
    )
    assert _field(log, "Marker Description") == "CHISELLED CROSS"
