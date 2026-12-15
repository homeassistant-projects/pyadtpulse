"""Utility functions for pyadtpulse."""

import string
import logging
import secrets
from datetime import datetime, timedelta

from lxml import html, etree
from yarl import URL

from .const import ADT_LOGIN_URI, ADT_LOGOUT_URI
from .exceptions import PulseResponseError
from .pulse_connection_properties import PulseConnectionProperties

LOG = logging.getLogger(__name__)


def remove_prefix(text: str, prefix: str) -> str:
    """
    Remove prefix from a string.

    Args:
        text (str): original text
        prefix (str): prefix to remove

    Returns:
        str: modified string

    """
    return text[text.startswith(prefix) and len(prefix) :]


def is_signed_out_url(url: URL | str | None) -> bool:
    """
    Return True if Pulse answered with its sign-in or sign-out page.

    Pulse redirects a request from an ended session there. Only the part of
    the URL after the portal version is compared, since the version varies.
    """
    if url is None:
        return False
    uri = PulseConnectionProperties.split_versioned_url(str(url))[1]
    return uri.startswith((ADT_LOGIN_URI, ADT_LOGOUT_URI))


def make_etree(
    code: int,
    response_text: str | None,
    url: URL | None,
    level: int,
    error_message: str,
) -> html.HtmlElement:
    """
    Make a parsed HTML tree from a Response using lxml.

    async_query already raises for an HTTP error status, so this only has to
    deal with a 2xx answer that has no usable body.

    Args:
        code: (int): the return code
        response_text: (Optional[str]): the response text
        url: (Optional[URL]): the URL that was queried
        level: (int): the logging level on error
        error_message: (str): the error message

    Returns:
        html.HtmlElement: the parsed HTML tree

    Raises:
        PulseResponseError: if the response has an error status, no body, or a
            body lxml can't parse

    """
    problem = None
    if code >= 400:
        problem = f"error code {code}"
    elif response_text is None or not response_text.strip():
        problem = "empty response"
    else:
        try:
            return html.fromstring(response_text)
        except etree.ParserError as ex:
            problem = f"unparseable response ({ex})"
    LOG.log(level, "%s: %s from %s", error_message, problem, url)
    raise PulseResponseError(f"{error_message}: {problem} from {url}")


FINGERPRINT_LENGTH = 2292
ALLOWABLE_CHARACTERS = list(string.ascii_letters + string.digits)
FINGERPRINT_RANGE_LEN = len(ALLOWABLE_CHARACTERS)


def generate_random_fingerprint() -> str:
    """
    Generate a random browser fingerprint string.

    Returns:
        str: a fingerprint string

    """
    # The fingerprint identifies a trusted device that can skip MFA, so it
    # comes from a cryptographically secure generator.
    return "".join(
        secrets.choice(ALLOWABLE_CHARACTERS) for _ in range(FINGERPRINT_LENGTH)
    )


def parse_pulse_datetime(datestring: str) -> datetime:
    """
    Parse pulse date strings.

    Args:
        datestring (str): the string to parse

    Raises:
        ValueError: pass through of value error if string
                    cannot be converted

    Returns:
        datetime: time value of given string

    """
    datestring = datestring.replace("\xa0", " ").rstrip()
    split_string = [s for s in datestring.split(" ") if s.strip()]
    if len(split_string) < 3:
        raise ValueError("Invalid datestring")
    t = datetime.today()
    if split_string[0].lstrip() == "Today":
        last_update = t
    elif split_string[0].lstrip() == "Yesterday":
        last_update = t - timedelta(days=1)
    else:
        tempdate = f"{split_string[0]}/{t.year}"
        last_update = datetime.strptime(tempdate, "%m/%d/%Y")
    if last_update > t:
        last_update = last_update.replace(year=t.year - 1)
    update_time = datetime.time(
        datetime.strptime(split_string[1] + split_string[2], "%I:%M%p")
    )
    last_update = datetime.combine(last_update, update_time)
    return last_update
