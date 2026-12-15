"""Factories for live browser and Google API access.

Imports are intentionally lazy so starting the stdio server never launches a
browser or loads Google discovery clients.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urljoin, urlparse

import requests

from uribo_mcp.auth import (
    CookieVault,
    KobeCredentials,
    clear_login_state,
    load_credentials,
    login_block_reason,
    record_login_failure,
)
from uribo_mcp.config import Settings
from uribo_mcp.course.client import BeefReadOnlyClient
from uribo_mcp.errors import AuthenticationRequired, CredentialsRejected
from uribo_mcp.moodle.client import MoodleReadOnlyClient
from uribo_mcp.subprocesses import hidden_selenium_service_kwargs


def make_chrome_driver(*, page_load_strategy: str = "normal"):
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service

    options = webdriver.ChromeOptions()
    options.add_argument("--headless=new")
    options.add_argument("--window-size=1280,2000")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-dev-shm-usage")
    # On macOS Chrome copies its own app bundle at every launch and removes the copy only on a
    # normal exit; after driver.quit() the copy stays, one per sync (#6). Do not make it.
    # Other platforms ignore the unknown feature name. This relies on chromedriver merging the
    # value into its own switch (seen on 157: IgnoreDuplicateNavs,Prewarm,MacAppCodeSignClone);
    # Chrome honors only the last --disable-features, so add further features to this value.
    options.add_argument("--disable-features=MacAppCodeSignClone")
    options.set_capability("unhandledPromptBehavior", "dismiss")
    options.page_load_strategy = page_load_strategy
    driver = webdriver.Chrome(
        service=Service(popen_kw=hidden_selenium_service_kwargs()),
        options=options,
    )
    driver.set_page_load_timeout(60)
    return driver


def _inject_vault(driver, vault: CookieVault, source: str, base_url: str) -> bool:
    cookies = vault.load(source)
    if not cookies:
        return False
    driver.get(base_url.rstrip("/") + "/favicon.ico")
    host = urlparse(base_url).hostname or ""
    for raw in cookies:
        cookie = {
            key: value
            for key, value in raw.items()
            if key
            in {
                "name",
                "value",
                "path",
                "domain",
                "secure",
                "httpOnly",
                "sameSite",
            }
        }
        if host.endswith(str(cookie.get("domain") or "").lstrip(".")):
            try:
                driver.add_cookie(cookie)
            except Exception:
                continue
    return True


def _credentials_for_login() -> KobeCredentials:
    """Saved credentials, refused while automatic sign-in is paused.

    Called before the KNOSSOS form is opened or filled in, so neither a
    missing login nor one that KNOSSOS already rejected is ever submitted.
    """
    credentials = load_credentials()
    reason = login_block_reason()
    if reason:
        raise AuthenticationRequired(reason)
    return credentials


def _login_once(driver, start_url: str, expected_host: str) -> None:
    from selenium.webdriver.support.ui import WebDriverWait

    credentials = _credentials_for_login()
    driver.get(start_url)
    wait = WebDriverWait(driver, 25)
    wait.until(
        lambda current: "knossos" in current.current_url
        or expected_host in current.current_url
    )
    if expected_host in driver.current_url and "knossos" not in driver.current_url:
        return
    _submit_knossos_form(driver, expected_host, credentials)


def _url_label(url: str) -> str:
    """Host, port and path only; SAML/OIDC query strings and user info never go into messages."""
    parsed = urlparse(str(url))
    try:
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:  # not a number or out of range
        port = ""
    return f"{parsed.hostname or ''}{port}{parsed.path}"


def _form_shown_again(driver, submitted_field) -> bool:
    """True when KNOSSOS has loaded a new page that asks for the password again.

    That is how Keycloak answers a wrong login ID or password. The pages a
    successful login passes through (SAML hand-over, an extra sign-in step)
    have no password field, and the page that was submitted is told apart by
    its password field still being attached.
    """
    from selenium.common.exceptions import StaleElementReferenceException, WebDriverException
    from selenium.webdriver.common.by import By

    if "knossos" not in urlparse(str(driver.current_url)).netloc:
        return False
    try:
        submitted_field.is_enabled()
        return False
    except StaleElementReferenceException:
        pass
    except (AttributeError, WebDriverException):
        return False
    return bool(driver.find_elements(By.ID, "password"))


def _submit_knossos_form(
    driver, expected_host: str, credentials=None, *, track: bool = True
) -> None:
    """Fill and submit the KNOSSOS form on the current page exactly once.

    Any failure after the submit click is reported as AuthenticationRequired
    so the caller blocks further SSO attempts in the same run; a login that
    KNOSSOS rejects is CredentialsRejected. With ``track`` the outcome is
    recorded so later runs do not submit a failing login again.
    """
    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait

    credentials = credentials or _credentials_for_login()
    wait = WebDriverWait(driver, 25)
    wait.until(lambda current: current.find_elements(By.ID, "username"))
    password_field = driver.find_element(By.ID, "password")
    driver.find_element(By.ID, "username").send_keys(credentials.username)
    password_field.send_keys(credentials.password)
    # One attempt only. Retrying can lock the university account.
    rejected = False
    try:
        try:
            driver.find_element(By.ID, "kc-login").click()
        except TimeoutException:
            pass

        def settled(current) -> bool:
            nonlocal rejected
            if expected_host in urlparse(current.current_url).netloc:
                return True
            rejected = _form_shown_again(current, password_field)
            return rejected

        # After the form, SAML hops through the IdP host before reaching the
        # service; wait for the service host itself, not merely "left KNOSSOS".
        try:
            WebDriverWait(driver, 25).until(settled)
        except TimeoutException:
            pass
        final = urlparse(str(driver.current_url)).netloc
    except Exception as exc:
        if track:
            record_login_failure(rejected=False)
        raise AuthenticationRequired(
            f"KNOSSOS login was submitted but did not complete ({type(exc).__name__}); "
            "the server will not retry automatically."
        ) from exc
    if rejected and expected_host not in final:
        if track:
            record_login_failure(rejected=True)
        raise CredentialsRejected(
            "KNOSSOS rejected the login ID or password. Automatic sign-in is paused until "
            "the user runs `uv run uribo-mcp setup` (or `uv run uribo-mcp auth setup`) "
            "and enters the login again."
        )
    if "knossos" in final or expected_host not in final:
        if track:
            record_login_failure(rejected=False)
        raise AuthenticationRequired(
            "KNOSSOS login failed. Credentials, MFA, or the login page may have changed; "
            "the server will not retry automatically."
        )
    if track:
        clear_login_state()


@dataclass(frozen=True)
class LoginCheck:
    """Result of trying a login once: ``ok``, ``rejected`` or ``unverified``."""

    status: str
    detail: str = ""
    cookies: tuple[dict, ...] = ()


def check_kobe_login(
    username: str,
    password: str,
    *,
    base_url: str = "https://beefplus.center.kobe-u.ac.jp",
    driver_factory=None,
) -> LoginCheck:
    """Try a login against KNOSSOS once, for the setup, without storing anything.

    ``unverified`` means the answer is unknown (no browser, no network, a
    changed page, an extra sign-in step); only ``rejected`` says the login ID
    or password is wrong. On ``ok`` the BEEF+ cookies are returned so the
    first sync needs no second login.
    """
    from selenium.webdriver.support.ui import WebDriverWait

    expected_host = urlparse(base_url).hostname or ""
    try:
        driver = (driver_factory or make_chrome_driver)()
    except Exception as exc:
        return LoginCheck("unverified", f"the browser did not start: {type(exc).__name__}")
    try:
        driver.get(base_url.rstrip("/") + "/saml/login?disco=true")
        WebDriverWait(driver, 25).until(
            lambda current: "knossos" in urlparse(str(current.current_url)).netloc
        )
        _submit_knossos_form(
            driver, expected_host, KobeCredentials(username, password), track=False
        )
        return LoginCheck("ok", cookies=tuple(driver.get_cookies()))
    except CredentialsRejected:
        return LoginCheck("rejected")
    except Exception as exc:
        return LoginCheck("unverified", f"the sign-in did not complete: {type(exc).__name__}")
    finally:
        try:
            driver.quit()
        except Exception:
            pass


def _requests_from_driver(driver) -> requests.Session:
    session = requests.Session()
    for cookie in driver.get_cookies():
        session.cookies.set(
            cookie["name"],
            cookie["value"],
            domain=cookie.get("domain"),
            path=cookie.get("path", "/"),
        )
    session.headers.update({"Accept-Language": "ja,en;q=0.8"})
    return session


@contextmanager
def authenticated_lms(
    settings: Settings,
    *,
    base_url: str = "https://beefplus.center.kobe-u.ac.jp",
    source: str = "beef",
    landing_path: str = "/lms/timetable",
) -> Iterator[tuple[object, BeefReadOnlyClient]]:
    """Open one authenticated browser and a cookie-equivalent requests client."""
    driver = make_chrome_driver()
    vault = CookieVault(settings.paths.credentials_dir)
    landing = base_url.rstrip("/") + landing_path
    expected_host = urlparse(base_url).hostname or ""
    try:
        restored = _inject_vault(driver, vault, source, base_url)
        if restored:
            driver.get(landing)
        if (
            not restored
            or urlparse(driver.current_url).hostname != expected_host
            or "/login" in driver.current_url
        ):
            _login_once(driver, base_url.rstrip("/") + "/saml/login?disco=true", expected_host)
            driver.get(landing)
        if urlparse(driver.current_url).hostname != expected_host:
            raise AuthenticationRequired(f"Could not open authenticated LMS page: {landing}")
        vault.save(source, driver.get_cookies())
        session = _requests_from_driver(driver)
        yield driver, BeefReadOnlyClient(session, base_url=base_url)
    finally:
        driver.quit()


def _wait_for_sso_settle(
    driver, signed_in, timeout: float = 25.0, *, clock=None, sleep=None
) -> None:
    """Poll until the browser is on a signed-in page or the KNOSSOS form."""
    import time

    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    deadline = clock() + timeout
    while clock() < deadline:
        url = str(driver.current_url)
        if signed_in(url) or "knossos" in urlparse(url).netloc:
            return
        sleep(0.5)


def _moodle_login(driver, landing: str, host: str) -> None:
    _submit_knossos_form(driver, host)


def _restore_moodle(
    vault: CookieVault, source: str, base_url: str
) -> MoodleReadOnlyClient | None:
    """Client from saved cookies if they still open ``my/courses.php``."""
    cookies = vault.load(source)
    if not cookies:
        return None
    client = MoodleReadOnlyClient(_requests_from_cookies(cookies), base_url=base_url)
    try:
        client.fetch_my_courses()
    except PermissionError:
        return None
    return client if client.has_session_key else None


def open_moodle(
    settings: Settings,
    *,
    base_url: str | None = None,
    source: str = "moodle",
    driver_factory=None,
    login=None,
    clock=None,
    sleep=None,
) -> MoodleReadOnlyClient:
    """Return a signed-in Moodle client: saved cookies first, else one SSO login.

    ``driver_factory``/``login`` are injectable for tests; the real login
    submits the KNOSSOS form at most once and never retries.
    """
    from uribo_mcp.moodle.client import moodle_base_url

    base_url = (base_url or moodle_base_url()).rstrip("/")
    host = urlparse(base_url).hostname or ""
    landing = f"{base_url}/my/courses.php"
    vault = CookieVault(settings.paths.credentials_dir)
    restored = _restore_moodle(vault, source, base_url)
    if restored is not None:
        return restored
    if login is None:
        _credentials_for_login()  # fail before opening a browser or the SSO pages

    def signed_in(url: str) -> bool:
        parsed = urlparse(url)
        return (
            parsed.hostname == host
            and "/login/" not in parsed.path
            and "/auth/shibboleth" not in parsed.path
            and "/Shibboleth.sso" not in parsed.path
        )

    driver = (driver_factory or make_chrome_driver)()
    try:
        # Start from a clean browser: the saved cookies were just proven stale
        # by _restore_moodle, and a stale MoodleSession injected before the
        # Shibboleth round trip can make Moodle reject the new session
        # (auth/shibboleth errorcode=4).  The first, successful live login ran
        # with an empty vault.
        driver.get(landing)
        # Shibboleth hops through beef.center.../Shibboleth.sso and the IdP
        # with auto-submitting pages, so get() can return mid-chain while the
        # URL is still on the Moodle host.  Wait until the chain settles on
        # either the Moodle page or KNOSSOS before deciding to log in;
        # _login_once would otherwise see the Moodle host and skip the form.
        _wait_for_sso_settle(driver, signed_in, clock=clock, sleep=sleep)
        if not signed_in(driver.current_url):
            if "knossos" not in urlparse(str(driver.current_url)).netloc:
                raise AuthenticationRequired(
                    f"Moodle sign-in did not reach KNOSSOS (stopped at {_url_label(driver.current_url)})"
                )
            # Already on the KNOSSOS form: submit it once, without re-navigating
            # (re-navigating would restart the Shibboleth chain).
            (login or _moodle_login)(driver, landing, host)
            _wait_for_sso_settle(driver, signed_in, clock=clock, sleep=sleep)
            if not signed_in(driver.current_url):
                driver.get(landing)
                _wait_for_sso_settle(driver, signed_in, clock=clock, sleep=sleep)
        if not signed_in(driver.current_url):
            raise AuthenticationRequired(
                f"Could not open authenticated Moodle page: {landing} "
                f"(stopped at {_url_label(driver.current_url)})"
            )
        vault.save(source, driver.get_cookies())
        session = _requests_from_driver(driver)
    finally:
        driver.quit()
    client = MoodleReadOnlyClient(session, base_url=base_url)
    client.fetch_my_courses()  # also loads the AJAX session key
    return client


def _requests_from_cookies(cookies: list[dict]) -> requests.Session:
    session = requests.Session()
    for cookie in cookies:
        session.cookies.set(
            cookie["name"],
            cookie["value"],
            domain=cookie.get("domain"),
            path=cookie.get("path", "/"),
        )
    session.headers.update({"Accept-Language": "ja,en;q=0.8"})
    return session


# ------------------------------------------------------------------ Uribo-net
URIBO_HOST = "kym22-web.ofc.kobe-u.ac.jp"
URIBO_TOP = f"https://{URIBO_HOST}/campusweb/"
URIBO_FAVICON = f"https://{URIBO_HOST}/favicon.ico"
_COOKIE_KEYS = frozenset({"name", "value", "path", "domain", "secure", "httpOnly", "sameSite"})
URIBO_DO_PATH = "/campusweb/campussquare.do"
# Read-only CampusSquare screens: notice board, class cancellations, portfolio.
URIBO_FLOWS = frozenset({"KJW0001100-flow", "KHW0001100-flow", "JPW0001000-flow"})
KEIJI_FLOW = "KJW0001100-flow"
KYUKO_FLOW = "KHW0001100-flow"
PORTFOLIO_FLOW = "JPW0001000-flow"
# Genre lists opened per sync (design §4.4).
MAX_KEIJI_GENRE_PAGES = 6
# Class-cancellation weeks (this week's flow and its "週>>") and portfolio pages.
KYUKO_WEEKS = 2
PORTFOLIO_PAGES = 1
# driver.get calls on Uribo-net in one sync without a login: favicon, top and
# the notice-board start screen, plus the pages above (design §4.4).
MAX_URIBO_REQUESTS = 3 + MAX_KEIJI_GENRE_PAGES + KYUKO_WEEKS + PORTFOLIO_PAGES
# Extra query keys allowed next to an event, besides _flowExecutionKey.
_GENRE_LIST_KEYS = frozenset({"keijitype", "genrecd"})
_LINK_SEARCH_KEYS = frozenset(
    {"shozokuCode", "gakunen", "kyokanCode", "day", "dispData", "dispType"}
)


def guarded_get(driver, url: str, *, before=None) -> None:
    """Open ``url`` only if it is one of the five read-only Uribo-net forms.

    The host must match exactly (no user info, no port, no path parameters).
    Allowed: the top page (no query), the favicon, a ``_flowId`` in
    URIBO_FLOWS, ``_eventId=dispKeijiListGenre`` and ``_eventId_linkSearch``
    (the latter two with a ``_flowExecutionKey``).  Every other event
    (displayMidoku, confirm, detailRishu, syllabus, ...) and every other flow
    raises PermissionError before the browser moves, so marking notices read
    or opening forms cannot happen by following a link.  ``before`` runs
    after the check and before the request (the request interval).
    """
    from selenium.common.exceptions import TimeoutException

    parsed = urlparse(str(url))
    if (
        parsed.scheme != "https"
        or parsed.netloc != URIBO_HOST  # exactly the host: no userinfo, no port
        or parsed.params
        or parsed.fragment
    ):
        raise PermissionError(f"Uribo-net URL refused: {_url_label(url)}")
    query = parse_qs(parsed.query, keep_blank_values=True)
    keys = set(query)
    allowed = False
    if any(len(values) != 1 for values in query.values()):
        allowed = False
    elif parsed.path in {"/campusweb/", "/favicon.ico"}:
        allowed = not parsed.query
    elif parsed.path == URIBO_DO_PATH:
        key = query.get("_flowExecutionKey", [""])[0]
        allowed = (
            (keys == {"_flowId"} and query["_flowId"][0] in URIBO_FLOWS)
            or (
                bool(key)
                and query.get("_eventId") == ["dispKeijiListGenre"]
                and keys <= {"_flowExecutionKey", "_eventId"} | _GENRE_LIST_KEYS
            )
            or (
                bool(key)
                and "_eventId_linkSearch" in keys
                and keys <= {"_flowExecutionKey", "_eventId_linkSearch"} | _LINK_SEARCH_KEYS
            )
        )
    if not allowed:
        raise PermissionError(f"Uribo-net URL refused: {_url_label(url)}")
    if before is not None:
        before()
    try:
        driver.get(url)
    except TimeoutException:
        pass
    try:
        driver.execute_script("window.stop();")
    except Exception:
        pass


@dataclass
class UriboPages:
    """Pages read in one Uribo-net browser session.

    ``keiji_genres`` maps ``"{keijitype}/{genrecd}"`` to the genre list HTML of
    each genre that opened; a genre that failed is in ``failures`` instead.
    """

    keiji_top: str = ""
    keiji_genres: dict[str, str] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)
    requests: int = 0
    # Class cancellations (this week, then next week) and the portfolio.  Each
    # part fails on its own: its error goes to ``kyuko_failures`` /
    # ``portfolio_failures`` and the other parts are still read and written.
    kyuko_weeks: list[str] = field(default_factory=list)
    kyuko_failures: list[str] = field(default_factory=list)
    portfolio: str | None = None
    portfolio_failures: list[str] = field(default_factory=list)


class _UriboBrowser:
    """One Selenium session on Uribo-net; every navigation goes through guarded_get."""

    def __init__(self, driver, *, interval: float, sleep) -> None:
        self.driver = driver
        self.interval = interval
        self.sleep = sleep
        self.requests = 0
        self.fetched = False  # something was already opened on Uribo-net in this session

    def guarded_get(self, url: str) -> None:
        guarded_get(self.driver, url, before=self._pace)

    def wait_turn(self) -> None:
        """Wait the request interval unless nothing was opened yet.

        Every fetch of Uribo-net goes through here, the favicon and the login's
        own navigations included, so that two fetches are never closer than
        the interval.
        """
        if self.fetched:
            self.sleep(self.interval)
        self.fetched = True

    def _pace(self) -> None:
        self.wait_turn()
        self.requests += 1

    def get_uncounted(self, url: str) -> None:
        """``guarded_get`` for the favicon: paced, but not one of the counted screens."""
        guarded_get(self.driver, url, before=self.wait_turn)

    def follow(self, href: str) -> None:
        """Open a link taken from the current page, resolved against the current URL."""
        self.guarded_get(urljoin(str(self.driver.current_url or URIBO_TOP), href))

    def auth_error(self) -> bool:
        from uribo_mcp.legacy.uribo import is_auth_error

        return is_auth_error(self.driver.page_source, self.driver.current_url)


def _clear_browser_cookies(driver) -> None:
    """Drop every cookie in this browser (Uribo-net and the SSO hosts).

    ``delete_all_cookies`` only reaches the current page's domain, so Chrome's
    CDP command is used as well; fakes without either are left alone.
    """
    try:
        driver.execute_cdp_cmd("Network.clearBrowserCookies", {})
    except Exception:
        pass
    try:
        driver.delete_all_cookies()
    except Exception:
        pass


def _inject_uribo_vault(browser: _UriboBrowser, vault: CookieVault) -> bool:
    """Restore the saved Uribo-net cookies, one per name, host-only.

    The favicon load that puts the browser on the host gets a fresh
    load-balancer cookie (``BIGipServer…``) from the server.  Restoring the
    saved cookies host-only replaces it, so the top page is sent to the
    server that holds the saved session; restoring them with a ``domain``
    (``_inject_vault``) left both cookies in the browser (seen on the live
    site, KL).
    """
    from uribo_mcp.auth import unique_cookies

    cookies = vault.load("uribo")
    if not cookies:
        return False
    driver = browser.driver
    browser.get_uncounted(URIBO_FAVICON)
    for raw in unique_cookies(cookies, URIBO_HOST):
        domain = str(raw.get("domain") or "")
        if not URIBO_HOST.endswith(domain.lstrip(".")):
            continue
        cookie = {
            key: value
            for key, value in raw.items()
            if key in _COOKIE_KEYS and not (key == "domain" and value == URIBO_HOST)
        }
        try:
            driver.add_cookie(cookie)
        except Exception:
            continue
    return True


def _open_uribo_top(browser: _UriboBrowser, vault: CookieVault) -> None:
    """Reach the signed-in top page with at most one KNOSSOS login.

    Saved cookies are tried first.  If none were saved, or the top page is the
    auth-error page / an SSO URL / another host, every browser cookie is
    cleared (otherwise ``_login_once`` sees the Uribo-net host and does
    nothing) and ``_login_once`` runs once.  Still failing after that is
    AuthenticationRequired.

    Before the login, one favicon load without cookies gets exactly one
    load-balancer cookie, so the login and every screen after it go to one
    server.  Without it the page the login lands on loads its parts in
    parallel, each part's answer sets a different load-balancer cookie, and
    the browser ends up sent to a server that does not hold the new session:
    CampusSquare then answers the next in-flow link (``週>>``) with its
    sign-in error page, whose ``logout()`` ends the session for every later
    screen (K12 (b); the parallel cookies were seen in KL r2).
    """
    driver = browser.driver
    restored = _inject_uribo_vault(browser, vault)
    if restored:
        browser.guarded_get(URIBO_TOP)
    if not restored or browser.auth_error():
        reason = login_block_reason()
        if reason:  # sign-in is paused: open nothing more (``_login_once`` would refuse too)
            raise AuthenticationRequired(reason)
        _clear_browser_cookies(driver)
        browser.get_uncounted(URIBO_FAVICON)
        browser.wait_turn()  # the login opens Uribo-net again; the top page after it waits in guarded_get
        _login_once(driver, URIBO_TOP, URIBO_HOST)
        browser.guarded_get(URIBO_TOP)
        if browser.auth_error():
            raise AuthenticationRequired(
                "Uribo-net still shows its sign-in error after one KNOSSOS login "
                f"(stopped at {_url_label(driver.current_url)})"
            )
    from uribo_mcp.auth import unique_cookies

    vault.save("uribo", unique_cookies(driver.get_cookies(), URIBO_HOST))


def _read_keiji(browser: _UriboBrowser, pages: UriboPages) -> None:
    """Open the notice-board start screen, then each genre list that has notices."""
    from uribo_mcp.legacy.uribo import UriboPageError, genres_to_open, parse_genre_list

    driver = browser.driver
    browser.guarded_get(f"https://{URIBO_HOST}{URIBO_DO_PATH}?_flowId={KEIJI_FLOW}")
    if browser.auth_error():
        raise UriboPageError("keiji: the notice-board page was the sign-in error page")
    top = driver.page_source
    genres = genres_to_open(parse_genre_list(top))  # UriboPageError without the table
    pages.keiji_top = top
    for genre in genres[:MAX_KEIJI_GENRE_PAGES]:
        # The genre links on the start screen all carry its _flowExecutionKey;
        # they are followed as given, never rebuilt.
        browser.follow(genre.href)
        if browser.auth_error():
            pages.failures.append(f"keiji genre {genre.key}: sign-in error page")
            break
        pages.keiji_genres[genre.key] = driver.page_source


def _read_kyuko(browser: _UriboBrowser, pages: UriboPages) -> None:
    """This week's class-cancellation screen, then the week its "週>>" link opens.

    The next week is reached only through the link on the page (never a
    rebuilt URL).  A page that is the sign-in error page or has no usable
    "週>>" link stops this part; the weeks already read are kept.
    """
    from uribo_mcp.legacy.uribo import kyuko_next_week_href

    driver = browser.driver
    browser.guarded_get(f"https://{URIBO_HOST}{URIBO_DO_PATH}?_flowId={KYUKO_FLOW}")
    for week in range(KYUKO_WEEKS):
        if browser.auth_error():
            pages.kyuko_failures.append(f"kyuko week {week + 1}: sign-in error page")
            return
        html = driver.page_source
        pages.kyuko_weeks.append(html)
        if week + 1 < KYUKO_WEEKS:
            browser.follow(kyuko_next_week_href(html))  # UriboPageError without 週>>


def _read_portfolio(browser: _UriboBrowser, pages: UriboPages) -> None:
    """The class-portfolio start screen (current term only; no detail page)."""
    browser.guarded_get(f"https://{URIBO_HOST}{URIBO_DO_PATH}?_flowId={PORTFOLIO_FLOW}")
    if browser.auth_error():
        pages.portfolio_failures.append("portfolio: sign-in error page")
        return
    pages.portfolio = browser.driver.page_source


def _read_part(read, browser: _UriboBrowser, pages: UriboPages, failures: list[str], label: str) -> None:
    """Run one screen reader; its failure is recorded and the next part still runs."""
    try:
        read(browser, pages)
    except Exception as exc:  # one screen failing must not stop the others (§4.5)
        failures.append(f"{label}: {type(exc).__name__}: {exc}")


def fetch_uribo_pages(
    settings: Settings, *, driver_factory=None, sleep=None
) -> UriboPages:
    """Read the Uribo-net screens in one browser session with one SSO attempt.

    Order: top page, class cancellations (two weeks), portfolio, notice board.
    Raises AuthenticationRequired when the top page cannot be reached signed
    in; nothing is returned to be written then.  After that each screen fails
    on its own (recorded in ``failures`` for the notice board,
    ``kyuko_failures`` and ``portfolio_failures``), so one bad screen never
    reads as "0 rows" and never stops the other screens from being written.
    At most MAX_URIBO_REQUESTS pages are opened when no login runs.
    """
    import time

    factory = driver_factory or (lambda: make_chrome_driver(page_load_strategy="eager"))
    driver = factory()
    try:
        driver.set_page_load_timeout(40)
    except Exception:
        pass
    vault = CookieVault(settings.paths.credentials_dir)
    browser = _UriboBrowser(
        driver,
        interval=settings.sync.request_interval_seconds,
        sleep=sleep or time.sleep,
    )
    pages = UriboPages()
    try:
        _open_uribo_top(browser, vault)
        _read_part(_read_kyuko, browser, pages, pages.kyuko_failures, "kyuko")
        _read_part(_read_portfolio, browser, pages, pages.portfolio_failures, "portfolio")
        _read_part(_read_keiji, browser, pages, pages.failures, "keiji")
        return pages
    finally:
        pages.requests = browser.requests
        driver.quit()


def fetch_uribo_html(settings: Settings) -> str:
    """Notice-board start screen only; kept for callers of the old name."""
    return fetch_uribo_pages(settings).keiji_top


def _load_google_credentials(
    settings: Settings,
    *,
    token_name: str,
    scopes: list[str],
    interactive: bool,
):
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token_path = settings.paths.credentials_dir / token_name
    client_path = settings.paths.credentials_dir / "google_client_secret.json"
    credentials = None
    if token_path.exists():
        credentials = Credentials.from_authorized_user_file(str(token_path), scopes)
    if credentials and credentials.valid:
        return credentials
    if credentials and credentials.expired and credentials.refresh_token:
        try:
            credentials.refresh(Request())
        except RefreshError as exc:
            raise AuthenticationRequired(
                "Google OAuth token expired; run `uribo-mcp auth google` again."
            ) from exc
    elif interactive:
        from google_auth_oauthlib.flow import InstalledAppFlow

        if not client_path.exists():
            raise AuthenticationRequired(
                f"Place an OAuth desktop client JSON at {client_path}"
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(client_path), scopes)
        credentials = flow.run_local_server(port=0)
    else:
        raise AuthenticationRequired("Run `uribo-mcp auth google` before mail sync.")
    token_path.write_text(credentials.to_json(), encoding="utf-8")
    return credentials


def gmail_service(settings: Settings, *, interactive: bool = False):
    from googleapiclient.discovery import build

    credentials = _load_google_credentials(
        settings,
        token_name="gmail_token.json",
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
        interactive=interactive,
    )
    return build("gmail", "v1", credentials=credentials, cache_discovery=False)


def google_token_summary(settings: Settings) -> dict[str, bool]:
    """Return local setup state without exposing token or secret content."""
    directory = settings.paths.credentials_dir
    return {
        "client_secret_present": (directory / "google_client_secret.json").is_file(),
        "gmail_token_present": (directory / "gmail_token.json").is_file(),
    }


__all__ = [
    "LoginCheck",
    "authenticated_lms",
    "UriboPages",
    "check_kobe_login",
    "fetch_uribo_html",
    "fetch_uribo_pages",
    "guarded_get",
    "gmail_service",
    "google_token_summary",
    "make_chrome_driver",
    "open_moodle",
]
