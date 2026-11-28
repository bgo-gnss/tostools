"""§4 Radome Serial Number: a real serial is published, a placeholder is blank.

``get_radome`` used to return a hard-coded empty serial, so §4 never carried
one, not even for the fleet's five radomes that have a real factory serial
(Septentrio ``A0xxx``). The other 52 TOS radomes hold a placeholder
(``radome-<STID>-<date>``) that must never reach SINEX. The rule lives in
:func:`tostools.device.published_radome_serial`.
"""

from __future__ import annotations

import copy

import pytest

from tostools.device import published_radome_serial
from tostools.legacy.gps_metadata_functions import get_radome, site_log

from .test_site_log_legacy_unify import AGENCIES, SESSIONS, STATION


@pytest.mark.parametrize(
    "model, serial, expected",
    [
        ("SCIS", "A0390", "A0390"),
        ("SCIS", "  A0390 ", "A0390"),
        ("SPKE", "radome-thob-28012020", ""),  # lower-case, DDMMYYYY
        ("LEIT", "radome-HOFN-20130505", ""),
        ("SPKE", "radome-VMEY-202301", ""),  # truncated placeholder
        ("SCIS", "", ""),
        ("SCIS", None, ""),
        ("NONE", "A0390", ""),  # no radome: nothing to serialise
        (None, "A0390", ""),
    ],
)
def test_published_radome_serial(model, serial, expected):
    assert published_radome_serial(model, serial) == expected


def _radome(serial, date_from="2012-08-28T00:00:00", date_to=None, model="SCIS"):
    return {
        "time_to": date_to,
        "device": {
            "code_entity_subtype": "radome",
            "model": model,
            "serial_number": serial,
            "date_from": date_from,
            "date_to": date_to,
        },
    }


def test_get_radome_takes_the_serial_from_the_session_it_takes_the_model_from():
    sessions = [
        _radome("radome-TEST-20120828", date_to="2020-01-01T12:00:00", model="SPKE"),
        _radome("A0390", date_from="2020-01-01T12:00:00"),
    ]
    # the open antenna (installed with the second radome)
    assert get_radome(iter(sessions), "2020-01-01T12:00:00", None) == ("SCIS", "A0390")
    # a closed antenna window that only overlaps the first radome
    assert get_radome(iter(sessions), "2012-08-28T00:00:00", "2019-06-01T00:00:00") == (
        "SPKE",
        "",
    )


def test_get_radome_without_a_radome_is_none_and_blank():
    assert get_radome(iter([]), "2012-08-28T00:00:00", None) == ("NONE", "")


def _render(radome_serial):
    sessions = copy.deepcopy(SESSIONS) + [_radome(radome_serial)]
    return site_log(
        "TEST", station=dict(STATION), device_sessions=sessions, agencies=AGENCIES
    )


def _field(log, label):
    for line in log.splitlines():
        if line.strip().startswith(label):
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"{label} not rendered")


def test_the_live_renderer_publishes_a_real_radome_serial():
    log = _render("A0390")
    assert _field(log, "Radome Serial Number") == "A0390"
    assert _field(log, "Antenna Radome Type") == "SCIS"


def test_the_live_renderer_blanks_a_placeholder():
    log = _render("radome-TEST-20120828")
    assert _field(log, "Radome Serial Number") == ""
    assert "radome-" not in log
