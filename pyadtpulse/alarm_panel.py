"""ADT Alarm Panel Dataclass."""

import re
import asyncio
import logging
from time import time, monotonic
from dataclasses import field, dataclass
from urllib.parse import unquote, parse_qsl

from lxml import html
from yarl import URL
from typeguard import typechecked

from .util import make_etree, is_signed_out_url
from .const import ADT_ORB_URI, ADT_ARM_DISARM_URI
from .exceptions import (
    PulseArmError,
    PulseResponseError,
    PulseOpenZonesError,
    PulseNotLoggedInError,
)
from .pulse_connection import PulseConnection
from .pulse_connection_properties import PulseConnectionProperties

LOG = logging.getLogger(__name__)
ADT_ALARM_AWAY = "away"
ADT_ALARM_HOME = "stay"
ADT_ALARM_OFF = "off"
ADT_ALARM_UNKNOWN = "unknown"
ADT_ALARM_ARMING = "arming"
ADT_ALARM_DISARMING = "disarming"
ADT_ALARM_NIGHT = "night"

ALARM_STATUSES = (
    ADT_ALARM_AWAY,
    ADT_ALARM_HOME,
    ADT_ALARM_OFF,
    ADT_ALARM_UNKNOWN,
    ADT_ALARM_ARMING,
    ADT_ALARM_DISARMING,
    ADT_ALARM_NIGHT,
)

ALARM_POSSIBLE_STATUS_MAP = {
    "Disarmed": (ADT_ALARM_OFF, ADT_ALARM_ARMING),
    "Armed Away": (ADT_ALARM_AWAY, ADT_ALARM_DISARMING),
    "Armed Stay": (ADT_ALARM_HOME, ADT_ALARM_DISARMING),
    "Armed Night": (ADT_ALARM_NIGHT, ADT_ALARM_DISARMING),
}

# What Pulse shows once an alarm is over, until the panel is disarmed again
UNCLEARED_ALARM = "Uncleared Alarm"
# Never reported: showing a silent alarm could give away whoever raised it
SILENT_ALARMS = ("silent panic alarm",)

ADT_ARM_DISARM_TIMEOUT: float = 20

# After Arm Anyway, Pulse answers at once, but the panel's refusal shows up
# later, as a new timestamp in the orb's hidden __error_div__ (about 9 seconds
# later in a 2026-11-30 capture). Watch the orb this long for it.
FORCE_ARM_CONFIRM_TIMEOUT: float = 20
FORCE_ARM_POLL_INTERVAL: float = 3
# RunRRACommand's answer when Pulse passed the command on to the panel
FORCE_ARM_ACCEPTED = "1.0-OKAY"
# Longest piece of a Pulse answer quoted in a PulseArmError
MAX_REASON_LENGTH = 200

_ORB_ERROR_RE = re.compile(r"^\s*(\d+),(?:[\d.]+_)?(.*?)\s*$", re.DOTALL)
_DO_SUBMIT_RE = re.compile(r"doSubmit\(\s*'([^']+)'")


def _orb_error(tree: html.HtmlElement) -> tuple[int, str] | None:
    """
    Return the timestamp and text of the orb's last arm/disarm error.

    The orb keeps the last error in a hidden div, as "<epoch ms>,<code>_<text>",
    on every refresh, so only a new timestamp marks a new error.
    """
    div = tree.find(".//div[@id='__error_div__']")
    if div is None:
        return None
    m = _ORB_ERROR_RE.match(div.text_content())
    if m is None:
        return None
    return int(m.group(1)), m.group(2)


def _orb_status_text(tree: html.HtmlElement) -> str:
    """Return the orb's status line, such as "Disarmed." or "Armed Away."."""
    span = tree.find(".//span[@id='spanOrbStatusText']")
    return "" if span is None else span.text_content().strip()


def _read_alarm_text(tree: html.HtmlElement) -> str | None:
    """
    Return the alarm an orb or summary page shows, such as "BURGLARY ALARM".

    Pulse puts it beside the status: "Armed Away. BURGLARY ALARM.". Any phrase
    ending in "alarm" counts, so an alarm worded in a way not seen before is
    still found. One that is going off comes before "Uncleared Alarm".
    """
    summary = tree.find(".//div[@id='divOrbTextSummary']")
    if summary is None:
        summary = tree.find(".//span[@class='p_boldNormalTextLarge']")
    if summary is None:
        return None
    uncleared = None
    for part in re.split(r"[.,\n]", summary.text_content()):
        phrase = " ".join(part.split())
        lowered = phrase.lower()
        if not lowered.endswith(" alarm") or lowered in SILENT_ALARMS:
            continue
        if lowered != UNCLEARED_ALARM.lower():
            return phrase
        uncleared = phrase
    return uncleared


def _arm_anyway_request(
    wrapper: html.HtmlElement,
) -> tuple[str, dict[str, str]] | None:
    """
    Return the URI and form fields the prompt's Arm Anyway button sends.

    The button's onclick is doSubmit('<versioned path>?<query>'); doSubmit
    URL-decodes it and POSTs the query as the form body. None if the prompt
    has no Arm Anyway button.
    """
    for button in wrapper.iterfind(".//input[@type='button']"):
        m = _DO_SUBMIT_RE.search(button.get("onclick", ""))
        if m is None:
            continue
        path, _, query = unquote(m.group(1).replace("\\/", "/")).partition("?")
        fields = dict(parse_qsl(query, keep_blank_values=True))
        if fields.get("href", "").endswith("/setForceArm"):
            _, uri = PulseConnectionProperties.split_versioned_url(path)
            return uri, fields
    return None


@dataclass(slots=True)
class ADTPulseAlarmPanel:
    """ADT Alarm Panel information."""

    model: str = "Unknown"
    # how many times an orb or summary page changed the status: a command
    # that waits on the panel checks it to tell whether a newer page did
    _status_changes: int = field(default=0, init=False, repr=False, compare=False)
    _sat: str = ""
    _status: str = "Unknown"
    manufacturer: str = "ADT"
    online: bool = True
    _is_force_armed: bool = False
    _last_arm_disarm: int = field(default_factory=lambda: int(time()))
    _alarm_text: str | None = field(default=None, init=False)

    @property
    def status(self) -> str:
        """
        Get alarm status.

        Returns:
            str: the alarm status

        """
        return self._status

    @status.setter
    def status(self, new_status: str) -> None:
        """
        Set alarm status.

        Args:
            new_status (str): the new alarm status

        """
        if new_status not in ALARM_STATUSES:
            raise ValueError(f"Alarm status must be one of {ALARM_STATUSES}")
        self._status = new_status

    @property
    def alarm_text(self) -> str | None:
        """
        Get the alarm Pulse shows beside the status.

        It doesn't affect the status: a panel that is armed away stays "away"
        while its alarm goes off. A silent panic alarm is never reported. If
        Pulse loses contact with the panel, this keeps the last known alarm.

        Returns:
            str | None: Pulse's text, such as "BURGLARY ALARM", or "Uncleared
                Alarm" once it is over but not cleared. None without an alarm

        """
        return self._alarm_text

    @property
    def is_away(self) -> bool:
        """
        Return wheter the system is armed away.

        Returns:
            bool: True if armed away

        """
        return self._status == ADT_ALARM_AWAY

    @property
    def is_home(self) -> bool:
        """
        Return whether system is armed at home/stay.

        Returns:
            bool: True if system is armed home/stay

        """
        return self._status == ADT_ALARM_HOME

    @property
    def is_disarmed(self) -> bool:
        """
        Return whether the system is disarmed.

        Returns:
            bool: True if the system is disarmed

        """
        return self._status == ADT_ALARM_OFF

    @property
    def is_force_armed(self) -> bool:
        """
        Return whether the system is armed in bypass mode.

        Returns:
            bool: True if system armed in bypass mode

        """
        return self._is_force_armed

    @property
    def is_arming(self) -> bool:
        """
        Return if system is attempting to arm.

        Returns:
            bool: True if system is attempting to arm

        """
        return self._status == ADT_ALARM_ARMING

    @property
    def is_disarming(self) -> bool:
        """
        Return if system is attempting to disarm.

        Returns:
            bool: True if system is attempting to disarm

        """
        return self._status == ADT_ALARM_DISARMING

    @property
    def is_armed_night(self) -> bool:
        """
        Return if system is in night mode.

        Returns:
            bool: True if system is in night mode

        """
        return self._status == ADT_ALARM_NIGHT

    @property
    def last_update(self) -> int:
        """
        Return last update time.

        Returns:
            int: last arm/disarm time, in seconds since the epoch

        """
        return self._last_arm_disarm

    @typechecked
    async def _arm(
        self, connection: PulseConnection, mode: str, force_arm: bool
    ) -> None:
        """
        Set arm status.

        Returns once Pulse has accepted the command; the status then shows
        arming or disarming until the next update.

        Args:
            connection (PulseConnection): the connection to use
            mode (str): the mode to set the alarm to
            force_arm (bool): True if arm force

        Raises:
            PulseOpenZonesError: if zones are open and force_arm wasn't set
            PulseArmError: if Pulse or the panel refused the command, or the
                alarm can't go straight from its current mode to this one
            PulseResponseError: if Pulse's answer is empty or not recognized
            PulseNotLoggedInError: if Pulse answered with the sign-in or sign-out page
            PulseClientConnectionError: if the client cannot connect
            PulseServerConnectionError: if there is a server error
            PulseServiceTemporarilyUnavailableError: if the server returns a
                Retry-After header

        A force arm sends the normal arm first, as the portal does. If Pulse
        asks to confirm because zones are open, it sends what the prompt's Arm
        Anyway button sends, then watches the orb for the panel's refusal.

        """
        LOG.debug("Setting ADT alarm %s to %s, force = %s", self._sat, mode, force_arm)
        if self._status == mode:
            LOG.warning(
                "Attempting to set alarm status %s to existing status %s",
                mode,
                self._status,
            )
        if ADT_ALARM_OFF not in (self._status, mode):
            LOG.warning("Cannot set alarm status from %s to %s", self._status, mode)
            raise PulseArmError(
                f"Cannot change the alarm from {self._status} to {mode}; "
                "disarm it first"
            )
        start_changes = self._status_changes
        params = {
            "href": "rest/adt/ui/client/security/setArmState",
            "armstate": self._status,  # existing state
            "arm": mode,  # new state
            "sat": self._sat,
        }

        response = await connection.async_query(
            ADT_ARM_DISARM_URI,
            method="POST",
            extra_params=params,
            timeout=10,
        )
        tree = self._arm_response_tree(response, mode)

        arm_result = tree.find(
            path=".//div[@class='p_armDisarmWrapper']",
            namespaces=None,
        )
        if arm_result is None:
            LOG.warning(
                "Could not set alarm state to %s: response not recognized", mode
            )
            raise PulseResponseError(
                f"the answer to setting the alarm to {mode} is not the arm/disarm page"
            )
        forced = False
        if arm_result.find(".//div") is not None:
            message = arm_result.find(".//div[@id='armDisarmMsg']")
            error_text = (message if message is not None else arm_result).text_content()
            error_text = " ".join(error_text.replace("Arm AnywayCancel", "").split())
            arm_anyway = _arm_anyway_request(arm_result)
            if not force_arm or mode == ADT_ALARM_OFF or arm_anyway is None:
                LOG.warning(
                    "Could not set alarm state to %s because %s", mode, error_text
                )
                if arm_anyway is not None and mode != ADT_ALARM_OFF:
                    # the "Arm Anyway / Cancel" prompt: zones are open
                    raise PulseOpenZonesError(error_text)
                raise PulseArmError(error_text or f"Pulse refused to set {mode}")
            if arm_anyway[1].get("arm") != mode:
                LOG.warning(
                    "Could not set alarm state to %s: Arm Anyway would arm %s",
                    mode,
                    arm_anyway[1].get("arm"),
                )
                raise PulseArmError(
                    f"Pulse offered to arm {arm_anyway[1].get('arm')} anyway, "
                    f"not {mode}"
                )
            LOG.info("Arming %s anyway: %s", mode, error_text)
            await self._async_arm_anyway(connection, mode, *arm_anyway, start_changes)
            forced = True
        # an orb or summary update that changed the status while Arm Anyway
        # was watched is newer than this command: leave it, and the force flag,
        # as it shows. (The watch applying its own armed read counts too; then
        # the status is the mode asked for.)
        unchanged = self._status_changes == start_changes
        if unchanged or self._status == mode:
            self._is_force_armed = forced
        if unchanged:
            if mode == ADT_ALARM_OFF:
                self._status = ADT_ALARM_DISARMING
            else:
                self._status = ADT_ALARM_ARMING
        self._last_arm_disarm = int(time())

    def _arm_response_tree(
        self, response: tuple[int, str | None, URL | None], mode: str
    ) -> html.HtmlElement:
        """
        Parse an arm response, raising if the session has ended.

        Raises:
            PulseNotLoggedInError: if the response is the sign-in or sign-out page
            PulseResponseError: if the response is empty or can't be parsed

        """
        code, text, url = response
        if is_signed_out_url(url):
            LOG.warning("Could not set alarm state to %s: not signed in", mode)
            raise PulseNotLoggedInError()
        return make_etree(
            code,
            text,
            url,
            logging.WARNING,
            f"Failed updating ADT Pulse alarm {self._sat} to {mode}",
        )

    @staticmethod
    async def _async_read_orb(
        connection: PulseConnection, level: int, error_message: str
    ) -> html.HtmlElement:
        """
        Read the orb, raising if the session has ended.

        Raises:
            PulseNotLoggedInError: if Pulse answered with the sign-in or sign-out page
            PulseResponseError: if the response is empty, can't be parsed, or
                has no orb status

        """
        code, text, url = await connection.async_query(
            ADT_ORB_URI,
            extra_headers={"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
        )
        if is_signed_out_url(url):
            LOG.warning("Could not read the orb: not signed in")
            raise PulseNotLoggedInError()
        tree = make_etree(code, text, url, level, error_message)
        if tree.find(".//span[@id='spanOrbStatusText']") is None:
            # some other page: nothing to compare a refusal against
            LOG.log(level, "%s: no orb status in the response", error_message)
            raise PulseResponseError(f"{error_message}: no orb status in the response")
        return tree

    async def _async_arm_anyway(
        self,
        connection: PulseConnection,
        mode: str,
        uri: str,
        fields: dict[str, str],
        start_changes: int,
    ) -> None:
        """
        Send Arm Anyway, then watch the orb until the panel refuses or arms.

        Pulse answers Arm Anyway before the panel acts. A refusal shows up only
        in the orb, as a new __error_div__ timestamp, so read the orb's error
        first and look for a newer one. Without that first read a refusal
        can't be told from an old error, so Arm Anyway isn't sent. Returning
        means no refusal was seen within FORCE_ARM_CONFIRM_TIMEOUT.

        Raises:
            PulseArmError: if Pulse or the panel refused the command, or the
                orb couldn't be read before sending it
            PulseNotLoggedInError: if Pulse answered with the sign-in or sign-out page

        """
        try:
            before = await self._async_read_orb(
                connection,
                logging.WARNING,
                "Could not read the orb before arming anyway",
            )
        except PulseResponseError as ex:
            raise PulseArmError(
                f"Could not read the panel state, so did not arm {mode} anyway"
            ) from ex
        if before.find(".//div[@id='__error_div__']") is None:
            # where a refusal shows up; captured 27.x orbs (online or not) have
            # none, every 31.0.0-39 orb has one
            LOG.warning(
                "The orb (%s) has no arm error field; not arming %s anyway",
                _orb_status_text(before),
                mode,
            )
            raise PulseArmError(
                f"The orb shows no arm error field, so a refusal couldn't be "
                f"seen; did not arm {mode} anyway"
            )
        baseline = _orb_error(before)
        code, text, url = await connection.async_query(
            uri, method="POST", extra_params=fields, timeout=10
        )
        self._arm_response_tree((code, text, url), mode)
        # Pulse wraps every answer in "Could not process the request!" and
        # puts the panel command's status after "Error:".
        body = html.fromstring(text or "<p></p>").text_content()
        status = body.rpartition("Error:")[2].strip()
        if status != FORCE_ARM_ACCEPTED:
            reason = " ".join(body.split())[:MAX_REASON_LENGTH]
            raise PulseArmError(reason or "empty response")
        deadline = monotonic() + FORCE_ARM_CONFIRM_TIMEOUT
        while monotonic() < deadline:
            await asyncio.sleep(FORCE_ARM_POLL_INTERVAL)
            try:
                orb = await self._async_read_orb(
                    connection,
                    logging.DEBUG,
                    "Could not read the orb after arming anyway",
                )
            except PulseResponseError:
                # one unusable read doesn't end the watch: try again until
                # the deadline
                continue
            if _orb_status_text(orb).startswith(f"Armed {mode.capitalize()}"):
                # the panel armed: show it now rather than arming until the
                # next orb update, which may not come for a while. Unless an
                # orb update since has moved the status on: this read may be
                # older than it.
                if self._status_changes == start_changes:
                    self.update_alarm_from_etree(orb)
                return
            error = _orb_error(orb)
            if error is not None and error != baseline:
                LOG.warning("Panel refused to arm %s anyway: %s", mode, error[1])
                raise PulseArmError(error[1])
        LOG.debug("No refusal seen %ss after arming anyway", FORCE_ARM_CONFIRM_TIMEOUT)

    @typechecked
    async def async_arm_away(
        self, connection: PulseConnection, force_arm: bool = False
    ) -> None:
        """
        Arm alarm away async.

        Args:
            connection (PulseConnection): the connection to use
            force_arm (bool, Optional): force system to arm

        Raises:
            See _arm.

        """
        return await self._arm(connection, ADT_ALARM_AWAY, force_arm)

    @typechecked
    async def async_arm_home(
        self, connection: PulseConnection, force_arm: bool = False
    ) -> None:
        """
        Arm alarm home async.

        Args:
            connection (PulseConnection): the connection to use
            force_arm (bool, Optional): force system to arm
        Raises:
            See _arm.

        """
        return await self._arm(connection, ADT_ALARM_HOME, force_arm)

    @typechecked
    async def async_arm_night(
        self, connection: PulseConnection, force_arm: bool = False
    ) -> None:
        """
        Arm alarm night async.

        Args:
            connection (PulseConnection): the connection to use
            force_arm (bool, Optional): force system to arm
        Raises:
            See _arm.

        """
        return await self._arm(connection, ADT_ALARM_NIGHT, force_arm)

    @typechecked
    async def async_disarm(self, connection: PulseConnection) -> None:
        """
        Disarm alarm async.

        Raises:
            See _arm.

        """
        return await self._arm(connection, ADT_ALARM_OFF, False)

    @typechecked
    def update_alarm_from_etree(self, summary_html_etree: html.HtmlElement) -> None:
        """
        Update the alarm status and text from the provided lxml etree.

        Args:
            summary_html_etree: html.HtmlElement: the parsed response tree.

        Returns:
            None: This function does not return anything.

        """
        old_status = self._status
        self._update_alarm_from_etree(summary_html_etree)
        if self._status != old_status:
            self._status_changes += 1

    def _update_alarm_from_etree(self, summary_html_etree: html.HtmlElement) -> None:
        """Set the status and alarm text from a parsed orb or summary page."""
        LOG.debug("Updating alarm status")
        value = summary_html_etree.find(
            path=".//span[@class='p_boldNormalTextLarge']",
            namespaces=None,
        )
        sat_location = "security_button_0"
        status_found = False
        last_updated = int(time())
        text = ""
        if value is not None:
            lines = value.text_content().strip().splitlines()
            text = lines[0] if lines else ""

            for (
                current_status,
                possible_statuses,
            ) in ALARM_POSSIBLE_STATUS_MAP.items():
                if text.startswith(current_status):
                    status_found = True
                    if (
                        self._status != possible_statuses[1]
                        or last_updated - self._last_arm_disarm > ADT_ARM_DISARM_TIMEOUT
                    ):
                        self._status = possible_statuses[0]
                        self._last_arm_disarm = last_updated
                    break

        alarm_text = _read_alarm_text(summary_html_etree)
        # a page without the panel's status can't say that an alarm is over
        if alarm_text != self._alarm_text and (alarm_text or status_found):
            LOG.info("Alarm text changed to %s", alarm_text)
            self._alarm_text = alarm_text

        if not status_found:
            if value is None:
                LOG.warning("Failed to find alarm status on the page")
            elif not text.startswith("Status Unavailable"):
                LOG.warning("Failed to get alarm status from '%s'", text)
            self._status = ADT_ALARM_UNKNOWN
            self._last_arm_disarm = last_updated
            return
        LOG.debug("Alarm status = %s", self._status)
        sat_string = f'.//input[@id="{sat_location}"]'
        sat_button = summary_html_etree.find(
            path=sat_string,
            namespaces=None,
        )
        if sat_button is not None and "onclick" in sat_button.attrib:
            on_click = sat_button.attrib["onclick"]
            match = re.search(r"sat=([a-z0-9\-]+)", on_click)
            if match:
                self._sat = match.group(1)
        if not self._sat:
            LOG.warning("No sat recorded and was unable to extract sat.")
        else:
            LOG.debug("Extracted sat = %s", self._sat)

    @typechecked
    def set_alarm_attributes(self, alarm_attributes: dict[str, str]) -> None:
        """
        Set alarm attributes including model, manufacturer, and online status.

        Args:
            self (object): The instance of the alarm.
            alarm_attributes (dict[str, str]): A dictionary containing alarm attributes.

        Returns:
            None

        """
        self.model = alarm_attributes.get("type_model", "Unknown")
        self.manufacturer = alarm_attributes.get("manufacturer_provider", "ADT")
        self.online = alarm_attributes.get("status", "Offline") == "Online"
        LOG.debug(
            "Set alarm attributes: Model = %s, Manufacturer = %s, Online = %s",
            self.model,
            self.manufacturer,
            self.online,
        )
