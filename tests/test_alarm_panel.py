"""Tests for ADTPulseAlarmPanel: parsing, state properties and arm/disarm."""

import re
import logging
from time import time
from collections.abc import Generator

import pytest
from lxml import html
from aiohttp import ClientConnectionError
from freezegun import freeze_time
from aioresponses import aioresponses

from pyadtpulse import alarm_panel
from pyadtpulse.const import (
    ADT_ORB_URI,
    ADT_LOGIN_URI,
    ADT_LOGOUT_URI,
    ADT_ARM_DISARM_URI,
)
from pyadtpulse.exceptions import (
    PulseArmError,
    PulseResponseError,
    PulseOpenZonesError,
    PulseNotLoggedInError,
    PulseServerConnectionError,
)
from pyadtpulse.alarm_panel import (
    ADT_ALARM_OFF,
    ADT_ALARM_AWAY,
    ADT_ALARM_HOME,
    ADT_ALARM_NIGHT,
    ADT_ALARM_ARMING,
    ADT_ALARM_UNKNOWN,
    ADT_ALARM_DISARMING,
    ADT_ARM_DISARM_TIMEOUT,
    ADTPulseAlarmPanel,
)
from pyadtpulse.pulse_connection import PulseConnection
from pyadtpulse.pulse_connection_status import PulseConnectionStatus
from pyadtpulse.pulse_authentication_properties import PulseAuthenticationProperties

SUMMARY_SAT = "59c7fb63-7432-40b8-9b7c-6a8eeeb83087"
TEST_SAT = "1234abcd-5678"


def status_page(status_text: str) -> html.HtmlElement:
    """Build a minimal summary page with the given alarm status text."""
    return html.fromstring(
        "<html><body>"
        f'<span class="p_boldNormalTextLarge">{status_text}</span>'
        "</body></html>"
    )


# ---------------------------------------------------------------------------
# update_alarm_from_etree
# ---------------------------------------------------------------------------


def test_update_from_summary(read_file):
    """The saved summary page is parsed as disarmed and the sat is extracted."""
    panel = ADTPulseAlarmPanel()
    panel.update_alarm_from_etree(html.fromstring(read_file("summary.html")))
    assert panel.status == ADT_ALARM_OFF
    assert panel.is_disarmed
    assert panel._sat == SUMMARY_SAT


def test_update_from_page_without_status_span(read_file, caplog):
    """A page without the status span (e.g. signed out) marks the state unknown."""
    panel = ADTPulseAlarmPanel(_status=ADT_ALARM_AWAY)
    with caplog.at_level(logging.WARNING):
        panel.update_alarm_from_etree(html.fromstring(read_file("not_signed_in.html")))
    assert panel.status == ADT_ALARM_UNKNOWN
    assert "Failed to find alarm status" in caplog.text


def test_update_from_empty_status_span(caplog):
    """An empty status span marks the state unknown instead of raising."""
    panel = ADTPulseAlarmPanel(_status=ADT_ALARM_AWAY)
    with caplog.at_level(logging.WARNING):
        panel.update_alarm_from_etree(status_page(""))
    assert panel.status == ADT_ALARM_UNKNOWN
    assert "Failed to get alarm status from ''" in caplog.text


def test_update_from_gateway_offline_page(read_file, caplog):
    """'Status Unavailable' marks the state unknown without a warning."""
    panel = ADTPulseAlarmPanel(_status=ADT_ALARM_OFF)
    with caplog.at_level(logging.WARNING):
        panel.update_alarm_from_etree(
            html.fromstring(read_file("summary_gateway_offline.html"))
        )
    assert panel.status == ADT_ALARM_UNKNOWN
    assert "Failed to get alarm status" not in caplog.text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Disarmed. All Quiet.", ADT_ALARM_OFF),
        ("Armed Away. All Quiet.", ADT_ALARM_AWAY),
        ("Armed Stay. 1 Sensor Open.", ADT_ALARM_HOME),
        ("Armed Night. All Quiet.", ADT_ALARM_NIGHT),
    ],
)
def test_update_status_texts(text, expected):
    """Each portal status text maps to its alarm status."""
    panel = ADTPulseAlarmPanel()
    panel.update_alarm_from_etree(status_page(f"\n  {text}\n  more text"))
    assert panel.status == expected


def test_update_keeps_transition_until_timeout():
    """A pending DISARMING survives a stale 'Armed Away' page until the timeout."""
    panel = ADTPulseAlarmPanel(_status=ADT_ALARM_DISARMING)
    panel._last_arm_disarm = int(time())
    panel.update_alarm_from_etree(status_page("Armed Away. All Quiet."))
    assert panel.status == ADT_ALARM_DISARMING

    panel._last_arm_disarm = int(time()) - int(ADT_ARM_DISARM_TIMEOUT) - 5
    panel.update_alarm_from_etree(status_page("Armed Away. All Quiet."))
    assert panel.status == ADT_ALARM_AWAY


# ---------------------------------------------------------------------------
# alarm_text
# ---------------------------------------------------------------------------


def alarm_orb(
    read_file, status: str, sensors: str, notes: str = "", page: str = "orb.html"
) -> html.HtmlElement:
    """Return a saved page with other status texts.

    No page was captured during an alarm. The alarm texts used here come from
    the source of homebridge-adt-pulse.
    """
    tree = html.fromstring(read_file(page))
    tree.find(".//span[@id='spanOrbStatusText']").text = status
    tree.find(".//span[@id='spanOrbSensorStatusText']").text = sensors
    if notes:
        div = html.fromstring(f"<div>{notes}</div>")
        tree.find(".//div[@id='divOrbTextSummary']").append(div)
    return tree


@pytest.mark.parametrize("page", ["orb.html", "orb_armed_away.html", "summary.html"])
@pytest.mark.parametrize(
    ("status", "sensors", "notes", "expected"),
    [
        ("Disarmed.", "All Quiet.", "", None),
        ("Armed Away.", "1 Sensor Open.", "", None),
        ("Armed Away.", "BURGLARY ALARM.", "", "BURGLARY ALARM"),
        ("Armed Stay.", "2 Sensors Open, FIRE ALARM.", "", "FIRE ALARM"),
        ("Disarmed.", "Carbon Monoxide Alarm.", "", "Carbon Monoxide Alarm"),
        ("Disarmed.", "Uncleared Alarm.", "", "Uncleared Alarm"),
        ("Armed Away.", "All Quiet.", "EXIT FAULT ALARM", "EXIT FAULT ALARM"),
        # an active alarm comes before one that is over
        ("Disarmed.", "Uncleared Alarm, WATER ALARM.", "", "WATER ALARM"),
        # never shown, so that it can't give away whoever raised it
        ("Disarmed.", "SILENT PANIC ALARM.", "", None),
        ("Armed Away.", "SILENT PANIC ALARM, FIRE ALARM.", "", "FIRE ALARM"),
    ],
)
def test_alarm_text(read_file, page, status, sensors, notes, expected):
    """Any phrase ending in "alarm" beside the status is the alarm text."""
    panel = ADTPulseAlarmPanel()
    panel.update_alarm_from_etree(alarm_orb(read_file, status, sensors, notes, page))
    assert panel.alarm_text == expected


def test_alarm_text_leaves_status_alone(read_file):
    """An alarm doesn't change whether the panel is armed."""
    panel = ADTPulseAlarmPanel()
    assert panel.alarm_text is None
    panel.update_alarm_from_etree(alarm_orb(read_file, "Armed Away.", "FIRE ALARM."))
    assert panel.status == ADT_ALARM_AWAY


def test_alarm_text_without_summary_div():
    """The status span is enough when the page has no divOrbTextSummary."""
    panel = ADTPulseAlarmPanel()
    panel.update_alarm_from_etree(status_page("Armed Away. BURGLARY ALARM."))
    assert panel.alarm_text == "BURGLARY ALARM"


@pytest.mark.parametrize(
    "page", ["orb_gateway_offline.html", "summary_gateway_offline.html"]
)
def test_losing_contact_does_not_end_an_alarm(read_file, page):
    """Only a page that gives the panel's status can say the alarm is over."""
    panel = ADTPulseAlarmPanel()
    panel.update_alarm_from_etree(
        alarm_orb(read_file, "Armed Away.", "BURGLARY ALARM.")
    )
    panel.update_alarm_from_etree(html.fromstring(read_file(page)))
    assert panel.status == ADT_ALARM_UNKNOWN
    assert panel.alarm_text == "BURGLARY ALARM"

    panel.update_alarm_from_etree(html.fromstring(read_file("not_signed_in.html")))
    assert panel.alarm_text == "BURGLARY ALARM"

    panel.update_alarm_from_etree(html.fromstring(read_file("orb.html")))
    assert panel.alarm_text is None


def test_alarm_text_with_unknown_status(read_file):
    """An alarm still shows when the status beside it isn't recognized."""
    panel = ADTPulseAlarmPanel()
    panel.update_alarm_from_etree(alarm_orb(read_file, "Something New.", "FIRE ALARM."))
    assert panel.status == ADT_ALARM_UNKNOWN
    assert panel.alarm_text == "FIRE ALARM"


# ---------------------------------------------------------------------------
# per-instance fields and state properties
# ---------------------------------------------------------------------------


def test_last_arm_disarm_is_set_at_creation():
    """_last_arm_disarm is the creation time, not the module import time."""
    with freeze_time("2031-05-06 07:08:09"):
        expected = int(time())
        panel = ADTPulseAlarmPanel()
    assert panel.last_update == expected
    assert isinstance(panel.last_update, int)


STATE_PROPERTIES = (
    "is_away",
    "is_home",
    "is_disarmed",
    "is_arming",
    "is_disarming",
    "is_armed_night",
)


@pytest.mark.parametrize(
    ("status", "true_property"),
    [
        (ADT_ALARM_AWAY, "is_away"),
        (ADT_ALARM_HOME, "is_home"),
        (ADT_ALARM_OFF, "is_disarmed"),
        (ADT_ALARM_ARMING, "is_arming"),
        (ADT_ALARM_DISARMING, "is_disarming"),
        (ADT_ALARM_NIGHT, "is_armed_night"),
        (ADT_ALARM_UNKNOWN, None),
    ],
)
def test_state_properties(status, true_property):
    """Exactly the property matching the status is True."""
    panel = ADTPulseAlarmPanel()
    panel.status = status
    assert panel.status == status
    for prop in STATE_PROPERTIES:
        assert getattr(panel, prop) is (prop == true_property), prop


def test_status_setter_rejects_unknown_value():
    """Setting an invalid status raises ValueError."""
    panel = ADTPulseAlarmPanel()
    with pytest.raises(ValueError, match="Alarm status must be one of"):
        panel.status = "Armed Home"


# ---------------------------------------------------------------------------
# arm / disarm
# ---------------------------------------------------------------------------


@pytest.fixture
def connection(get_mocked_connection_properties) -> PulseConnection:
    """Authenticated PulseConnection against the mocked portal."""
    status = PulseConnectionStatus()
    status.authenticated_flag.set()
    return PulseConnection(
        status,
        get_mocked_connection_properties,
        PulseAuthenticationProperties(
            "test@example.com", "testpassword", "testfingerprint"
        ),
    )


@pytest.fixture
def arm_responses() -> Generator[aioresponses]:
    """Mocked portal with nothing registered yet."""
    with aioresponses() as responses:
        yield responses


def add_arm_response(responses, get_mocked_url, read_file, file_name: str) -> None:
    """Register the arm/disarm POST response."""
    responses.post(
        re.compile(rf"^{re.escape(get_mocked_url(ADT_ARM_DISARM_URI))}.*$"),
        body=read_file(file_name),
        content_type="text/html",
    )


def posted_forms(responses) -> list[dict[str, str]]:
    """Return the form data of every arm/disarm POST made."""
    return [
        call.kwargs["data"]
        for (method, url), calls in responses.requests.items()
        if method == "POST" and str(url).endswith(ADT_ARM_DISARM_URI)
        for call in calls
    ]


# Arm and disarm responses are from a 2026-11-30 capture on portal 31.0.0-39:
# Arm Stay, Disarm, Arm Away, Disarm, each with the orb after it. A success is
# an empty p_armDisarmWrapper. The portal offers no Arm Night on that account,
# so Night has no capture and its tests reuse the Arm Away response.
CAPTURED_SAT = "00000000-0000-4000-8000-000000000011"
ARM_STAY_RESPONSE = "arm_disarm_arm_stay.html"
ARM_AWAY_RESPONSE = "arm_disarm_arm_away.html"
DISARM_RESPONSE = "arm_disarm_disarm.html"

# (method, state before, state requested, captured response)
OPERATIONS = [
    pytest.param(
        "async_arm_away",
        ADT_ALARM_OFF,
        ADT_ALARM_AWAY,
        ARM_AWAY_RESPONSE,
        id="arm-away",
    ),
    pytest.param(
        "async_arm_home",
        ADT_ALARM_OFF,
        ADT_ALARM_HOME,
        ARM_STAY_RESPONSE,
        id="arm-stay",
    ),
    pytest.param(
        "async_arm_night",
        ADT_ALARM_OFF,
        ADT_ALARM_NIGHT,
        ARM_AWAY_RESPONSE,
        id="arm-night-uncaptured",
    ),
    pytest.param(
        "async_disarm", ADT_ALARM_AWAY, ADT_ALARM_OFF, DISARM_RESPONSE, id="disarm-away"
    ),
    pytest.param(
        "async_disarm", ADT_ALARM_HOME, ADT_ALARM_OFF, DISARM_RESPONSE, id="disarm-stay"
    ),
    pytest.param(
        "async_disarm",
        ADT_ALARM_NIGHT,
        ADT_ALARM_OFF,
        DISARM_RESPONSE,
        id="disarm-night-uncaptured",
    ),
]


def set_arm_state_form(armstate: str, arm: str, sat: str = TEST_SAT) -> dict[str, str]:
    """Return the setArmState form the portal's arm and disarm buttons post."""
    return {
        "href": "rest/adt/ui/client/security/setArmState",
        "armstate": armstate,
        "arm": arm,
        "sat": sat,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "before", "mode", "response"), OPERATIONS)
async def test_arm_disarm_success(
    method, before, mode, response, connection, arm_responses, get_mocked_url, read_file
):
    """A captured success response posts setArmState once and starts the change."""
    add_arm_response(arm_responses, get_mocked_url, read_file, response)
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=before, _is_force_armed=True)
    panel._last_arm_disarm = 0
    assert await getattr(panel, method)(connection) is None
    assert posted_forms(arm_responses) == [set_arm_state_form(before, mode)]
    expected = ADT_ALARM_DISARMING if mode == ADT_ALARM_OFF else ADT_ALARM_ARMING
    assert panel.status == expected
    assert not panel.is_force_armed
    assert panel.last_update > 0
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "before", "mode", "response"), OPERATIONS)
async def test_arm_disarm_response_not_recognized(
    method,
    before,
    mode,
    response,
    connection,
    arm_responses,
    get_mocked_url,
    read_file,
    caplog,
):
    """A page without the arm/disarm wrapper raises instead of passing as success."""
    add_arm_response(arm_responses, get_mocked_url, read_file, "orb_disarmed.html")
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=before)
    panel._last_arm_disarm = 0
    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(PulseResponseError, match="not the arm/disarm page"),
    ):
        await getattr(panel, method)(connection)
    assert (
        f"Could not set alarm state to {mode}: response not recognized" in caplog.text
    )
    assert panel.status == before
    assert panel.last_update == 0
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "before", "mode", "response"), OPERATIONS)
async def test_arm_disarm_session_expired(
    method, before, mode, response, connection, arm_responses, get_mocked_url, read_file
):
    """Being sent to the sign-in page raises PulseNotLoggedInError."""
    arm_responses.post(
        re.compile(rf"^{re.escape(get_mocked_url(ADT_ARM_DISARM_URI))}.*$"),
        status=302,
        headers={"Location": get_mocked_url(f"{ADT_LOGIN_URI}?e=ns")},
    )
    arm_responses.get(
        re.compile(rf"^{re.escape(get_mocked_url(ADT_LOGIN_URI))}.*$"),
        body=read_file("not_signed_in.html"),
        content_type="text/html",
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=before)
    with pytest.raises(PulseNotLoggedInError):
        await getattr(panel, method)(connection)
    assert panel.status == before
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "before", "mode", "response"), OPERATIONS)
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param({"status": 403}, id="http-403"),
        pytest.param(
            {"exception": ClientConnectionError("Connection refused")},
            id="connection-refused",
        ),
    ],
)
async def test_arm_disarm_network_failure(
    method,
    before,
    mode,
    response,
    failure,
    connection,
    arm_responses,
    get_mocked_url,
    mock_sleep,
):
    """A failed request raises PulseServerConnectionError and leaves the state alone."""
    arm_responses.post(
        re.compile(rf"^{re.escape(get_mocked_url(ADT_ARM_DISARM_URI))}.*$"),
        repeat=True,
        **failure,
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=before, _is_force_armed=True)
    panel._last_arm_disarm = 0
    with pytest.raises(PulseServerConnectionError):
        await getattr(panel, method)(connection)
    assert panel.status == before
    assert panel.is_force_armed
    assert panel.last_update == 0
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_without_open_zones(
    connection, arm_responses, get_mocked_url, read_file
):
    """With nothing open, force_arm sends only the normal arm and is not forced."""
    add_arm_response(arm_responses, get_mocked_url, read_file, ARM_AWAY_RESPONSE)
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    assert await panel.async_arm_away(connection, force_arm=True) is None
    assert posted_forms(arm_responses) == [
        set_arm_state_form(ADT_ALARM_OFF, ADT_ALARM_AWAY)
    ]
    assert not panel.is_force_armed
    assert panel.status == ADT_ALARM_ARMING
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "mode", "response", "armed_orb_file"),
    [
        ("async_arm_home", ADT_ALARM_HOME, ARM_STAY_RESPONSE, "orb_armed_stay.html"),
        ("async_arm_away", ADT_ALARM_AWAY, ARM_AWAY_RESPONSE, "orb_armed_away.html"),
    ],
)
async def test_captured_arm_disarm_round_trip(
    method,
    mode,
    response,
    armed_orb_file,
    connection,
    arm_responses,
    get_mocked_url,
    read_file,
):
    """Replay the captured session: orb, arm, settled orb, disarm, orb."""
    disarmed_orb = html.fromstring(read_file("orb_disarmed.html"))
    panel = ADTPulseAlarmPanel()
    panel.update_alarm_from_etree(disarmed_orb)
    assert panel.status == ADT_ALARM_OFF
    assert panel._sat == CAPTURED_SAT

    # each registered response answers one POST, in order
    add_arm_response(arm_responses, get_mocked_url, read_file, response)
    add_arm_response(arm_responses, get_mocked_url, read_file, DISARM_RESPONSE)
    assert await getattr(panel, method)(connection) is None
    assert panel.status == ADT_ALARM_ARMING

    # the settled orb after the exit delay; past the timeout it replaces ARMING
    panel._last_arm_disarm -= int(ADT_ARM_DISARM_TIMEOUT) + 5
    panel.update_alarm_from_etree(html.fromstring(read_file(armed_orb_file)))
    assert panel.status == mode

    assert await panel.async_disarm(connection) is None
    panel._last_arm_disarm -= int(ADT_ARM_DISARM_TIMEOUT) + 5
    panel.update_alarm_from_etree(disarmed_orb)
    assert panel.status == ADT_ALARM_OFF

    # the same forms the portal's buttons posted, with the orb's sat
    assert posted_forms(arm_responses) == [
        set_arm_state_form(ADT_ALARM_OFF, mode, CAPTURED_SAT),
        set_arm_state_form(mode, ADT_ALARM_OFF, CAPTURED_SAT),
    ]
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_arm_after_disarm_posts_off(
    connection, arm_responses, get_mocked_url, read_file
):
    """After a disarm, arming posts armstate=off, not the orb's "disarmed".

    The portal's own buttons carry armstate=off at sign-in and
    armstate=disarmed after a disarm (orb_disarmed.html). The captured Arm
    Stay (arm_disarm_arm_stay.html) posted armstate=off from a disarmed panel
    and the panel armed, so the portal accepts "off" either way.
    """
    orb = html.fromstring(read_file("orb_disarmed.html"))
    button = orb.find(".//input[@id='security_button_0']")
    assert "armstate=disarmed&arm=away" in button.get("onclick")
    panel = ADTPulseAlarmPanel(_status=ADT_ALARM_AWAY)
    panel._last_arm_disarm = 0
    panel.update_alarm_from_etree(orb)
    assert panel.status == ADT_ALARM_OFF

    add_arm_response(arm_responses, get_mocked_url, read_file, ARM_AWAY_RESPONSE)
    assert await panel.async_arm_away(connection) is None
    assert posted_forms(arm_responses) == [
        set_arm_state_form(ADT_ALARM_OFF, ADT_ALARM_AWAY, CAPTURED_SAT)
    ]
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_arm_fails_on_error_block(
    connection, arm_responses, get_mocked_url, read_file, caplog
):
    """Without force_arm, the open-zone prompt fails the arm, sending nothing more."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    panel._last_arm_disarm = 0
    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(PulseOpenZonesError) as exc_info,
    ):
        await panel.async_arm_away(connection)
    assert exc_info.value.reason == (
        "Some sensors are open or reporting motion: Door Front Basement, Window Kitchen"
    )
    assert len(posted_forms(arm_responses)) == 1
    assert len(arm_responses.requests) == 1
    assert panel.status == ADT_ALARM_OFF
    assert panel.last_update == 0
    assert (
        "Could not set alarm state to away because Some sensors are open or "
        "reporting motion: Door Front Basement, Window Kitchen"
    ) in caplog.text
    assert "Arm Anyway" not in caplog.text
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_arm_from_armed_state_is_rejected(connection, arm_responses, caplog):
    """Switching between armed modes is refused without sending a request."""
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_AWAY)
    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(PulseArmError, match="from away to stay; disarm it first"),
    ):
        await panel.async_arm_home(connection)
    assert posted_forms(arm_responses) == []
    assert panel.status == ADT_ALARM_AWAY
    assert "Cannot set alarm status from away to stay" in caplog.text


# ---------------------------------------------------------------------------
# force arm: normal arm, then Arm Anyway, then watch the orb
#
# Fixtures are from a 2026-11-30 capture on portal 31.0.0-39: Arm Away with two
# zones open, Arm Anyway, and a panel that refuses to bypass open zones.
# ---------------------------------------------------------------------------

ARM_ANYWAY_URI = "/quickcontrol/serv/RunRRACommand"
PROMPT_SAT = "00000000-0000-4000-8000-000000000002"
PANEL_REFUSAL = (
    "Unable to arm or disarm. The Security Panel is not configured to bypass "
    "open zones automatically."
)


@pytest.fixture
def fast_force_arm(monkeypatch):
    """Watch the orb without real waits."""
    monkeypatch.setattr(alarm_panel, "FORCE_ARM_POLL_INTERVAL", 0)
    monkeypatch.setattr(alarm_panel, "FORCE_ARM_CONFIRM_TIMEOUT", 0.2)


def add_arm_anyway_response(responses, get_mocked_url, body: str, **kwargs) -> None:
    """Register the Arm Anyway POST response."""
    responses.post(
        re.compile(rf"^{re.escape(get_mocked_url(ARM_ANYWAY_URI))}.*$"),
        body=body,
        content_type="text/html",
        **kwargs,
    )


def add_orb_responses(responses, get_mocked_url, bodies: list[str]) -> None:
    """Register orb responses in order; the last one repeats."""
    pattern = re.compile(rf"^{re.escape(get_mocked_url(ADT_ORB_URI))}.*$")
    for body in bodies[:-1]:
        responses.get(pattern, body=body, content_type="text/html")
    responses.get(pattern, body=bodies[-1], content_type="text/html", repeat=True)


def arm_anyway_forms(responses) -> list[dict[str, str]]:
    """Return the form data of every Arm Anyway POST made."""
    return [
        call.kwargs["data"]
        for (method, url), calls in responses.requests.items()
        if method == "POST" and str(url).endswith(ARM_ANYWAY_URI)
        for call in calls
    ]


def armed_orb(read_file) -> str:
    """Return the captured orb with its status line changed to Armed Away.

    No orb from a force arm that worked has been captured: this panel refuses
    to bypass open zones. orb_armed_away.html is from a normal arm.
    """
    body = read_file("orb_force_arm_arming.html")
    assert '<span id="spanOrbStatusText">Disarmed.</span>' in body
    return body.replace(
        '<span id="spanOrbStatusText">Disarmed.</span>',
        '<span id="spanOrbStatusText">Armed Away.</span>',
    )


@pytest.mark.asyncio
async def test_force_arm_panel_refuses(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """A new orb error after Arm Anyway raises ADT's reason and changes nothing."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )
    add_orb_responses(
        arm_responses,
        get_mocked_url,
        [
            read_file("orb_force_arm_before.html"),
            read_file("orb_force_arm_arming.html"),
            read_file("orb_force_arm_refused.html"),
        ],
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    panel._last_arm_disarm = 0
    with pytest.raises(PulseArmError) as exc_info:
        await panel.async_arm_away(connection, force_arm=True)
    assert exc_info.value.reason == PANEL_REFUSAL
    assert str(exc_info.value) == PANEL_REFUSAL
    # the normal arm first, then exactly what the prompt's Arm Anyway sends
    assert posted_forms(arm_responses) == [
        {
            "href": "rest/adt/ui/client/security/setArmState",
            "armstate": ADT_ALARM_OFF,
            "arm": ADT_ALARM_AWAY,
            "sat": TEST_SAT,
        }
    ]
    assert arm_anyway_forms(arm_responses) == [
        {
            "sat": PROMPT_SAT,
            "href": "rest/adt/ui/client/security/setForceArm",
            "armstate": "forcearm",
            "arm": ADT_ALARM_AWAY,
        }
    ]
    assert panel.status == ADT_ALARM_OFF
    assert not panel.is_force_armed
    assert panel.last_update == 0
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_ignores_stale_orb_error(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """The orb's old error is not a refusal; reaching Armed is a success."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )
    add_orb_responses(
        arm_responses,
        get_mocked_url,
        [
            read_file("orb_force_arm_before.html"),
            read_file("orb_force_arm_arming.html"),
            armed_orb(read_file),
        ],
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    assert await panel.async_arm_away(connection, force_arm=True) is None
    assert len(arm_anyway_forms(arm_responses)) == 1
    assert panel.is_force_armed
    # the armed orb is applied, not overwritten with arming
    assert panel.status == ADT_ALARM_AWAY
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_no_refusal_before_timeout(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """With no new orb error before the timeout, the command counts as accepted."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )
    add_orb_responses(
        arm_responses,
        get_mocked_url,
        [
            read_file("orb_force_arm_before.html"),
            read_file("orb_force_arm_arming.html"),
        ],
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    assert await panel.async_arm_away(connection, force_arm=True) is None
    assert panel.is_force_armed
    assert panel.status == ADT_ALARM_ARMING
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_command_not_accepted(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """An Arm Anyway answer without 1.0-OKAY raises Pulse's text."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses,
        get_mocked_url,
        "Could not process the request!</br></br>Error: 2.0-FAILED",
    )
    add_orb_responses(
        arm_responses, get_mocked_url, [read_file("orb_force_arm_before.html")]
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    with pytest.raises(PulseArmError, match=r"Error: 2\.0-FAILED"):
        await panel.async_arm_away(connection, force_arm=True)
    assert panel.status == ADT_ALARM_OFF
    assert not panel.is_force_armed
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_command_http_error(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """A server error on Arm Anyway propagates and leaves the state alone."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(arm_responses, get_mocked_url, "", status=403)
    add_orb_responses(
        arm_responses, get_mocked_url, [read_file("orb_force_arm_before.html")]
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    with pytest.raises(PulseServerConnectionError):
        await panel.async_arm_away(connection, force_arm=True)
    assert panel.status == ADT_ALARM_OFF
    assert not panel.is_force_armed
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_unreadable_orb_before(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm, monkeypatch
):
    """If the orb can't be read first, Arm Anyway isn't sent.

    Without that read, a refusal can't be told from an old error.
    """
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )

    async def orb_unreadable(*args, **kwargs):
        raise PulseResponseError("empty response")

    monkeypatch.setattr(
        ADTPulseAlarmPanel, "_async_read_orb", staticmethod(orb_unreadable)
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    with pytest.raises(PulseArmError, match="Could not read the panel state"):
        await panel.async_arm_away(connection, force_arm=True)
    assert arm_anyway_forms(arm_responses) == []
    assert panel.status == ADT_ALARM_OFF
    assert not panel.is_force_armed
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_prompt_for_another_mode(
    connection, arm_responses, get_mocked_url, read_file, caplog
):
    """An Arm Anyway that would arm a different mode than asked is not sent."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(PulseArmError, match="arm away anyway, not stay") as exc_info,
    ):
        await panel.async_arm_home(connection, force_arm=True)
    assert not isinstance(exc_info.value, PulseOpenZonesError)
    assert "Arm Anyway would arm away" in caplog.text
    assert arm_anyway_forms(arm_responses) == []
    assert panel.status == ADT_ALARM_OFF
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_session_ends_while_watching(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """The sign-in page in place of the orb raises instead of counting as success."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )
    orb = re.compile(rf"^{re.escape(get_mocked_url(ADT_ORB_URI))}.*$")
    arm_responses.get(
        orb, body=read_file("orb_force_arm_before.html"), content_type="text/html"
    )
    arm_responses.get(
        orb,
        status=302,
        headers={"Location": get_mocked_url(f"{ADT_LOGIN_URI}?e=ns")},
        repeat=True,
    )
    arm_responses.get(
        re.compile(rf"^{re.escape(get_mocked_url(ADT_LOGIN_URI))}.*$"),
        body=read_file("not_signed_in.html"),
        content_type="text/html",
        repeat=True,
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    with pytest.raises(PulseNotLoggedInError):
        await panel.async_arm_away(connection, force_arm=True)
    assert len(arm_anyway_forms(arm_responses)) == 1
    assert panel.status == ADT_ALARM_OFF
    assert not panel.is_force_armed
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_arm_lands_on_sign_out_page(
    connection, arm_responses, get_mocked_url, read_file
):
    """Being sent to the sign-out page also raises PulseNotLoggedInError."""
    arm_responses.post(
        re.compile(rf"^{re.escape(get_mocked_url(ADT_ARM_DISARM_URI))}.*$"),
        status=302,
        headers={"Location": get_mocked_url(ADT_LOGOUT_URI)},
    )
    arm_responses.get(
        re.compile(rf"^{re.escape(get_mocked_url(ADT_LOGOUT_URI))}.*$"),
        body=read_file("not_signed_in.html"),
        content_type="text/html",
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    with pytest.raises(PulseNotLoggedInError):
        await panel.async_arm_away(connection)
    assert panel.status == ADT_ALARM_OFF
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_keeps_status_an_update_set(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm, monkeypatch
):
    """
    A watch read older than a background orb update doesn't undo it.

    The background poll applies a newer orb (the panel armed, then disarmed
    again) while the watch's own read still shows it armed.
    """
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )
    add_orb_responses(
        arm_responses,
        get_mocked_url,
        [read_file("orb_force_arm_before.html"), armed_orb(read_file)],
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    read_orb = ADTPulseAlarmPanel._async_read_orb
    calls = 0

    async def background_update_while_watching(*args, **kwargs):
        nonlocal calls
        calls += 1
        orb = await read_orb(*args, **kwargs)
        if calls == 2:
            # what the background poll applies meanwhile: armed, then
            # disarmed again
            panel.update_alarm_from_etree(html.fromstring(armed_orb(read_file)))
            panel.update_alarm_from_etree(
                html.fromstring(read_file("orb_force_arm_arming.html"))
            )
        return orb

    monkeypatch.setattr(
        ADTPulseAlarmPanel,
        "_async_read_orb",
        staticmethod(background_update_while_watching),
    )
    assert await panel.async_arm_away(connection, force_arm=True) is None
    # neither the watch's older armed read nor arming is written over the
    # newer disarmed orb
    assert panel.status == ADT_ALARM_OFF
    assert not panel.is_force_armed
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_same_state_refresh_still_shows_arming(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm, monkeypatch
):
    """A background refresh that still shows disarmed doesn't hide the arming."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )
    add_orb_responses(
        arm_responses,
        get_mocked_url,
        [
            read_file("orb_force_arm_before.html"),
            read_file("orb_force_arm_arming.html"),
        ],
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    read_orb = ADTPulseAlarmPanel._async_read_orb

    async def background_refresh_while_watching(*args, **kwargs):
        orb = await read_orb(*args, **kwargs)
        # the background poll applies the same, still disarmed, orb
        panel.update_alarm_from_etree(orb)
        return orb

    monkeypatch.setattr(
        ADTPulseAlarmPanel,
        "_async_read_orb",
        staticmethod(background_refresh_while_watching),
    )
    assert await panel.async_arm_away(connection, force_arm=True) is None
    assert panel.status == ADT_ALARM_ARMING
    assert panel.is_force_armed
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_armed_wins_over_a_new_error(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """An orb that shows the panel armed is a success, whatever its error div says."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )
    refused = read_file("orb_force_arm_refused.html")
    assert '<span id="spanOrbStatusText">Disarmed.</span>' in refused
    armed_with_error = refused.replace(
        '<span id="spanOrbStatusText">Disarmed.</span>',
        '<span id="spanOrbStatusText">Armed Away.</span>',
    )
    add_orb_responses(
        arm_responses,
        get_mocked_url,
        [read_file("orb_force_arm_before.html"), armed_with_error],
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    assert await panel.async_arm_away(connection, force_arm=True) is None
    assert panel.status == ADT_ALARM_AWAY
    await connection._connection_properties.async_clear_session()


def test_arm_anyway_request_keeps_blank_fields(read_file):
    """A field the prompt sends empty is still posted, as doSubmit does."""
    page = read_file("arm_disarm_open_zone.html").replace(
        "&armstate=forcearm&arm=away'", "&armstate=forcearm&arm=away&reason='"
    )
    wrapper = html.fromstring(page).find(".//div[@class='p_armDisarmWrapper']")
    _, fields = alarm_panel._arm_anyway_request(wrapper)
    assert fields["reason"] == ""


@pytest.mark.asyncio
async def test_force_arm_long_refusal_is_cut_short(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """A long Arm Anyway answer is quoted only in part."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(arm_responses, get_mocked_url, "Oops " * 500)
    add_orb_responses(
        arm_responses, get_mocked_url, [read_file("orb_force_arm_before.html")]
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    with pytest.raises(PulseArmError) as exc_info:
        await panel.async_arm_away(connection, force_arm=True)
    assert len(str(exc_info.value)) <= alarm_panel.MAX_REASON_LENGTH
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["", "<html><body>Maintenance</body></html>"])
async def test_force_arm_orb_without_status_is_unreadable(
    body, connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """An empty page, or one that isn't the orb, can't be the baseline."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )
    add_orb_responses(arm_responses, get_mocked_url, [body])
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    with pytest.raises(PulseArmError, match="Could not read the panel state"):
        await panel.async_arm_away(connection, force_arm=True)
    assert arm_anyway_forms(arm_responses) == []
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_other_armed_mode_is_not_success(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """An orb armed in another mode than asked isn't taken as this arm working."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )
    armed_stay = armed_orb(read_file).replace("Armed Away.", "Armed Stay.")
    add_orb_responses(
        arm_responses,
        get_mocked_url,
        [
            read_file("orb_force_arm_before.html"),
            armed_stay,
            read_file("orb_force_arm_refused.html"),
        ],
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    # the watch goes on past the Armed Stay orb and sees the refusal
    with pytest.raises(PulseArmError, match="not configured to bypass"):
        await panel.async_arm_away(connection, force_arm=True)
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_blank_answer_raises(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """A blank Arm Anyway answer raises PulseResponseError, not ParserError."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(arm_responses, get_mocked_url, "  \n ")
    add_orb_responses(
        arm_responses, get_mocked_url, [read_file("orb_force_arm_before.html")]
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    with pytest.raises(PulseResponseError, match="empty response"):
        await panel.async_arm_away(connection, force_arm=True)
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_blank_arm_response_is_not_success(
    connection, arm_responses, get_mocked_url
):
    """A blank answer to the normal arm raises PulseResponseError, not ParserError."""
    arm_responses.post(
        re.compile(rf"^{re.escape(get_mocked_url(ADT_ARM_DISARM_URI))}.*$"),
        body=" ",
        content_type="text/html",
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    with pytest.raises(PulseResponseError, match="empty response"):
        await panel.async_arm_away(connection)
    assert panel.status == ADT_ALARM_OFF
    await connection._connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_force_arm_not_sent_without_error_field(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm
):
    """An orb with no error div (as 27.x orbs are) can't show a refusal: not sent."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )
    add_orb_responses(
        arm_responses, get_mocked_url, [read_file("orb_gateway_offline.html")]
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    with pytest.raises(PulseArmError, match="no arm error field"):
        await panel.async_arm_away(connection, force_arm=True)
    assert arm_anyway_forms(arm_responses) == []
    await connection._connection_properties.async_clear_session()


def test_positional_constructor_unchanged():
    """The panel takes model, sat and status positionally, as before."""
    panel = ADTPulseAlarmPanel("Safewatch", TEST_SAT, ADT_ALARM_OFF)
    assert (panel.model, panel._sat, panel.status) == (
        "Safewatch",
        TEST_SAT,
        ADT_ALARM_OFF,
    )


@pytest.mark.asyncio
async def test_force_arm_watch_applies_armed_after_same_state_refresh(
    connection, arm_responses, get_mocked_url, read_file, fast_force_arm, monkeypatch
):
    """A refresh that changed nothing doesn't stop the watch's armed read applying."""
    add_arm_response(
        arm_responses, get_mocked_url, read_file, "arm_disarm_open_zone.html"
    )
    add_arm_anyway_response(
        arm_responses, get_mocked_url, read_file("force_arm_command.html")
    )
    add_orb_responses(
        arm_responses,
        get_mocked_url,
        [read_file("orb_force_arm_before.html"), armed_orb(read_file)],
    )
    panel = ADTPulseAlarmPanel(_sat=TEST_SAT, _status=ADT_ALARM_OFF)
    read_orb = ADTPulseAlarmPanel._async_read_orb
    calls = 0

    async def same_state_refresh_while_watching(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            panel.update_alarm_from_etree(
                html.fromstring(read_file("orb_force_arm_arming.html"))
            )
        return await read_orb(*args, **kwargs)

    monkeypatch.setattr(
        ADTPulseAlarmPanel,
        "_async_read_orb",
        staticmethod(same_state_refresh_while_watching),
    )
    assert await panel.async_arm_away(connection, force_arm=True) is None
    assert panel.status == ADT_ALARM_AWAY
    await connection._connection_properties.async_clear_session()
