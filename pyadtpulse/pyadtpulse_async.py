"""ADT Pulse Async API."""

import re
import time
import asyncio
import logging
from random import randint
from typing import NamedTuple

from lxml import html
from yarl import URL
from typeguard import typechecked

from .site import ADTPulseSite
from .const import (
    ADT_TIMEOUT_URI,
    DEFAULT_API_HOST,
    ADT_GATEWAY_STRING,
    ADT_SYNC_CHECK_URI,
    ADT_DEFAULT_HTTP_USER_AGENT,
    ADT_DEFAULT_RELOGIN_INTERVAL,
    ADT_DEFAULT_KEEPALIVE_INTERVAL,
)
from .exceptions import (
    PulseResponseError,
    PulseMFARequiredError,
    PulseNotLoggedInError,
    PulseAccountLockedError,
    PulseExceptionWithRetry,
    PulseAuthenticationError,
    PulseGatewayOfflineError,
    PulseClientConnectionError,
    PulseServerConnectionError,
    PulseServiceTemporarilyUnavailableError,
)
from .alarm_panel import ADT_ALARM_UNKNOWN
from .pulse_connection import PulseConnection
from .pyadtpulse_properties import PyADTPulseProperties
from .pulse_connection_status import PulseConnectionStatus
from .pulse_connection_properties import PulseConnectionProperties
from .pulse_authentication_properties import PulseAuthenticationProperties

LOG = logging.getLogger(__name__)
SYNC_CHECK_TASK_NAME = "ADT Pulse Sync Check Task"
KEEPALIVE_TASK_NAME = "ADT Pulse Keepalive Task"
# backoff time before warning in async_wait_for_update()
WARN_TRANSIENT_FAILURE_THRESHOLD = 2
FULL_LOGOUT_INTERVAL = 6 * 60 * 60


class PulseUpdate(NamedTuple):
    """What changed, as returned by PyADTPulseAsync.async_wait_for_update()."""

    alarm_changed: bool
    """True if the alarm panel's status or alarm text changed."""
    updated_zones: set[int]
    """Ids of the zones whose state or status changed."""


class PyADTPulseAsync:
    """ADT Pulse Async API."""

    __slots__ = (
        "_authentication_properties",
        "_detailed_debug_logging",
        "_login_future",
        "_pulse_connection",
        "_pulse_connection_properties",
        "_pulse_connection_status",
        "_pulse_properties",
        "_reported_alarm_text",
        "_site",
        "_sync_check_exception",
        "_sync_check_sleeping",
        "_sync_task",
        "_timeout_task",
        "_updated_zones",
    )

    @typechecked
    def __init__(
        self,
        username: str,
        password: str,
        fingerprint: str,
        service_host: str = DEFAULT_API_HOST,
        user_agent=ADT_DEFAULT_HTTP_USER_AGENT["User-Agent"],
        keepalive_interval: int = ADT_DEFAULT_KEEPALIVE_INTERVAL,
        relogin_interval: int = ADT_DEFAULT_RELOGIN_INTERVAL,
        detailed_debug_logging: bool = False,
    ) -> None:
        """
        Create a PyADTPulse object.

        Args:
            username (str): Username.
            password (str): Password.
            fingerprint (str): 2FA fingerprint.
            service_host (str, optional): host prefix to use
                         i.e. https://portal.adtpulse.com or
                              https://portal-ca.adtpulse.com
            user_agent (str, optional): User Agent.
                         Defaults to ADT_DEFAULT_HTTP_HEADERS["User-Agent"].
            keepalive_interval (int, optional): number of minutes between
                        keepalive checks, defaults to ADT_DEFAULT_KEEPALIVE_INTERVAL,
                        maxiumum is ADT_MAX_KEEPALIVE_INTERVAL
            relogin_interval (int, optional): number of minutes between relogin checks
                        defaults to ADT_DEFAULT_RELOGIN_INTERVAL,
                        minimum is ADT_MIN_RELOGIN_INTERVAL, 0 disables relogin
            detailed_debug_logging (bool, optional): enable detailed debug logging

        """
        self._pulse_connection_properties = PulseConnectionProperties(
            service_host, user_agent, detailed_debug_logging
        )
        self._authentication_properties = PulseAuthenticationProperties(
            username=username,
            password=password,
            fingerprint=fingerprint,
        )
        self._pulse_connection_status = PulseConnectionStatus(
            detailed_debug_logging=detailed_debug_logging
        )
        self._pulse_properties = PyADTPulseProperties(
            keepalive_interval=keepalive_interval,
            relogin_interval=relogin_interval,
        )
        self._pulse_connection = PulseConnection(
            self._pulse_connection_status,
            self._pulse_connection_properties,
            self._authentication_properties,
        )
        self._sync_task: asyncio.Task | None = None
        self._timeout_task: asyncio.Task | None = None
        self._site: ADTPulseSite | None = None
        self._detailed_debug_logging = detailed_debug_logging
        pc_backoff = self._pulse_connection.get_login_backoff()
        self._sync_check_exception: Exception | None = PulseNotLoggedInError()
        pc_backoff.reset_backoff()
        self._sync_check_sleeping = asyncio.Event()
        self._updated_zones: set[int] = set()
        # the alarm text the caller last heard of, from the login or an update
        self._reported_alarm_text: str | None = None
        # the login async_login is running, for a second caller to wait on
        self._login_future: asyncio.Future[None] | None = None

    def __repr__(self) -> str:
        """Object representation."""
        return (
            f"<{self.__class__.__name__}: {self._authentication_properties.username}>"
        )

    async def _update_site(self, tree: html.HtmlElement) -> None:
        start_time = 0.0
        if self._pulse_connection.detailed_debug_logging:
            start_time = time.time()
        if self._site is None:
            await self._initialize_sites(tree)
            if self._site is None:
                raise RuntimeError("pyadtpulse could not retrieve site")
        self._site.alarm_control_panel.update_alarm_from_etree(tree)
        updated_zones = self._site.update_zone_from_etree(tree)
        updated_zones |= await self._site.async_update_zone_activity()
        self._updated_zones.update(updated_zones)
        if self._pulse_connection.detailed_debug_logging:
            LOG.debug(
                "Updated site %s in %s seconds",
                self._site.id,
                time.time() - start_time,
            )

    async def _initialize_sites(self, tree: html.HtmlElement) -> None:
        """
        Initialize the sites in the ADT Pulse account.

        Args:
            tree: html.HtmlElement: the parsed response tree
        Raises:
            PulseGatewayOfflineError: if the gateway is offline

        """
        # typically, ADT Pulse accounts have only a single site (premise/location)
        single_premise = tree.find(
            path=".//span[@id='p_singlePremise']",
            namespaces=None,
        )
        if single_premise is not None and single_premise.text:
            site_name = single_premise.text
            start_time = 0.0
            if self._pulse_connection.detailed_debug_logging:
                start_time = time.time()
            temp = tree.find(
                path=".//a[@class='p_signoutlink']",
                namespaces=None,
            )
            signout_link = None
            if temp is not None:
                signout_link = str(temp.get("href"))
            if signout_link:
                m = re.search("networkid=([^&]+)&", signout_link)
                if m and m.group(1):
                    site_id = m.group(1)
                    LOG.debug("Discovered site id %s: %s", site_id, site_name)
                    new_site = ADTPulseSite(self._pulse_connection, site_id, site_name)

                    # fetch zones first, so that we can have the status
                    # updated with _update_alarm_status
                    await new_site.async_fetch_devices(None)
                    new_site.alarm_control_panel.update_alarm_from_etree(tree)
                    if new_site.alarm_control_panel.status == ADT_ALARM_UNKNOWN:
                        new_site.gateway.is_online = False
                    new_site.update_zone_from_etree(tree)
                    self._site = new_site
                    if self._pulse_connection.detailed_debug_logging:
                        LOG.debug(
                            "Initialized site %s in %s seconds",
                            self._site.id,
                            time.time() - start_time,
                        )
                    return
            else:
                LOG.warning(
                    "Couldn't find site id for %s in %s", site_name, signout_link
                )
        else:
            LOG.error("ADT Pulse accounts with MULTIPLE sites not supported!!!")

    # ...and current network id from:
    # <a id="p_signout1" class="p_signoutlink"
    # href="/myhome/16.0.0-131/access/signout.jsp?networkid=150616za043597&partner=adt"
    # onclick="return flagSignOutInProcess();">
    #
    # ... or perhaps better, just extract all from /system/settings.jsp

    def _get_task_name(self, task: asyncio.Task | None, default_name: str) -> str:
        """
        Get the name of a task.

        Args:
            task: asyncio.Task: The task object.
            default_name: str: The default name to use if the task is None.

        Returns:
            str: The name of the task if it is not None, otherwise the default name
            with a suffix indicating a possible internal error.

        """
        if task is not None:
            return task.get_name()
        return f"{default_name} - possible internal error"

    def _get_sync_task_name(self) -> str:
        return self._get_task_name(self._sync_task, SYNC_CHECK_TASK_NAME)

    def _get_timeout_task_name(self) -> str:
        return self._get_task_name(self._timeout_task, KEEPALIVE_TASK_NAME)

    def _set_update_exception(self, e: Exception | None) -> None:
        self._update_exception = e
        self._pulse_properties.updates_exist.set()

    async def _keepalive_task(self) -> None:  # noqa: PLR0912, PLR0915
        """
        Async keepalive task.

        Asynchronous function that runs a keepalive task to maintain the connection
        with the ADT Pulse cloud.

        """

        async def reset_pulse_cloud_timeout() -> tuple[int, str | None, URL | None]:
            return await self._pulse_connection.async_query(ADT_TIMEOUT_URI, "POST")

        async def update_gateway_device_if_needed() -> None:
            # next_update is None when Pulse doesn't report a next update time
            next_update = self.site.gateway.next_update
            if next_update is None or next_update < time.time():
                await self.site.async_set_device(ADT_GATEWAY_STRING)

        # randint only adds jitter to the relogin and logout times, so it
        # doesn't need a cryptographic generator (hence the noqa: S311).
        def should_relogin(relogin_interval: int) -> bool:
            return (
                relogin_interval != 0
                and time.time() - self._authentication_properties.last_login_time
                > randint(int(0.75 * relogin_interval), relogin_interval)  # noqa: S311
            )

        next_full_logout_time = time.time() + randint(  # noqa: S311
            int(0.75 * FULL_LOGOUT_INTERVAL), FULL_LOGOUT_INTERVAL
        )
        response: str | None
        task_name: str = self._get_task_name(self._timeout_task, KEEPALIVE_TASK_NAME)
        LOG.debug("creating %s", task_name)

        while True:
            relogin_interval = self._pulse_properties.relogin_interval * 60
            try:
                await asyncio.sleep(self._pulse_properties.keepalive_interval * 60)
                if (
                    self._pulse_connection_status.retry_after > time.time()
                    or self._pulse_connection_status.get_backoff().backoff_count
                    > WARN_TRANSIENT_FAILURE_THRESHOLD
                ):
                    LOG.debug(
                        "%s: Skipping actions because query will backoff", task_name
                    )
                    continue
                if not self._pulse_connection.is_connected:
                    LOG.debug("%s: Skipping relogin because not connected", task_name)
                    continue
                if should_relogin(relogin_interval):
                    msg = "quick"
                    if time.time() > next_full_logout_time:
                        msg = "full"
                    if self._sync_task:
                        if self._detailed_debug_logging:
                            LOG.debug(
                                "%s: waiting for sync check task to sleep",
                                task_name,
                            )
                        await self._sync_check_sleeping.wait()
                    if msg == "full":
                        next_full_logout_time = time.time() + randint(  # noqa: S311
                            int(0.75 * FULL_LOGOUT_INTERVAL), FULL_LOGOUT_INTERVAL
                        )
                        await self.async_logout()
                    else:
                        await self._pulse_connection.async_quick_logout()
                    LOG.debug("%s: performing %s logout", task_name, msg)
                    try:
                        await self._login_looped(task_name)
                    except (PulseAuthenticationError, PulseMFARequiredError) as ex:
                        LOG.error("%s task exiting due to %s", task_name, ex)
                        # wake async_wait_for_update so the caller can reauthenticate
                        self._set_update_exception(ex)
                        return
                    continue
                LOG.debug("Resetting timeout")
                try:
                    _, response, _ = await reset_pulse_cloud_timeout()
                    if response is None:
                        continue
                    await update_gateway_device_if_needed()
                except (
                    PulseResponseError,
                    PulseServiceTemporarilyUnavailableError,
                    PulseClientConnectionError,
                    PulseServerConnectionError,
                    PulseNotLoggedInError,
                ) as ex:
                    LOG.debug(
                        "Could not reset ADT Pulse cloud timeout due to %s, skipping",
                        ex,
                    )
                    continue

            except asyncio.CancelledError:
                LOG.debug("%s cancelled", task_name)
                return
            except Exception as ex:
                # Never let the task die silently: a dead task would leave
                # async_wait_for_update() blocked forever.
                LOG.exception("%s exiting due to unexpected error", task_name)
                self._set_update_exception(ex)
                return

    @staticmethod
    def _log_task_result(task: asyncio.Task) -> None:
        """Retrieve a finished task's result so a failure is logged, not raised."""
        if task.cancelled():
            return
        ex = task.exception()
        if ex is not None:
            LOG.error("%s ended with an unexpected error", task.get_name(), exc_info=ex)

    async def _clean_done_tasks(self) -> None:
        """
        Forget finished tasks.

        A task that ended with an exception is still cleared (and the
        exception logged), so it can be restarted instead of re-raising
        on every call.
        """
        if self._sync_task is not None and self._sync_task.done():
            task = self._sync_task
            self._sync_task = None
            self._log_task_result(task)
        if self._timeout_task is not None and self._timeout_task.done():
            task = self._timeout_task
            self._timeout_task = None
            self._log_task_result(task)

    async def _cancel_task(self, task: asyncio.Task | None) -> None:
        """
        Cancel a given asyncio task.

        Args:
            task (asyncio.Task | None): The task to be cancelled.

        """
        await self._clean_done_tasks()
        if task is None or task.done():
            # a finished task was already cleared by _clean_done_tasks
            return
        task_name = task.get_name()
        LOG.debug("cancelling %s", task_name)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            LOG.exception("%s raised while being cancelled", task_name)
        if task == self._sync_task:
            self._sync_task = None
        else:
            self._timeout_task = None
        LOG.debug("%s successfully cancelled", task_name)

    async def _login_looped(self, task_name: str) -> None:
        """
        Log in and loop until successful.

        Args:
            task_name: str: name of the task.

        Returns:
            None

        Raises:
            PulseAuthenticationError: if the credentials are rejected
            PulseMFARequiredError: if Pulse asks for a verification code

        """
        count = 0
        log_level = logging.DEBUG

        while True:
            count += 1
            if count > 5:
                log_level = logging.WARNING
            LOG.log(log_level, "%s performming loop login", task_name)
            try:
                await self.async_login()
            except (
                PulseClientConnectionError,
                PulseServerConnectionError,
                PulseServiceTemporarilyUnavailableError,
                PulseAccountLockedError,
            ) as ex:
                LOG.log(
                    log_level,
                    "loop login in task %s received exception %s, retrying",
                    task_name,
                    ex,
                )
                if (
                    log_level == logging.WARNING and self._sync_check_exception is None
                ) or self._sync_check_exception != ex:
                    self._set_update_exception(ex)
                if isinstance(ex, PulseExceptionWithRetry):
                    # async_login raises these at once until the retry time
                    # passes, so wait for it instead of spinning
                    await ex.backoff.async_wait_for_backoff()
                continue
            except (PulseNotLoggedInError, PulseResponseError) as ex:
                # PulseResponseError: signed in, but a page read while setting
                # up the site (such as the device list) came back unusable
                LOG.log(
                    log_level,
                    "loop login in task %s received exception %s, retrying",
                    task_name,
                    ex,
                )
                # async_do_login_query waits on the login backoff
                self._pulse_connection.login_backoff.increment_backoff()
                continue
            # success, return
            return

    async def _sync_check_task(self) -> None:  # noqa: PLR0912, PLR0915
        """Asynchronous function that performs a synchronization check task."""

        async def perform_sync_check_query():
            return await self._pulse_connection.async_query(
                ADT_SYNC_CHECK_URI,
                extra_headers={"Sec-Fetch-Mode": "iframe"},
                extra_params={"ts": str(int(time.time() * 1000))},
            )

        task_name = self._get_sync_task_name()
        LOG.debug("creating %s", task_name)

        response_text: str | None = None
        code: int = 200
        have_updates = False
        url: URL | None = None

        def check_sync_check_response() -> bool:
            """
            Validate the sync check response received from the ADT Pulse site.

            Returns:
                bool: True if the sync check response indicates updates, False otherwise

            Raises:
                PulseAccountLockedError
                    if the account is locked and no retry time is available.
                PulseAuthenticationError
                    if the ADT Pulse site returns an authentication error.
                PulseMFAError
                    if the ADT Pulse site returns an MFA error.
                PulseNotLoggedInError
                    if the ADT Pulse site returns a not logged in error.

            """
            if response_text is None:
                LOG.warning("Internal Error: response_text is None")
                return False
            pattern = r"\d+[-]\d+[-]\d+"
            if not re.match(pattern, response_text):
                warning_msg = "Unexpected sync check format"
                try:
                    self._pulse_connection.check_login_errors(
                        (code, response_text, url)
                    )
                except Exception as ex:
                    warning_msg += f": {ex}"
                    raise
                else:
                    warning_msg += ": skipping"
                finally:
                    LOG.warning(warning_msg)
                return False
            split_text = response_text.split("-")
            if int(split_text[0]) > 9 or int(split_text[1]) > 9:
                return False
            return True

        async def handle_no_updates_exist() -> None:
            if have_updates:
                try:
                    await self.async_update()
                except (
                    PulseResponseError,
                    PulseClientConnectionError,
                    PulseServerConnectionError,
                    PulseServiceTemporarilyUnavailableError,
                    PulseGatewayOfflineError,
                ) as e:
                    LOG.debug("Pulse update failed in task %s due to %s", task_name, e)
                    self._set_update_exception(e)
                    return
                except PulseNotLoggedInError:
                    LOG.info(
                        "Pulse update failed in task %s due to not logged in, relogging in...",  # noqa: E501
                        task_name,
                    )
                    await self._pulse_connection.async_quick_logout()
                    await self._login_looped(task_name)
                    return
                self._set_update_exception(None)
            else:
                additional_msg = ""
                if not self.site.gateway.is_online:
                    # bump backoff and resignal since offline and nothing updated
                    self._set_update_exception(
                        PulseGatewayOfflineError(self.site.gateway.backoff)
                    )
                    additional_msg = ", gateway offline so backoff incremented"
                if self._detailed_debug_logging:
                    LOG.debug(
                        "Sync token %s indicates no remote updates to process %s ",
                        response_text,
                        additional_msg,
                    )

        async def shutdown_task(ex: Exception):
            await self._pulse_connection.async_quick_logout()
            await self._cancel_task(self._timeout_task)
            self._set_update_exception(ex)

        while True:
            try:
                self._sync_check_sleeping.set()
                if not have_updates and not self.site.gateway.is_online:
                    # gateway going back online will trigger a sync check of 1-0-0
                    await self.site.gateway.backoff.async_wait_for_backoff()
                else:
                    await asyncio.sleep(
                        self.site.gateway.poll_interval if not have_updates else 0.0
                    )
                self._sync_check_sleeping.clear()
                try:
                    code, response_text, url = await perform_sync_check_query()
                except (
                    PulseClientConnectionError,
                    PulseServerConnectionError,
                ) as e:
                    # temporarily unavailable errors should be reported immediately
                    # since the next query will sleep until the retry-after is over
                    msg = ""
                    if e.backoff.backoff_count > WARN_TRANSIENT_FAILURE_THRESHOLD:
                        self._set_update_exception(e)
                    else:
                        msg = ", ignoring..."
                    LOG.debug("Pulse sync check query failed due to %s%s", e, msg)
                    continue
                except PulseServiceTemporarilyUnavailableError as e:
                    LOG.error("Pulse sync check query failed due to %s", e)
                    self._set_update_exception(e)
                    continue
                except PulseNotLoggedInError:
                    LOG.info(
                        "Pulse sync check query failed due to not logged in, relogging in..."  # noqa: E501
                    )
                    await self._pulse_connection.async_quick_logout()
                    await self._login_looped(task_name)
                    continue
                if response_text is None:
                    LOG.warning("Sync check received no response from ADT Pulse site")
                    continue
                more_updates = True
                try:
                    if have_updates:
                        more_updates = check_sync_check_response()
                    else:
                        have_updates = check_sync_check_response()
                except PulseNotLoggedInError:
                    LOG.info(
                        "Pulse sync check text indicates logged out, re-logging in...."
                    )
                    await self._pulse_connection.async_quick_logout()
                    await self._login_looped(task_name)
                except (
                    PulseAuthenticationError,
                    PulseMFARequiredError,
                    PulseAccountLockedError,
                ) as ex:
                    LOG.error(
                        "Task %s exiting due to error: %s",
                        task_name,
                        ex.args[0],
                    )
                    await shutdown_task(ex)
                    return
                if have_updates and more_updates:
                    LOG.debug("Updates exist: %s, requerying", response_text)
                    continue
                await handle_no_updates_exist()
                have_updates = False
                continue
            except asyncio.CancelledError:
                LOG.debug("%s cancelled", task_name)
                return
            except (PulseAuthenticationError, PulseMFARequiredError) as ex:
                # raised by _login_looped() from one of the handlers above
                LOG.error("Task %s exiting due to error: %s", task_name, ex)
                await shutdown_task(ex)
                return
            except Exception as ex:
                # Never let the task die silently: a dead task would leave
                # async_wait_for_update() blocked forever.
                LOG.exception("%s exiting due to unexpected error", task_name)
                self._set_update_exception(ex)
                return

    async def async_login(self) -> None:
        """
        Login asynchronously to ADT.

        If a login is already running (for example the keepalive task's
        relogin), wait for it and return or raise as it does, rather than
        start a second one: Pulse allows one session per account.

        Raises:
            PulseClientConnectionError:
                if client connection fails
            PulseServerConnectionError:
                if server connection fails
            PulseServiceTemporarilyUnavailableError:
                if server returns a Retry-After header
            PulseAuthenticationError:
                if authentication fails
            PulseAccountLockedError:
                if account is locked
            PulseMFARequiredError:
                if MFA is required
            PulseNotLoggedInError:
                if login fails
            PulseResponseError:
                if a page read while setting up the site came back unusable

        """
        running = self._login_future
        if running is not None and not running.done():
            LOG.debug("Login already in progress, waiting for it")
            # shield: a waiter that is cancelled mustn't cancel the login
            await asyncio.shield(running)
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        # nobody may wait on it: don't warn that its exception went unread
        future.add_done_callback(lambda f: f.cancelled() or f.exception())
        self._login_future = future
        try:
            LOG.debug(
                "Authenticating to ADT Pulse cloud service as %s",
                self._authentication_properties.username,
            )
            await self._pulse_connection.async_fetch_version()
            tree = await self._pulse_connection.async_do_login_query()
            await self._async_finish_login(tree)
        except asyncio.CancelledError:
            future.cancel()
            raise
        except BaseException as ex:
            future.set_exception(ex)
            raise
        future.set_result(None)

    async def async_request_mfa_code(self, method_id: str | None = None) -> str:
        """
        Send a verification code for the MFA challenge async_login raised.

        Call after async_login raises PulseMFARequiredError, then pass the code
        to async_complete_mfa_login.

        Args:
            method_id (str, optional): the verification method, such as "EMAIL".
                Defaults to the first method registered on the account.

        Returns:
            str: the id of the method the code was sent with

        Raises:
            PulseNotLoggedInError: if no MFA challenge is pending
            PulseAuthenticationError: if Pulse refuses the request

        """
        return await self._pulse_connection.async_request_mfa_code(method_id)

    async def async_complete_mfa_login(
        self, code: str, device_name: str = "pyadtpulse"
    ) -> None:
        """
        Finish a login that needed MFA, using the verification code Pulse sent.

        The fingerprint is added to the account's trusted devices under
        device_name, so later logins with it skip MFA. If Pulse refuses that,
        the login still succeeds and a warning is logged.

        Raises:
            PulseNotLoggedInError: if no MFA challenge is pending, if the login
                fails after the code was accepted (start over), or no sites
            PulseAuthenticationError: if Pulse rejects the code

        """
        tree = await self._pulse_connection.async_submit_mfa_code(code, device_name)
        await self._async_finish_login(tree)

    async def _async_finish_login(self, tree: html.HtmlElement | None) -> None:
        if tree is None:
            await self._pulse_connection.async_quick_logout()
            ex = PulseNotLoggedInError()
            self._update_exception = ex
            raise ex
        self._update_exception = None
        # if tasks are started, we've already logged in before
        # clean up completed tasks first
        await self._clean_done_tasks()
        if self._timeout_task is not None:
            return
        if not self._site:
            await self._update_site(tree)
            self._reported_alarm_text = self.site.alarm_control_panel.alarm_text
        if self._site is None:
            LOG.error("Could not retrieve any sites, login failed")
            await self._pulse_connection.async_quick_logout()
            ex = PulseNotLoggedInError()
            self._update_exception = ex
            raise ex
        self._update_exception = None
        self._timeout_task = asyncio.create_task(
            self._keepalive_task(), name=KEEPALIVE_TASK_NAME
        )
        await asyncio.sleep(0)

    async def async_logout(self) -> None:
        """Logout of ADT Pulse async."""
        if asyncio.current_task() not in (self._sync_task, self._timeout_task):
            # stop the tasks even if a login is in progress, so that
            # nothing keeps running after the caller unloads
            self._set_update_exception(PulseNotLoggedInError())
            await self._cancel_task(self._timeout_task)
            await self._cancel_task(self._sync_task)
        if self._pulse_connection.login_in_progress:
            LOG.debug("Login in progress, not sending logout")
            return
        LOG.info(
            "Logging %s out of ADT Pulse", self._authentication_properties.username
        )
        try:
            site_id = self.site.id
        except (RuntimeError, ValueError):
            site_id = None
        await self._pulse_connection.async_do_logout_query(site_id)

    async def async_update(self) -> None:
        """
        Update ADT Pulse data.

        Raises:
            PulseGatewayOfflineError: if the gateway is offline
            PulseResponseError: if the orb page is empty or can't be parsed
            PulseClientConnectionError: if the client cannot connect
            PulseServerConnectionError: if there is a server error
            PulseServiceTemporarilyUnavailableError: if the server returns a
                Retry-After header

        """
        LOG.debug("Checking ADT Pulse cloud service for updates")

        # FIXME will have to query other URIs for camera/zwave/etc
        tree = await self._pulse_connection.async_query_orb(
            logging.INFO, "Error returned from ADT Pulse service check"
        )
        await self._update_site(tree)

    async def async_wait_for_update(self) -> PulseUpdate:
        """
        Wait for update.

        Blocks current async task until Pulse system
        signals an update

        Returns:
            PulseUpdate: whether the alarm status or alarm text changed, and the
                ids of the zones that were updated. It is a named tuple, so
                ``alarm_changed, zones = await pulse.async_wait_for_update()`` works.

        Raises:
            Every exception from exceptions.py are possible

        """
        # FIXME?: This code probably won't work with multiple waiters.
        await self._clean_done_tasks()
        if (pending_exception := self._update_exception) is not None:
            # consume it, so the next call waits instead of raising it again
            self._update_exception = None
            self._pulse_properties.updates_exist.clear()
            raise pending_exception
        if self._timeout_task is None:
            raise PulseNotLoggedInError()
        if self._sync_task is None:
            coro = self._sync_check_task()
            self._sync_task = asyncio.create_task(
                coro, name=f"{SYNC_CHECK_TASK_NAME}: Async session"
            )
            await asyncio.sleep(0)
        old_alarm_status = self.site.alarm_control_panel.status
        await self._pulse_properties.updates_exist.wait()
        self._pulse_properties.updates_exist.clear()
        curr_exception = self._update_exception
        self._update_exception = None
        if curr_exception:
            raise curr_exception
        updated_zones = self._updated_zones
        self._updated_zones = set()
        panel = self.site.alarm_control_panel
        # compared with the last one reported, not the one when this call
        # started, so that an alarm that went off between calls, or in an update
        # that ended in an error, isn't missed
        alarm_text_changed = panel.alarm_text != self._reported_alarm_text
        self._reported_alarm_text = panel.alarm_text
        return PulseUpdate(
            panel.status != old_alarm_status or alarm_text_changed, updated_zones
        )

    @property
    def site(self) -> ADTPulseSite:
        """Return the site associated with the Pulse login."""
        if self._site is None:
            raise RuntimeError("No sites have been retrieved, have you logged in yet?")
        return self._site

    @property
    def is_connected(self) -> bool:
        """Convenience method to return whether ADT Pulse is connected."""
        return self._pulse_connection.is_connected

    @property
    def detailed_debug_logging(self) -> bool:
        """Return detailed debug logging."""
        return self._pulse_connection.detailed_debug_logging

    @detailed_debug_logging.setter
    @typechecked
    def detailed_debug_logging(self, value: bool) -> None:
        """Set detailed debug logging."""
        self._pulse_connection.detailed_debug_logging = value

    @property
    def keepalive_interval(self) -> int:
        """
        Get the keepalive interval in minutes.

        Returns:
            int: the keepalive interval

        """
        return self._pulse_properties.keepalive_interval

    @keepalive_interval.setter
    @typechecked
    def keepalive_interval(self, interval: int | None) -> None:
        """
        Set the keepalive interval in minutes.

        Args:
            interval (int|None): The number of minutes between keepalive calls
                If set to None, resets to ADT_DEFAULT_KEEPALIVE_INTERVAL

        Raises:
            ValueError:
                if a keepalive interval of greater than
                ADT_MAX_KEEPALIVE_INTERVAL minutes is specified

        """
        self._pulse_properties.keepalive_interval = interval

    @property
    def relogin_interval(self) -> int:
        """
        Get the relogin interval in minutes.

        Returns:
            int: the relogin interval

        """
        return self._pulse_properties.relogin_interval

    @relogin_interval.setter
    @typechecked
    def relogin_interval(self, interval: int | None) -> None:
        """
        Set the relogin interval in minutes.

        If set to None, resets to ADT_DEFAULT_RELOGIN_INTERVAL
        """
        self._pulse_properties.relogin_interval = interval

    @property
    def _update_exception(self) -> Exception | None:
        """
        Return the exception to raise from the next async_wait_for_update().

        Returns:
            Exception: the pending exception, or None

        """
        return self._sync_check_exception

    @_update_exception.setter
    @typechecked
    def _update_exception(self, value: Exception | None) -> None:
        """
        Set the exception to raise from the next async_wait_for_update().

        Args:
            value (Exception): the exception, or None to clear it

        """
        self._sync_check_exception = value
