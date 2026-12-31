"""Test Pulse Query Manager."""

import re
import time
import asyncio
from typing import Any, Literal
from unittest.mock import AsyncMock
from collections.abc import Callable

import pytest
import aiohttp
import pytest_asyncio
from lxml import html
from yarl import URL
from aioresponses import aioresponses

from tests.conftest import LoginType, add_logout, add_signin, add_custom_response
from pyadtpulse.site import ADTPulseSite
from pyadtpulse.const import (
    ADT_ORB_URI,
    ADT_LOGIN_URI,
    ADT_DEVICE_URI,
    ADT_LOGOUT_URI,
    ADT_SYSTEM_URI,
    ADT_SUMMARY_URI,
    ADT_TIMEOUT_URI,
    DEFAULT_API_HOST,
    ADT_GATEWAY_STRING,
    ADT_SYNC_CHECK_URI,
)
from pyadtpulse.exceptions import (
    PulseResponseError,
    PulseConnectionError,
    PulseMFARequiredError,
    PulseNotLoggedInError,
    PulseAccountLockedError,
    PulseAuthenticationError,
    PulseGatewayOfflineError,
    PulseClientConnectionError,
    PulseServerConnectionError,
    PulseServiceTemporarilyUnavailableError,
)
from pyadtpulse.pulse_backoff import PulseBackoff
from pyadtpulse.pulse_connection import PulseConnection
from pyadtpulse.pyadtpulse_async import (
    KEEPALIVE_TASK_NAME,
    PulseUpdate,
    PyADTPulseAsync,
)
from pyadtpulse.pulse_authentication_properties import PulseAuthenticationProperties

DEFAULT_SYNC_CHECK = "234532-456432-0"
NEXT_SYNC_CHECK = "234533-456432-0"
FAST_POLL_INTERVAL = 0.05
FAST_BACKOFF_INTERVAL = 0.05


def set_keepalive(get_mocked_url, mocked_server_responses, repeat: bool = False):
    """Set keepalive for the mocked server responses."""
    m = mocked_server_responses
    m.post(
        get_mocked_url(ADT_TIMEOUT_URI),
        body="",
        content_type="text/html",
        repeat=repeat,
    )


@pytest.mark.asyncio
async def test_mocked_responses(
    read_file: Callable[..., str],
    mocked_server_responses: aioresponses,
    get_mocked_mapped_static_responses: dict[str, str],
    get_mocked_url: Callable[..., str],
    extract_ids_from_data_directory: list[str],
):
    """Fixture to test mocked responses."""
    static_responses = get_mocked_mapped_static_responses
    m = mocked_server_responses
    async with aiohttp.ClientSession() as session:
        for url, file_name in static_responses.items():
            # Make an HTTP request to the URL
            response = await session.get(url)

            # Assert the status code is 200
            assert response.status == 200

            # Assert the content matches the content of the file
            expected_content = read_file(file_name)
            actual_content = await response.text()
            assert actual_content == expected_content
        devices = extract_ids_from_data_directory
        for device_id in devices:
            response = await session.get(
                f"{get_mocked_url(ADT_DEVICE_URI)}?id={device_id}"
            )
            assert response.status == 200
            expected_content = read_file(f"device_{device_id}.html")
            actual_content = await response.text()
            assert actual_content == expected_content

        # redirects
        add_custom_response(
            mocked_server_responses,
            read_file,
            get_mocked_url(ADT_LOGIN_URI),
            file_name="signin.html",
        )
        response = await session.get(f"{DEFAULT_API_HOST}/", allow_redirects=True)
        assert response.status == 200
        actual_content = await response.text()
        expected_content = read_file("signin.html")
        assert actual_content == expected_content
        add_custom_response(
            mocked_server_responses,
            read_file,
            get_mocked_url(ADT_LOGIN_URI),
            file_name="signin.html",
        )
        response = await session.get(get_mocked_url(ADT_LOGOUT_URI))
        assert response.status == 200
        expected_content = read_file("signin.html")
        actual_content = await response.text()
        assert actual_content == expected_content
        add_signin(
            LoginType.SUCCESS, mocked_server_responses, get_mocked_url, read_file
        )
        response = await session.post(get_mocked_url(ADT_LOGIN_URI))
        assert response.status == 200
        expected_content = read_file(static_responses[get_mocked_url(ADT_SUMMARY_URI)])
        actual_content = await response.text()
        assert actual_content == expected_content
        pattern = re.compile(rf"{re.escape(get_mocked_url(ADT_SYNC_CHECK_URI))}/?.*$")
        m.get(pattern, status=200, body="1-0-0", content_type="text/html")
        response = await session.get(
            get_mocked_url(ADT_SYNC_CHECK_URI), params={"ts": "first call"}
        )
        assert response.status == 200
        actual_content = await response.text()
        expected_content = "1-0-0"
        assert actual_content == expected_content
        set_keepalive(get_mocked_url, m)
        response = await session.post(get_mocked_url(ADT_TIMEOUT_URI))


@pytest_asyncio.fixture
async def adt_pulse_instance(
    mocked_server_responses: aioresponses,
    extract_ids_from_data_directory: list[str],
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
):
    """Create an instance of PyADTPulseAsync and login."""
    p = PyADTPulseAsync("testuser@example.com", "testpassword", "testfingerprint")
    add_signin(LoginType.SUCCESS, mocked_server_responses, get_mocked_url, read_file)
    await p.async_login()
    # Use fast timing values for test determinism and runtime.
    p.site.gateway.poll_interval = FAST_POLL_INTERVAL
    p.site.gateway.backoff.initial_backoff_interval = FAST_BACKOFF_INTERVAL
    p.site.gateway.backoff._max_backoff_interval = 0.2
    p._pulse_connection_status.get_backoff().initial_backoff_interval = (
        FAST_BACKOFF_INTERVAL
    )
    p._pulse_connection_status.get_backoff()._max_backoff_interval = 0.2
    p._pulse_connection.login_backoff.initial_backoff_interval = FAST_BACKOFF_INTERVAL
    p._pulse_connection.login_backoff._max_backoff_interval = 0.2
    # Assertions after login
    assert p._pulse_connection_status.authenticated_flag.is_set()
    assert p._pulse_connection_status.get_backoff().backoff_count == 0
    assert p._pulse_connection.login_in_progress is False
    assert p._pulse_connection.login_backoff.backoff_count == 0
    assert p.site.name == "Robert Lippmann"
    assert p._timeout_task is not None
    assert p._timeout_task.get_name() == p._get_timeout_task_name()
    assert p._sync_task is None
    assert p.site.zones_as_dict is not None
    assert len(p.site.zones_as_dict) == len(extract_ids_from_data_directory) - 3
    return p, mocked_server_responses


@pytest.mark.asyncio
async def test_login(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    extract_ids_from_data_directory: list[str],
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
):
    """Fixture to test login."""
    p, response = adt_pulse_instance
    # make sure everything is there on logout

    assert p._pulse_connection_status.get_backoff().backoff_count == 0
    assert p._pulse_connection.login_in_progress is False
    assert p._pulse_connection.login_backoff.backoff_count == 0
    add_logout(response, get_mocked_url, read_file)
    add_custom_response(
        response,
        read_file,
        get_mocked_url(ADT_LOGIN_URI),
        file_name=LoginType.SUCCESS.value,
    )
    await p.async_logout()
    assert not p._pulse_connection_status.authenticated_flag.is_set()
    assert p._pulse_connection_status.get_backoff().backoff_count == 0
    assert p._pulse_connection.login_in_progress is False
    assert p._pulse_connection.login_backoff.backoff_count == 0
    assert p.site.name == "Robert Lippmann"
    assert p.site.zones_as_dict is not None
    assert len(p.site.zones_as_dict) == len(extract_ids_from_data_directory) - 3
    assert p._timeout_task is None


@pytest.mark.asyncio
async def test_fixture_account_data_is_parsed(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
):
    """Verify representative values from the captured account responses."""
    p, _response = adt_pulse_instance

    gateway = p.site.gateway
    assert gateway.is_online
    assert gateway.manufacturer == "ADT Pulse Gateway"
    assert gateway.model == "PGZNG1"
    assert str(gateway.broadband_lan_ip_address) == "192.168.1.31"
    assert gateway.broadband_lan_mac == "a4:11:62:35:07:96"

    alarm_panel = p.site.alarm_control_panel
    assert alarm_panel.is_disarmed

    zones = p.site.zones_as_dict
    assert zones[10].name == "Garage Door"
    assert zones[10].state == "OK"
    assert zones[11].name == "Patio Door"
    assert zones[11].state == "OK"
    assert zones[17].name == "Basement Smoke"
    assert zones[17].state == "OK"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "test_type",
    (
        (LoginType.FAIL, PulseAuthenticationError),
        (LoginType.NOT_SIGNED_IN, PulseNotLoggedInError),
        (LoginType.MFA, PulseMFARequiredError),
    ),
)
async def test_login_failures(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
    test_type: Literal[LoginType.FAIL, LoginType.NOT_SIGNED_IN, LoginType.MFA],
):
    """Test login failures."""
    p, response = adt_pulse_instance
    assert p._pulse_connection.login_backoff.backoff_count == 0, "initial"
    add_logout(response, get_mocked_url, read_file)
    await p.async_logout()
    assert p._pulse_connection.login_backoff.backoff_count == 0, "post logout"

    assert p._pulse_connection.login_backoff.backoff_count == 0, str(test_type[0])  # type: ignore
    add_signin(test_type[0], response, get_mocked_url, read_file)  # type: ignore
    with pytest.raises(test_type[1]):  # type: ignore
        await p.async_login()
    await asyncio.sleep(0)
    assert p._timeout_task is None or p._timeout_task.done()
    assert p._pulse_connection.login_backoff.backoff_count == 0, str(test_type)
    add_signin(LoginType.SUCCESS, response, get_mocked_url, read_file)
    await p.async_login()
    assert p._pulse_connection.login_backoff.backoff_count == 0


async def do_wait_for_update(p: PyADTPulseAsync, shutdown_event: asyncio.Event):
    """Wait for an update from the Pulse server."""
    while not shutdown_event.is_set():
        try:
            await p.async_wait_for_update()
        except asyncio.CancelledError:
            break


@pytest.mark.asyncio
async def test_wait_for_update(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
):
    """Test the async_wait_for_update method of PyADTPulseAsync."""
    p, responses = adt_pulse_instance
    p.site.gateway.poll_interval = FAST_POLL_INTERVAL
    shutdown_event = asyncio.Event()
    task = asyncio.create_task(do_wait_for_update(p, shutdown_event))
    await p.async_logout()
    assert p._sync_task is None
    assert p.site.name == "Robert Lippmann"
    with pytest.raises(PulseNotLoggedInError):
        await task

    # test exceptions
    # check we can't wait for update if not logged in
    with pytest.raises(PulseNotLoggedInError):
        await p.async_wait_for_update()

    add_signin(LoginType.SUCCESS, responses, get_mocked_url, read_file)
    await p.async_login()
    await p.async_logout()


def make_sync_check_pattern(get_mocked_url):
    """Create a regex pattern for the sync check URL."""
    return re.compile(rf"{re.escape(get_mocked_url(ADT_SYNC_CHECK_URI))}/?.*$")


# @pytest.mark.asyncio
# @pytest.mark.parametrize("test_requests", (False, True))
# @pytest.mark.timeout(60)
# async def test_orb_update(
#     adt_pulse_instance: tuple[PyADTPulseAsync, Any],
#     get_mocked_url: Callable[..., str],
#     read_file: Callable[..., str],
#     test_requests: bool,
# ):
#     p, response = await adt_pulse_instance
#     pattern = make_sync_check_pattern(get_mocked_url)

#     def signal_status_change():
#         response.get(
#             pattern,
#             body=DEFAULT_SYNC_CHECK,
#             content_type="text/html",
#         )
#         response.get(pattern, body="1-0-0", content_type="text/html")
#         response.get(pattern, body="2-0-0", content_type="text/html")
#         response.get(
#             pattern,
#             body=NEXT_SYNC_CHECK,
#             content_type="text/html",
#         )
#         response.get(
#             pattern,
#             body=NEXT_SYNC_CHECK,
#             content_type="text/html",
#         )

#     def open_patio():
#         response.get(
#             get_mocked_url(ADT_ORB_URI),
#             body=read_file("orb_patio_opened.html"),
#             content_type="text/html",
#         )
#         signal_status_change()

#     def close_all():
#         response.get(
#             get_mocked_url(ADT_ORB_URI),
#             body=read_file("orb.html"),
#             content_type="text/html",
#         )
#         signal_status_change()

#     def open_garage():
#         response.get(
#             get_mocked_url(ADT_ORB_URI),
#             body=read_file("orb_garage.html"),
#             content_type="text/html",
#         )
#         signal_status_change()

#     def open_both_garage_and_patio():
#         response.get(
#             get_mocked_url(ADT_ORB_URI),
#             body=read_file("orb_patio_garage.html"),
#             content_type="text/html",
#         )
#         signal_status_change()

#     def setup_sync_check():
#         open_patio()
#         close_all()

#     async def test_sync_check_and_orb():
#         code, content, _ = await p._pulse_connection.async_query(
#             ADT_ORB_URI, requires_authentication=False
#         )
#         assert code == 200
#         assert content == read_file("orb_patio_opened.html")
#         await asyncio.sleep(1)
#         code, content, _ = await p._pulse_connection.async_query(
#             ADT_ORB_URI, requires_authentication=False
#         )
#         assert code == 200
#         assert content == read_file("orb.html")
#         await asyncio.sleep(1)
#         for _ in range(1):
#             code, content, _ = await p._pulse_connection.async_query(
#                 ADT_SYNC_CHECK_URI, requires_authentication=False
#             )
#             assert code == 200
#             assert content == DEFAULT_SYNC_CHECK
#             code, content, _ = await p._pulse_connection.async_query(
#                 ADT_SYNC_CHECK_URI, requires_authentication=False
#             )
#             assert code == 200
#             assert content == "1-0-0"
#             code, content, _ = await p._pulse_connection.async_query(
#                 ADT_SYNC_CHECK_URI, requires_authentication=False
#             )
#             assert code == 200
#             assert content == "2-0-0"
#             code, content, _ = await p._pulse_connection.async_query(
#                 ADT_SYNC_CHECK_URI, requires_authentication=False
#             )
#             assert code == 200
#             assert content == NEXT_SYNC_CHECK
#             code, content, _ = await p._pulse_connection.async_query(
#                 ADT_SYNC_CHECK_URI, requires_authentication=False
#             )
#             assert code == 200
#             assert content == NEXT_SYNC_CHECK

#     # do a first run though to make sure aioresponses will work ok
#     if not test_requests:
#         setup_sync_check()
#         await test_sync_check_and_orb()
#         await p.async_logout()
#         assert p._sync_task is None
#         assert p._timeout_task is None
#         return
#     await p.async_logout()
#     for j in range(2):
#         if j == 0:
#             zone = 11
#         else:
#             zone = 10
#         for i in range(2):
#             if i == 0:
#                 if j == 0:
#                     open_patio()
#                 else:
#                     open_garage()
#                 state = "Open"
#             else:
#                 close_all()
#                 state = "OK"
#             add_signin(LoginType.SUCCESS, response, get_mocked_url, read_file)
#             await p.async_login()
#             await p.async_wait_for_update()
#             await p.async_logout()
#             assert len(p.site.zones) == 13
#             assert p.site.zones_as_dict[zone].state == state
#             assert p._sync_task is not None


@pytest.mark.asyncio
async def test_keepalive_check(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
):
    """Test that login starts the keepalive task and logout stops it."""
    p, response = adt_pulse_instance
    task = p._timeout_task
    assert task is not None
    await asyncio.sleep(0)
    assert task.get_name() == KEEPALIVE_TASK_NAME
    assert not task.done()
    add_logout(response, get_mocked_url, read_file)
    await p.async_logout()
    assert task.done()
    assert p._timeout_task is None


@pytest.mark.asyncio
async def test_infinite_sync_check(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
):
    """Test the infinite sync check."""
    p, response = adt_pulse_instance
    p.site.gateway.poll_interval = FAST_POLL_INTERVAL
    pattern = re.compile(rf"{re.escape(get_mocked_url(ADT_SYNC_CHECK_URI))}/?.*$")
    response.get(
        pattern,
        body=DEFAULT_SYNC_CHECK,
        content_type="text/html",
        repeat=True,
    )
    shutdown_event = asyncio.Event()
    shutdown_event.clear()
    task = asyncio.create_task(do_wait_for_update(p, shutdown_event))
    await asyncio.sleep(0.2)
    # the sync check keeps polling, and no update or error wakes the waiter
    assert count_requests(response, "GET", ADT_SYNC_CHECK_URI) >= 2
    assert not task.done()
    assert p._sync_task is not None
    assert not p._sync_task.done()
    assert p._update_exception is None
    shutdown_event.set()
    task.cancel()
    await task


def count_requests(responses: aioresponses, method: str, uri: str) -> int:
    """Count the requests aioresponses saw for a method and a URI."""
    return sum(
        len(calls)
        for (req_method, url), calls in responses.requests.items()
        if req_method == method and url.path.endswith(uri)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "test_type",
    (
        (LoginType.FAIL, PulseAuthenticationError),
        (LoginType.MFA, PulseMFARequiredError),
    ),
)
async def test_sync_check_errors(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
    test_type: tuple[LoginType, type[Exception]],
):
    """A relogin the sync check can't finish ends the tasks and is reported."""
    p, response = adt_pulse_instance
    pattern = make_sync_check_pattern(get_mocked_url)
    # the sync check finds the session logged out...
    response.get(
        pattern,
        body="",
        content_type="text/html",
        status=307,
        headers={"Location": get_mocked_url(ADT_LOGIN_URI)},
    )
    # ...and the relogin fails for good
    add_signin(test_type[0], response, get_mocked_url, read_file)
    with pytest.raises(test_type[1]):
        await asyncio.wait_for(p.async_wait_for_update(), 5)
    assert p._sync_task is None or p._sync_task.done()
    assert p._timeout_task is None
    # the client recovers after a successful login
    add_signin(LoginType.SUCCESS, response, get_mocked_url, read_file)
    await p.async_login()
    assert p._timeout_task is not None
    add_logout(response, get_mocked_url, read_file)
    await p.async_logout()


@pytest.mark.asyncio
async def test_multiple_login(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    extract_ids_from_data_directory: list[str],
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
):
    """Test multiple login and logout."""
    p, response = adt_pulse_instance
    add_signin(LoginType.SUCCESS, response, get_mocked_url, read_file)
    await p.async_login()
    assert p.site.zones_as_dict is not None
    assert len(p.site.zones_as_dict) == len(extract_ids_from_data_directory) - 3
    add_logout(response, get_mocked_url, read_file)
    await p.async_logout()
    assert p.site.zones_as_dict is not None
    assert len(p.site.zones_as_dict) == len(extract_ids_from_data_directory) - 3
    add_signin(LoginType.SUCCESS, response, get_mocked_url, read_file)
    await p.async_login()
    assert p.site.zones_as_dict is not None
    assert len(p.site.zones_as_dict) == len(extract_ids_from_data_directory) - 3
    add_signin(LoginType.SUCCESS, response, get_mocked_url, read_file)
    assert p.site.zones_as_dict is not None
    assert len(p.site.zones_as_dict) == len(extract_ids_from_data_directory) - 3


@pytest.mark.asyncio
async def test_gateway_offline(
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
):
    """Test the gateway offline scenario."""
    p, response = adt_pulse_instance
    p.site.gateway.poll_interval = FAST_POLL_INTERVAL
    p.site.gateway.backoff.initial_backoff_interval = FAST_BACKOFF_INTERVAL
    p.site.gateway.backoff._max_backoff_interval = 0.2
    pattern = make_sync_check_pattern(get_mocked_url)
    response.get(
        get_mocked_url(ADT_ORB_URI), body=read_file("orb_gateway_offline.html")
    )
    response.get(
        pattern,
        body=DEFAULT_SYNC_CHECK,
        content_type="text/html",
    )
    response.get(
        pattern,
        body="1-0-0",
        content_type="text/html",
    )
    response.get(
        pattern,
        body=DEFAULT_SYNC_CHECK,
        content_type="text/html",
    )
    response.get(
        pattern,
        body=DEFAULT_SYNC_CHECK,
        content_type="text/html",
    )
    num_backoffs = 3
    for _i in range(3):
        response.get(
            pattern,
            body=DEFAULT_SYNC_CHECK,
            content_type="text/html",
        )
    # success case
    response.get(get_mocked_url(ADT_ORB_URI), body=read_file("orb.html"), repeat=True)
    response.get(
        pattern,
        body="1-0-0",
        content_type="text/html",
    )
    response.get(
        pattern, body=DEFAULT_SYNC_CHECK, content_type="text/html", repeat=True
    )
    add_logout(response, get_mocked_url, read_file)
    assert p.site.gateway.poll_interval == FAST_POLL_INTERVAL
    # FIXME: why + 2?
    for _i in range(num_backoffs + 2):
        with pytest.raises(PulseGatewayOfflineError):
            await p.async_wait_for_update()

    await p.async_wait_for_update()
    assert p.site.gateway.is_online
    assert p.site.gateway.backoff.get_current_backoff_interval() == 0

    await p.async_logout()
    await p._pulse_connection.async_quick_logout()
    assert p._sync_task is None
    assert p._timeout_task is None


@pytest.mark.asyncio
async def test_not_logged_in(
    mocked_server_responses: aioresponses,
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
):
    """Test the not logged in scenario."""
    p = PyADTPulseAsync("testuser@example.com", "testpassword", "testfingerprint")
    try:
        add_signin(
            LoginType.SUCCESS,
            mocked_server_responses,
            get_mocked_url,
            read_file,
        )
        add_logout(mocked_server_responses, get_mocked_url, read_file)
        with pytest.raises(PulseNotLoggedInError):
            await p.async_wait_for_update()
        with pytest.raises(PulseNotLoggedInError):
            await p.async_wait_for_update()
        await p.async_login()
        await p.async_logout()
        with pytest.raises(PulseNotLoggedInError):
            await p.async_wait_for_update()
        with pytest.raises(PulseNotLoggedInError):
            await p.async_wait_for_update()
        add_signin(
            LoginType.SUCCESS,
            mocked_server_responses,
            get_mocked_url,
            read_file,
        )
        add_logout(mocked_server_responses, get_mocked_url, read_file)
        pattern = make_sync_check_pattern(get_mocked_url)
        mocked_server_responses.get(
            pattern, body=DEFAULT_SYNC_CHECK, content_type="text/html", repeat=True
        )
        mocked_server_responses.get(
            get_mocked_url(ADT_ORB_URI), body=read_file("orb.html"), repeat=True
        )
        await p.async_login()
        p.site.gateway.poll_interval = FAST_POLL_INTERVAL
        task = asyncio.create_task(do_wait_for_update(p, asyncio.Event()))
        await asyncio.sleep(0.2)
        await p.async_logout()
        with pytest.raises(PulseNotLoggedInError):
            await task
        with pytest.raises(PulseNotLoggedInError):
            await p.async_wait_for_update()
        await asyncio.sleep(0.1)
        with pytest.raises(PulseNotLoggedInError):
            await p.async_wait_for_update()
    finally:
        try:
            await p._pulse_connection.async_quick_logout()
        except BaseException:
            pass


@pytest.mark.asyncio
async def test_connection_fails_wait_for_update(
    mocked_server_responses: aioresponses,
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
):
    """Test the async_wait_for_update method when the connection fails."""
    p = PyADTPulseAsync("testuser@example.com", "testpassword", "testfingerprint")
    try:
        add_signin(
            LoginType.SUCCESS,
            mocked_server_responses,
            get_mocked_url,
            read_file,
        )
        add_logout(mocked_server_responses, get_mocked_url, read_file)
        mocked_server_responses.get(
            get_mocked_url(ADT_ORB_URI), body=read_file("orb.html"), repeat=True
        )
        await p.async_login()
        p.site.gateway.poll_interval = FAST_POLL_INTERVAL
        p._pulse_connection_status.get_backoff().initial_backoff_interval = (
            FAST_BACKOFF_INTERVAL
        )
        p._pulse_connection_status.get_backoff()._max_backoff_interval = 0.2
        with pytest.raises(PulseConnectionError):
            await do_wait_for_update(p, asyncio.Event())
        await p.async_logout()
    finally:
        try:
            await p._pulse_connection.async_quick_logout()
        except BaseException:
            pass


@pytest.mark.asyncio
async def test_sync_check_disconnect(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    read_file: Callable[..., str],
    get_mocked_url: Callable[..., str],
):
    """Test the sync check disconnect scenario."""
    p, responses = adt_pulse_instance
    p.site.gateway.poll_interval = FAST_POLL_INTERVAL
    p._pulse_connection_status.get_backoff().initial_backoff_interval = (
        FAST_BACKOFF_INTERVAL
    )
    p._pulse_connection_status.get_backoff()._max_backoff_interval = 0.2
    add_logout(responses, get_mocked_url, read_file)
    pattern = make_sync_check_pattern(get_mocked_url)
    responses.get(pattern, body=DEFAULT_SYNC_CHECK, content_type="text/html")
    responses.get(get_mocked_url(ADT_ORB_URI), body=read_file("orb.html"), repeat=True)
    while p._pulse_connection_status.get_backoff().get_current_backoff_interval() < 0.2:
        with pytest.raises(PulseServerConnectionError):
            await p.async_wait_for_update()
    # check recovery
    responses.get(pattern, body="1-0-0", content_type="text/html")
    responses.get(
        pattern, body=DEFAULT_SYNC_CHECK, content_type="text/html", repeat=True
    )
    await p.async_wait_for_update()
    await p.async_logout()


@pytest.mark.asyncio
async def test_sync_check_relogin(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
):
    """Test the sync check after relogin."""
    p, responses = adt_pulse_instance
    p.site.gateway.poll_interval = FAST_POLL_INTERVAL
    pa: PulseAuthenticationProperties = p._authentication_properties
    login_time = pa.last_login_time
    # fail redirect
    add_signin(LoginType.NOT_SIGNED_IN, responses, get_mocked_url, read_file)
    # successful login afterward
    add_signin(LoginType.SUCCESS, responses, get_mocked_url, read_file)
    add_logout(responses, get_mocked_url, read_file)
    pattern = make_sync_check_pattern(get_mocked_url)
    for _ in range(3):
        responses.get(pattern, body=DEFAULT_SYNC_CHECK, content_type="text/html")
    responses.get(
        pattern,
        body="",
        content_type="text/html",
        status=307,
        headers={"Location": get_mocked_url(ADT_LOGIN_URI)},
    )
    # resume normal operation
    # signal update to stop wait for update
    responses.get(pattern, body="1-0-0", content_type="text/html")
    responses.get(
        pattern, body=DEFAULT_SYNC_CHECK, content_type="text/html", repeat=True
    )
    responses.get(get_mocked_url(ADT_ORB_URI), body=read_file("orb.html"), repeat=True)
    logins = count_requests(responses, "POST", ADT_LOGIN_URI)

    await asyncio.wait_for(p.async_wait_for_update(), 5)
    # one rejected login (retried), then the successful one
    assert count_requests(responses, "POST", ADT_LOGIN_URI) == logins + 2
    assert p._authentication_properties.last_login_time >= login_time
    assert p._pulse_connection_status.authenticated_flag.is_set()
    assert p._update_exception is None
    await p.async_logout()


async def run_keepalive(p: PyADTPulseAsync, mocker, iterations: int) -> asyncio.Task:
    """
    Run the keepalive loop body a set number of times without waiting.

    The keepalive sleep returns at once; after `iterations` loops it raises
    CancelledError, which ends the task the way a real cancel would.
    """
    await p._cancel_task(p._timeout_task)
    real_sleep = asyncio.sleep
    keepalive_delay = p.keepalive_interval * 60
    loops = 0

    async def fake_sleep(delay, *args, **kwargs):
        nonlocal loops
        if delay == keepalive_delay:
            loops += 1
            if loops > iterations:
                raise asyncio.CancelledError
            delay = 0
        return await real_sleep(delay, *args, **kwargs)

    mocker.patch("pyadtpulse.pyadtpulse_async.asyncio.sleep", new=fake_sleep)
    task = asyncio.create_task(p._keepalive_task(), name=KEEPALIVE_TASK_NAME)
    p._timeout_task = task
    # the task must end on its own instead of raising
    assert await asyncio.wait_for(task, 5) is None
    mocker.stopall()
    return task


@pytest.fixture
def keepalive_mocks(mocker):
    """Mock everything the keepalive loop calls."""
    return {
        "query": mocker.patch.object(
            PulseConnection,
            "async_query",
            new=AsyncMock(return_value=(200, "", URL(DEFAULT_API_HOST))),
        ),
        "async_set_device": mocker.patch.object(
            ADTPulseSite, "async_set_device", new=AsyncMock()
        ),
        "login_looped": mocker.patch.object(
            PyADTPulseAsync, "_login_looped", new=AsyncMock()
        ),
        "async_quick_logout": mocker.patch.object(
            PulseConnection, "async_quick_logout", new=AsyncMock()
        ),
        "logout": mocker.patch.object(PyADTPulseAsync, "async_logout", new=AsyncMock()),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ("retry_after", "backoff"))
async def test_keepalive_skips_while_backing_off(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    keepalive_mocks: dict[str, AsyncMock],
    mocker,
    reason: str,
):
    """The keepalive sends nothing while a Retry-After or backoff is pending."""
    p, _ = adt_pulse_instance
    if reason == "retry_after":
        p._pulse_connection_status.retry_after = time.time() + 600
    else:
        for _ in range(3):
            p._pulse_connection_status.get_backoff().increment_backoff()
    await run_keepalive(p, mocker, 2)
    keepalive_mocks["query"].assert_not_awaited()
    keepalive_mocks["login_looped"].assert_not_awaited()
    assert p._update_exception is None


@pytest.mark.asyncio
async def test_keepalive_skips_when_not_connected(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    keepalive_mocks: dict[str, AsyncMock],
    mocker,
):
    """The keepalive sends nothing while not connected."""
    p, _ = adt_pulse_instance
    p._pulse_connection_status.authenticated_flag.clear()
    await run_keepalive(p, mocker, 2)
    keepalive_mocks["query"].assert_not_awaited()
    keepalive_mocks["login_looped"].assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("next_update", (None, 0))
async def test_keepalive_resets_timeout_and_updates_gateway(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    keepalive_mocks: dict[str, AsyncMock],
    mocker,
    next_update: int | None,
):
    """The keepalive resets the cloud timeout and refreshes a due gateway."""
    p, _ = adt_pulse_instance
    # next_update is None when the gateway page has no next update time
    p.site.gateway.next_update = next_update
    await run_keepalive(p, mocker, 2)
    assert keepalive_mocks["query"].await_count == 2
    assert keepalive_mocks["query"].await_args.args == (ADT_TIMEOUT_URI, "POST")
    keepalive_mocks["async_set_device"].assert_awaited_with(ADT_GATEWAY_STRING)
    keepalive_mocks["login_looped"].assert_not_awaited()
    assert p._update_exception is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    (
        PulseServerConnectionError("down", PulseBackoff("test", 0.01)),
        PulseClientConnectionError("down", PulseBackoff("test", 0.01)),
        PulseServiceTemporarilyUnavailableError(PulseBackoff("test", 0.01)),
        PulseNotLoggedInError(),
        # an HTTP error status never gets here: async_query raises
        # PulseServerConnectionError for it, the "server" case
        (200, None, URL(DEFAULT_API_HOST)),
    ),
    ids=("server", "client", "unavailable", "not_logged_in", "empty"),
)
async def test_keepalive_reset_timeout_errors(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    keepalive_mocks: dict[str, AsyncMock],
    mocker,
    error: Exception | tuple,
):
    """A failed timeout reset skips the gateway update and keeps the loop going."""
    p, _ = adt_pulse_instance
    if isinstance(error, Exception):
        keepalive_mocks["query"].side_effect = error
    else:
        keepalive_mocks["query"].return_value = error
    await run_keepalive(p, mocker, 2)
    assert keepalive_mocks["query"].await_count == 2
    keepalive_mocks["async_set_device"].assert_not_awaited()
    assert p._update_exception is None


@pytest.mark.asyncio
@pytest.mark.parametrize("full", (False, True))
async def test_keepalive_relogin(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    keepalive_mocks: dict[str, AsyncMock],
    mocker,
    full: bool,
):
    """Past the relogin interval, the keepalive logs out and back in."""
    p, _ = adt_pulse_instance
    p._authentication_properties.last_login_time = 0
    if full:
        # make the full logout due on the first relogin
        mocker.patch("pyadtpulse.pyadtpulse_async.FULL_LOGOUT_INTERVAL", 0)
    await run_keepalive(p, mocker, 1)
    keepalive_mocks["login_looped"].assert_awaited_once()
    if full:
        keepalive_mocks["logout"].assert_awaited_once()
        keepalive_mocks["async_quick_logout"].assert_not_awaited()
    else:
        keepalive_mocks["async_quick_logout"].assert_awaited_once()
        keepalive_mocks["logout"].assert_not_awaited()
    # a relogin replaces the timeout reset in that loop
    keepalive_mocks["query"].assert_not_awaited()


@pytest.mark.asyncio
async def test_keepalive_relogin_disabled(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    keepalive_mocks: dict[str, AsyncMock],
    mocker,
):
    """A relogin interval of 0 disables relogin."""
    p, _ = adt_pulse_instance
    p.relogin_interval = 0
    p._authentication_properties.last_login_time = 0
    await run_keepalive(p, mocker, 2)
    keepalive_mocks["login_looped"].assert_not_awaited()
    assert keepalive_mocks["query"].await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("error", (PulseAuthenticationError, PulseMFARequiredError))
async def test_keepalive_reports_relogin_failure(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    keepalive_mocks: dict[str, AsyncMock],
    mocker,
    error: type[Exception],
):
    """A relogin the keepalive can't finish wakes the waiter with the error."""
    p, _ = adt_pulse_instance
    p._authentication_properties.last_login_time = 0
    keepalive_mocks["login_looped"].side_effect = error()
    await run_keepalive(p, mocker, 5)
    assert isinstance(p._update_exception, error)
    assert p._pulse_properties.updates_exist.is_set()
    with pytest.raises(error):
        await p.async_wait_for_update()


@pytest.mark.asyncio
async def test_keepalive_unexpected_error(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    keepalive_mocks: dict[str, AsyncMock],
    mocker,
):
    """An unexpected keepalive error is reported once and doesn't wedge the client."""
    p, _ = adt_pulse_instance
    keepalive_mocks["query"].side_effect = RuntimeError("boom")
    await run_keepalive(p, mocker, 5)
    assert keepalive_mocks["query"].await_count == 1
    with pytest.raises(RuntimeError, match="boom"):
        await p.async_wait_for_update()
    # reported once; then the dead task is cleared, so the caller must log in
    with pytest.raises(PulseNotLoggedInError):
        await p.async_wait_for_update()
    assert p._timeout_task is None


@pytest.mark.asyncio
async def test_sync_check_unexpected_error(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
    mocker,
):
    """An unexpected sync check error wakes the waiter, then the task restarts."""
    p, responses = adt_pulse_instance
    query = mocker.patch.object(
        PulseConnection, "async_query", new=AsyncMock(side_effect=RuntimeError("boom"))
    )
    with pytest.raises(RuntimeError, match="boom"):
        await asyncio.wait_for(p.async_wait_for_update(), 5)
    query.assert_awaited_once()
    dead_task = p._sync_task
    assert dead_task is not None
    assert dead_task.done()
    mocker.stopall()
    pattern = make_sync_check_pattern(get_mocked_url)
    responses.get(pattern, body="1-0-0", content_type="text/html")
    responses.get(
        pattern, body=DEFAULT_SYNC_CHECK, content_type="text/html", repeat=True
    )
    responses.get(get_mocked_url(ADT_ORB_URI), body=read_file("orb.html"), repeat=True)
    await asyncio.wait_for(p.async_wait_for_update(), 5)
    assert p._sync_task is not None
    assert p._sync_task is not dead_task
    await p.async_logout()


@pytest.mark.asyncio
async def test_clean_done_tasks_clears_failed_tasks(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
):
    """A task that died with an exception is cleared instead of re-raised."""
    p, _ = adt_pulse_instance

    async def boom() -> None:
        raise RuntimeError("boom")

    await p._cancel_task(p._timeout_task)
    for attr in ("_sync_task", "_timeout_task"):
        task = asyncio.create_task(boom())
        await asyncio.wait([task])
        setattr(p, attr, task)
    await p._clean_done_tasks()
    assert p._sync_task is None
    assert p._timeout_task is None
    # same through _cancel_task, which async_logout uses
    task = asyncio.create_task(boom())
    await asyncio.wait([task])
    p._timeout_task = task
    await p._cancel_task(task)
    assert p._timeout_task is None


@pytest.mark.asyncio
async def test_wait_for_update_consumes_pending_exception(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    get_mocked_url: Callable[..., str],
):
    """A pending error is raised once; the next call waits for an update."""
    p, responses = adt_pulse_instance
    responses.get(
        make_sync_check_pattern(get_mocked_url),
        body=DEFAULT_SYNC_CHECK,
        content_type="text/html",
        repeat=True,
    )
    p._set_update_exception(
        PulseServerConnectionError("down", PulseBackoff("test", 0.01))
    )
    with pytest.raises(PulseServerConnectionError):
        await p.async_wait_for_update()
    assert p._update_exception is None
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(p.async_wait_for_update(), 0.2)
    await p.async_logout()


@pytest.mark.asyncio
async def test_logout_during_login_stops_tasks(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    get_mocked_url: Callable[..., str],
):
    """async_logout stops the tasks even while a login is in progress."""
    p, responses = adt_pulse_instance
    responses.get(
        make_sync_check_pattern(get_mocked_url),
        body=DEFAULT_SYNC_CHECK,
        content_type="text/html",
        repeat=True,
    )
    waiter = asyncio.create_task(p.async_wait_for_update())
    await asyncio.sleep(0.01)
    sync_task, timeout_task = p._sync_task, p._timeout_task
    assert sync_task is not None
    assert timeout_task is not None
    p._pulse_connection.login_in_progress = True
    try:
        await p.async_logout()
    finally:
        p._pulse_connection.login_in_progress = False
    assert sync_task.done()
    assert timeout_task.done()
    assert p._sync_task is None
    assert p._timeout_task is None
    with pytest.raises(PulseNotLoggedInError):
        await asyncio.wait_for(waiter, 1)


@pytest.mark.asyncio
async def test_login_looped_retries(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    mocker,
):
    """_login_looped retries transient errors, waiting out Retry-After/lockout."""
    p, _ = adt_pulse_instance
    delay = 0.1
    login = mocker.patch.object(
        PyADTPulseAsync,
        "async_login",
        new=AsyncMock(
            side_effect=[
                PulseServerConnectionError("down", PulseBackoff("test", 0.01)),
                PulseClientConnectionError("down", PulseBackoff("test", 0.01)),
                PulseServiceTemporarilyUnavailableError(
                    PulseBackoff("test", 0.01), time.time() + delay
                ),
                PulseAccountLockedError(
                    PulseBackoff("test", 0.01), time.time() + delay
                ),
                PulseNotLoggedInError(),
                None,
            ]
        ),
    )
    login_backoff = p._pulse_connection.login_backoff.backoff_count
    start = time.monotonic()
    await asyncio.wait_for(p._login_looped("test"), 5)
    assert login.await_count == 6
    # the retry-time errors were waited out instead of retried at once
    assert time.monotonic() - start >= delay * 0.9
    # PulseNotLoggedInError bumps the login backoff, which the next login waits on
    assert p._pulse_connection.login_backoff.backoff_count == login_backoff + 1
    # the transient errors are reported to async_wait_for_update
    assert p._update_exception is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("error", (PulseAuthenticationError, PulseMFARequiredError))
async def test_login_looped_gives_up(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    mocker,
    error: type[Exception],
):
    """_login_looped raises errors that a retry can't fix."""
    p, _ = adt_pulse_instance
    login = mocker.patch.object(
        PyADTPulseAsync, "async_login", new=AsyncMock(side_effect=error())
    )
    with pytest.raises(error):
        await asyncio.wait_for(p._login_looped("test"), 5)
    login.assert_awaited_once()


@pytest.mark.asyncio
async def test_initialize_sites_site_id(read_file: Callable[..., str], mocker):
    """The site id stops at the first & of the sign-out link."""
    page = read_file("summary.html").replace(
        "networkid=160301za524548&partner=adt",
        "networkid=160301za524548&partner=adt&extra=1",
    )
    mocker.patch.object(
        ADTPulseSite, "async_fetch_devices", new=AsyncMock(return_value=True)
    )
    p = PyADTPulseAsync("testuser@example.com", "testpassword", "testfingerprint")
    await p._initialize_sites(html.fromstring(page))
    assert p.site.id == "160301za524548"


@pytest.mark.asyncio
async def test_login_gateway_offline(
    mocked_server_responses: aioresponses,
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
    extract_ids_from_data_directory: list[str],
    mocker,
):
    """
    Logging in while the gateway is offline raises PulseGatewayOfflineError.

    No site is kept and no task starts, so a later login (gateway back
    online) sets the client up from scratch.
    """
    p = PyADTPulseAsync("testuser@example.com", "testpassword", "testfingerprint")
    summary_page = "summary_gateway_offline.html"

    async def login_query() -> html.HtmlElement:
        # the summary page Pulse serves after signing in
        p._pulse_connection._login_succeeded()
        return html.fromstring(read_file(summary_page))

    mocker.patch.object(
        PulseConnection, "async_do_login_query", new=AsyncMock(side_effect=login_query)
    )
    with pytest.raises(PulseGatewayOfflineError):
        await p.async_login()
    assert p._site is None
    assert p._timeout_task is None
    assert p._sync_task is None
    with pytest.raises(PulseNotLoggedInError):
        await p.async_wait_for_update()

    summary_page = "summary.html"
    # the first login used up the device pages
    for device_id in extract_ids_from_data_directory:
        mocked_server_responses.get(
            f"{get_mocked_url(ADT_DEVICE_URI)}?id={device_id}",
            body=read_file(f"device_{device_id}.html"),
            content_type="text/html",
        )
    await p.async_login()
    assert p.site.name == "Robert Lippmann"
    assert p.site.gateway.is_online
    assert p._timeout_task is not None
    # logout redirects to the sign-in page
    add_custom_response(
        mocked_server_responses,
        read_file,
        get_mocked_url(ADT_LOGIN_URI),
        file_name=LoginType.SUCCESS.value,
    )
    await p.async_logout()


@pytest.mark.asyncio
async def test_wait_for_update_returns_pulse_update(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
):
    """async_wait_for_update returns a PulseUpdate that also unpacks like a tuple."""
    p, _ = adt_pulse_instance
    # stand in for the sync check task: report zone 1 changed, then idle
    idle = asyncio.Event()

    async def fake_sync_check() -> None:
        p._updated_zones = {1}
        p._pulse_properties.updates_exist.set()
        await idle.wait()

    p._sync_task = asyncio.create_task(fake_sync_check())
    try:
        update = await asyncio.wait_for(p.async_wait_for_update(), 5)
    finally:
        idle.set()
        await p._sync_task
        p._sync_task = None
    assert isinstance(update, PulseUpdate)
    assert update.alarm_changed is False
    assert update.updated_zones == {1}
    alarm_changed, zones = update
    assert (alarm_changed, zones) == (False, {1})


def alarm_page(
    read_file: Callable[..., str], sensors: str, page: str = "orb.html"
) -> html.HtmlElement:
    """Return a saved disarmed page with another text beside the status."""
    tree = html.fromstring(read_file(page))
    tree.find(".//span[@id='spanOrbSensorStatusText']").text = sensors
    return tree


@pytest.fixture
def next_update(mocker):
    """Return a function that gives a client an orb and returns the PulseUpdate.

    With waiting=False the orb is read before async_wait_for_update() is
    called, as when the caller was still busy with the previous update.
    """

    async def _next_update(
        p: PyADTPulseAsync, orb: html.HtmlElement, waiting: bool = True
    ) -> PulseUpdate:
        mocker.patch.object(
            PulseConnection, "async_query_orb", new=AsyncMock(return_value=orb)
        )
        # stand in for the sync check task, which calls async_update()
        idle = asyncio.Event()
        p._sync_task = asyncio.create_task(idle.wait())
        try:
            if not waiting:
                await p.async_update()
                p._set_update_exception(None)
            wait = asyncio.create_task(p.async_wait_for_update())
            await asyncio.sleep(0.01)
            if waiting:
                assert not wait.done()
                await p.async_update()
                p._set_update_exception(None)
            return await asyncio.wait_for(wait, 5)
        finally:
            idle.set()
            await p._sync_task
            p._sync_task = None

    return _next_update


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting", [True, False])
async def test_wait_for_update_reports_alarm_text(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    next_update,
    read_file: Callable[..., str],
    waiting: bool,
):
    """A new alarm text sets alarm_changed once, though the status is the same."""
    p, _ = adt_pulse_instance
    seen = []
    for sensors in (
        "All Quiet.",
        "FIRE ALARM.",
        "FIRE ALARM.",
        "Uncleared Alarm.",
        "All Quiet.",
    ):
        update = await next_update(p, alarm_page(read_file, sensors), waiting)
        panel = p.site.alarm_control_panel
        assert panel.is_disarmed
        seen.append((panel.alarm_text, update.alarm_changed))
    assert seen == [
        (None, False),
        ("FIRE ALARM", True),
        ("FIRE ALARM", False),
        ("Uncleared Alarm", True),
        (None, True),
    ]


@pytest.mark.asyncio
async def test_wait_for_update_reports_alarm_text_after_error(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    next_update,
    read_file: Callable[..., str],
):
    """An alarm that an error kept from being reported is in the next update."""
    p, _ = adt_pulse_instance
    p.site.alarm_control_panel.update_alarm_from_etree(
        alarm_page(read_file, "FIRE ALARM.")
    )
    p._set_update_exception(PulseGatewayOfflineError(p.site.gateway.backoff))
    with pytest.raises(PulseGatewayOfflineError):
        await p.async_wait_for_update()
    update = await next_update(p, alarm_page(read_file, "FIRE ALARM."))
    assert update.alarm_changed is True


@pytest.mark.asyncio
async def test_alarm_text_at_login_is_not_a_change(
    mocker,
    mocked_server_responses: aioresponses,
    next_update,
    read_file: Callable[..., str],
):
    """An alarm already showing at login isn't reported, but its end is."""
    p = PyADTPulseAsync("testuser@example.com", "testpassword", "testfingerprint")

    async def login_query() -> html.HtmlElement:
        p._pulse_connection._login_succeeded()
        return alarm_page(read_file, "FIRE ALARM.", "summary.html")

    mocker.patch.object(
        PulseConnection, "async_do_login_query", new=AsyncMock(side_effect=login_query)
    )
    await p.async_login()
    try:
        assert p.site.alarm_control_panel.alarm_text == "FIRE ALARM"
        update = await next_update(p, alarm_page(read_file, "FIRE ALARM."))
        assert update.alarm_changed is False
        update = await next_update(p, alarm_page(read_file, "All Quiet."), False)
        assert update.alarm_changed is True
    finally:
        await p._cancel_task(p._timeout_task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("signin", "error"),
    ((LoginType.SUCCESS, None), (LoginType.FAIL, PulseAuthenticationError)),
    ids=("success", "failure"),
)
async def test_concurrent_login_waits_for_the_running_one(
    mocked_server_responses: aioresponses,
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
    mocker,
    signin: LoginType,
    error: type[Exception] | None,
):
    """A second async_login waits for the first and ends as it does.

    It sends no login of its own: Pulse allows one session per account, so a
    second login would sign the first one out.
    """
    p = PyADTPulseAsync("testuser@example.com", "testpassword", "testfingerprint")
    add_signin(signin, mocked_server_responses, get_mocked_url, read_file)
    entered = asyncio.Event()
    release = asyncio.Event()
    real_fetch_version = PulseConnection.async_fetch_version

    async def slow_fetch_version(self) -> None:
        entered.set()
        await release.wait()
        await real_fetch_version(self)

    mocker.patch.object(PulseConnection, "async_fetch_version", slow_fetch_version)
    first = asyncio.create_task(p.async_login())
    await entered.wait()
    second = asyncio.create_task(p.async_login())
    await asyncio.sleep(0)
    assert not second.done()
    release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    if error is None:
        assert results == [None, None]
        assert p._timeout_task is not None
    else:
        assert [type(r) for r in results] == [error, error]
    assert count_requests(mocked_server_responses, "POST", ADT_LOGIN_URI) == 1
    add_logout(mocked_server_responses, get_mocked_url, read_file)
    await p.async_logout()


@pytest.mark.asyncio
async def test_login_fails_when_device_list_is_unusable(
    mocked_server_responses: aioresponses,
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
    mocker,
):
    """An empty system page fails the login instead of leaving it with no zones."""
    p = PyADTPulseAsync("testuser@example.com", "testpassword", "testfingerprint")
    add_signin(LoginType.SUCCESS, mocked_server_responses, get_mocked_url, read_file)
    real_query = PulseConnection.async_query

    async def empty_system_page(self, uri, *args, **kwargs):
        if uri == ADT_SYSTEM_URI:
            return 200, "", URL(get_mocked_url(ADT_SYSTEM_URI))
        return await real_query(self, uri, *args, **kwargs)

    mocker.patch.object(PulseConnection, "async_query", empty_system_page)
    with pytest.raises(PulseResponseError, match="empty response"):
        await p.async_login()
    assert p._timeout_task is None
    with pytest.raises(RuntimeError):
        _ = p.site
    await p._pulse_connection_properties.async_clear_session()


@pytest.mark.asyncio
async def test_async_update_raises_on_empty_orb(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    get_mocked_url: Callable[..., str],
    read_file: Callable[..., str],
):
    """An empty orb page raises PulseResponseError instead of returning False."""
    p, responses = adt_pulse_instance
    responses.get(get_mocked_url(ADT_ORB_URI), body="", content_type="text/html")
    with pytest.raises(PulseResponseError, match="empty response"):
        await p.async_update()
    add_logout(responses, get_mocked_url, read_file)
    await p.async_logout()


@pytest.mark.asyncio
async def test_keepalive_survives_unusable_gateway_page(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    keepalive_mocks: dict[str, AsyncMock],
    mocker,
):
    """An unusable gateway page skips that refresh and keeps the loop going."""
    p, _ = adt_pulse_instance
    p.site.gateway.next_update = 0
    keepalive_mocks["async_set_device"].side_effect = PulseResponseError("empty")
    await run_keepalive(p, mocker, 2)
    assert keepalive_mocks["async_set_device"].await_count == 2
    keepalive_mocks["login_looped"].assert_not_awaited()


@pytest.mark.asyncio
async def test_login_looped_retries_unusable_response(
    adt_pulse_instance: tuple[PyADTPulseAsync, Any],
    mocker,
):
    """A relogin whose site setup gets an unusable page tries again."""
    p, _ = adt_pulse_instance
    login = mocker.patch.object(
        PyADTPulseAsync,
        "async_login",
        new=AsyncMock(side_effect=[PulseResponseError("empty"), None]),
    )
    await asyncio.wait_for(p._login_looped("test"), 5)
    assert login.await_count == 2
