# -*- coding: utf-8 -*-

"""
Security helpers: configuration via environment variables, trusted proxies,
origin checks, login rate limiting, response headers and HTML sanitising
"""

from __future__ import annotations

from collections import OrderedDict, deque
from functools import lru_cache
from hmac import compare_digest, digest as hmac_digest
from ipaddress import (IPv4Network, IPv6Address, IPv6Network, ip_address,
                       ip_network)
from math import ceil
from os import environ
from re import compile
from secrets import token_hex
from threading import Lock
from time import monotonic
from typing import Any, Deque, Dict, List, Mapping, Tuple, Union
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag
from bs4.element import PreformattedString

from backend.base.definitions import Constants
from backend.base.logging import LOGGER

# region Environment
ENV_ALLOW_NO_AUTH = "INKWELL_ALLOW_NO_AUTH"
"Set to 1 to allow running without a password. Only for trusted networks."

ENV_TRUSTED_PROXIES = "INKWELL_TRUSTED_PROXIES"
"IP addresses and CIDR ranges of proxies of which X-Forwarded-* is trusted"

ENV_ALLOWED_ORIGINS = "INKWELL_ALLOWED_ORIGINS"
"Extra origins (e.g. https://comics.example.com) that may use the websocket"

ENV_FRAME_ANCESTORS = "INKWELL_FRAME_ANCESTORS"
"CSP sources that may embed the web-UI in a frame. Default is 'self'."

frame_ancestor_regex = compile(
    r"'self'|'none'|\*|(?:https?://)?[\w.*-]+(?::(?:\d+|\*))?"
)


def _env_list(name: str) -> List[str]:
    return environ.get(name, '').replace(',', ' ').split()


def no_auth_allowed() -> bool:
    """Whether the user explicitly allows running without a password.

    Returns:
        bool: Whether it's allowed.
    """
    return environ.get(ENV_ALLOW_NO_AUTH, '').strip().lower() in (
        '1', 'true', 'yes'
    )


# region Proxies
@lru_cache(4)
def _parse_networks(
    entries: Tuple[str, ...]
) -> Tuple[Union[IPv4Network, IPv6Network], ...]:
    result = []
    for entry in entries:
        try:
            result.append(ip_network(entry, strict=False))
        except ValueError:
            LOGGER.error(
                "Ignoring invalid value in %s: %s", ENV_TRUSTED_PROXIES, entry
            )
    return tuple(result)


def is_trusted_proxy(address: str) -> bool:
    """Whether the address is of a proxy that is trusted by the user.

    Args:
        address (str): The IP address.

    Returns:
        bool: Whether its forwarding headers can be trusted.
    """
    networks = _parse_networks(tuple(_env_list(ENV_TRUSTED_PROXIES)))
    if not networks:
        return False

    try:
        ip = ip_address(address)
    except ValueError:
        return False

    if isinstance(ip, IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped

    return any(ip in network for network in networks)


def get_client_ip(wsgi_environ: Mapping[str, Any]) -> str:
    """Get the IP address of the client. The `X-Forwarded-For` header is only
    used if the request comes from a trusted proxy, and only up to the first
    address that isn't a trusted proxy, because the client can make up the rest.

    Args:
        wsgi_environ (Mapping[str, Any]): The WSGI environ of the request.

    Returns:
        str: The IP address.
    """
    address = wsgi_environ.get('REMOTE_ADDR') or ''
    if not is_trusted_proxy(address):
        return address

    for hop in reversed(
        wsgi_environ.get('HTTP_X_FORWARDED_FOR', '').split(',')
    ):
        hop = hop.strip()
        try:
            ip_address(hop)
        except ValueError:
            break

        address = hop
        if not is_trusted_proxy(hop):
            break

    return address


# region Origin
def is_origin_allowed(
    origin: Union[str, None],
    wsgi_environ: Mapping[str, Any]
) -> bool:
    """Whether the origin is allowed to use the websocket. That is the case if
    it's the host that the request was sent to, or if it's explicitly allowed.
    The scheme isn't compared because a proxy could handle TLS.

    Args:
        origin (Union[str, None]): The value of the `Origin` header.
        wsgi_environ (Mapping[str, Any]): The WSGI environ of the request.

    Returns:
        bool: Whether the origin is allowed.
    """
    if not origin:
        return True

    allowed_origins = _env_list(ENV_ALLOWED_ORIGINS)
    if '*' in allowed_origins or origin.lower() in (
        o.lower().rstrip('/') for o in allowed_origins
    ):
        return True

    parts = urlsplit(origin)
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        return False

    hosts = [wsgi_environ.get('HTTP_HOST', '')]
    if is_trusted_proxy(wsgi_environ.get('REMOTE_ADDR') or ''):
        hosts.append(
            wsgi_environ.get('HTTP_X_FORWARDED_HOST', '').split(',')[-1].strip()
        )

    default_port = ':80' if parts.scheme == 'http' else ':443'
    origin_host = parts.netloc.lower().removesuffix(default_port)
    return any(
        host and host.lower().removesuffix(default_port) == origin_host
        for host in hosts
    )


# region Headers
def get_security_headers() -> Dict[str, str]:
    """Get the headers that should be on every response.

    Returns:
        Dict[str, str]: The headers.
    """
    ancestors = [
        a
        for a in _env_list(ENV_FRAME_ANCESTORS)
        if frame_ancestor_regex.fullmatch(a)
    ] or ["'self'"]

    headers = {
        'Content-Security-Policy': '; '.join((
            "default-src 'self'",
            "base-uri 'none'",
            "object-src 'none'",
            "form-action 'self'",
            f"img-src 'self' data: {Constants.CV_IMAGE_SOURCES}",
            f"frame-ancestors {' '.join(ancestors)}"
        )),
        'X-Content-Type-Options': 'nosniff',
        'Referrer-Policy': 'same-origin'
    }
    # X-Frame-Options doesn't support a list of allowed hosts
    if ancestors == ["'self'"]:
        headers['X-Frame-Options'] = 'SAMEORIGIN'
    elif ancestors == ["'none'"]:
        headers['X-Frame-Options'] = 'DENY'

    return headers


# region Rate Limiting
class LoginRateLimiter:
    """
    Slows down login attempts, per client in combination with the username and
    for all clients together. No client is ever blocked for a fixed period, but
    someone who keeps trying does use up the attempts of all clients together.
    That's why the first few attempts of every address have their own, larger
    limit. What remains is that a new browser can have a hard time logging in
    during an attack from the same address (e.g. when a proxy hides the
    addresses), or from a huge amount of addresses. A browser that logged in
    before isn't affected by others at all. The memory usage is bounded by only
    remembering the most recent clients.
    """

    def __init__(
        self,
        max_attempts: int = Constants.LOGIN_MAX_ATTEMPTS,
        window: float = Constants.LOGIN_ATTEMPT_WINDOW,
        slowdown: float = Constants.LOGIN_SLOWDOWN,
        global_max_attempts: int = Constants.LOGIN_GLOBAL_MAX_ATTEMPTS,
        global_slowdown: float = Constants.LOGIN_GLOBAL_SLOWDOWN,
        max_clients: int = 1024
    ) -> None:
        """Setup the rate limiter.

        Args:
            max_attempts (int, optional): The amount of failed attempts within
                the window after which a client is slowed down.
                Defaults to Constants.LOGIN_MAX_ATTEMPTS.
            window (float, optional): The amount of seconds that an attempt
                counts for.
                Defaults to Constants.LOGIN_ATTEMPT_WINDOW.
            slowdown (float, optional): The amount of seconds between attempts
                of a client that is slowed down.
                Defaults to Constants.LOGIN_SLOWDOWN.
            global_max_attempts (int, optional): Same as `max_attempts`, but for
                all clients together.
                Defaults to Constants.LOGIN_GLOBAL_MAX_ATTEMPTS.
            global_slowdown (float, optional): Same as `slowdown`, but for all
                clients together.
                Defaults to Constants.LOGIN_GLOBAL_SLOWDOWN.
            max_clients (int, optional): The amount of clients to remember.
                Defaults to 1024.
        """
        self.max_attempts = max_attempts
        self.window = window
        self.slowdown = slowdown
        self.global_slowdown = global_slowdown
        self.max_clients = max_clients
        self._attempts: OrderedDict[Tuple[str, str], Deque[float]] = OrderedDict()
        self._global_attempts: Deque[float] = deque(maxlen=global_max_attempts)
        self._address_attempts: OrderedDict[str, Deque[float]] = OrderedDict()
        self._last_newcomer = float('-inf')
        self._lock = Lock()
        return

    @staticmethod
    def _normalise_address(address: str) -> str:
        # One IPv6 client generally has a complete /64 network
        try:
            ip = ip_address(address)
        except ValueError:
            return address
        if isinstance(ip, IPv6Address):
            if ip.ipv4_mapped:
                return str(ip.ipv4_mapped)
            return str(ip_network((ip, 64), strict=False))
        return str(ip)

    def _client_key(
        self,
        address: str,
        username: str,
        device: Union[str, None]
    ) -> Tuple[str, str]:
        if device is not None:
            return 'device', device
        return self._normalise_address(address), username

    def _get_global_wait_time(self, address: str, now: float) -> float:
        wait_time = self._get_wait_time(
            self._global_attempts, self.global_slowdown, now
        )
        if wait_time <= 0:
            return wait_time

        attempts = self._address_attempts.get(address)
        if attempts and self._get_wait_time(attempts, self.window, now) > 0:
            return wait_time
        return min(
            wait_time,
            self._last_newcomer + Constants.LOGIN_NEWCOMER_SLOWDOWN - now
        )

    def _count_for_everyone(self, address: str, now: float) -> None:
        self._global_attempts.append(now)
        attempts = self._address_attempts.setdefault(
            address, deque(maxlen=Constants.LOGIN_NEWCOMER_ATTEMPTS)
        )
        if len(attempts) < Constants.LOGIN_NEWCOMER_ATTEMPTS:
            self._last_newcomer = now
        attempts.append(now)
        self._address_attempts.move_to_end(address)
        if len(self._address_attempts) > self.max_clients:
            self._address_attempts.popitem(last=False)
        return

    def _get_wait_time(
        self,
        attempts: Deque[float],
        slowdown: float,
        now: float
    ) -> float:
        while attempts and attempts[0] <= now - self.window:
            attempts.popleft()

        if len(attempts) < (attempts.maxlen or 0):
            return 0.0
        return attempts[-1] + slowdown - now

    def register_attempt(
        self,
        address: str,
        username: str = '',
        device: Union[str, None] = None
    ) -> int:
        """Register a login attempt before checking the credentials, such that
        simultaneous attempts are counted too.

        Args:
            address (str): The IP address of the client.
            username (str, optional): The username that is tried.
                Defaults to ''.
            device (Union[str, None], optional): The ID of the browser, if it
                has logged in before.
                Defaults to None.

        Returns:
            int: `0` if the attempt is allowed. Otherwise the amount of seconds
                until the next attempt is allowed.
        """
        key = self._client_key(address, username, device)
        address = self._normalise_address(address)
        now = monotonic()
        with self._lock:
            attempts = self._attempts.setdefault(
                key, deque(maxlen=self.max_attempts)
            )
            self._attempts.move_to_end(key)
            if len(self._attempts) > self.max_clients:
                self._attempts.popitem(last=False)

            wait_time = self._get_wait_time(attempts, self.slowdown, now)
            if device is None:
                wait_time = max(wait_time, self._get_global_wait_time(
                    address, now
                ))
            if wait_time > 0:
                return ceil(wait_time)

            # Pushes out the oldest one when it's full
            attempts.append(now)
            if device is None:
                self._count_for_everyone(address, now)
            return 0

    def clear(
        self,
        address: str,
        username: str = '',
        device: Union[str, None] = None
    ) -> None:
        """Forget the attempts of a client because it logged in successfully.

        Args:
            address (str): The IP address of the client.
            username (str, optional): The username that was used.
                Defaults to ''.
            device (Union[str, None], optional): The ID of the browser, if it
                has logged in before.
                Defaults to None.
        """
        with self._lock:
            self._attempts.pop(
                self._client_key(address, username, device), None
            )
            if device is not None:
                return

            if self._global_attempts:
                self._global_attempts.pop()
            address_attempts = self._address_attempts.get(
                self._normalise_address(address)
            )
            if address_attempts:
                address_attempts.pop()
        return

    def reset(self) -> None:
        "Forget everything"
        with self._lock:
            self._attempts.clear()
            self._global_attempts.clear()
            self._address_attempts.clear()
            self._last_newcomer = float('-inf')
        return


def _sign_device_id(device: str, password_hash: str) -> str:
    return hmac_digest(
        password_hash.encode(),
        f'device:{device}'.encode(errors='replace'),
        'sha256'
    ).hex()


def create_device_token(password_hash: str) -> str:
    """Create the value of the cookie for a browser that logged in. It gives no
    access, but only makes that failed attempts of others don't slow it down.

    Args:
        password_hash (str): The hash of the current password. The token becomes
            invalid when the password changes.

    Returns:
        str: The token.
    """
    device = token_hex(16)
    return f'{device}.{_sign_device_id(device, password_hash)}'


def get_device_id(
    token: Union[str, None],
    password_hash: str
) -> Union[str, None]:
    """Get the ID of the browser out of a token.

    Args:
        token (Union[str, None]): The token, as given by the client.
        password_hash (str): The hash of the current password.

    Returns:
        Union[str, None]: The ID, or `None` if the token isn't valid.
    """
    device, _, signature = (token or '').partition('.')
    if compare_digest(
        signature.encode(errors='replace'),
        _sign_device_id(device, password_hash).encode()
    ):
        return device
    return None


# region HTML
_ALLOWED_TAGS = {
    'a', 'abbr', 'b', 'blockquote', 'br', 'caption', 'cite', 'code', 'dd',
    'del', 'div', 'dl', 'dt', 'em', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr',
    'i', 'ins', 'li', 'ol', 'p', 'pre', 'q', 's', 'small', 'span', 'strong',
    'sub', 'sup', 'table', 'tbody', 'td', 'tfoot', 'th', 'thead', 'tr', 'u',
    'ul'
}
"Tags that are kept. The content of other tags is kept, but not the tag."

_REMOVED_TAGS = [
    'applet', 'audio', 'base', 'button', 'canvas', 'embed', 'form', 'frame',
    'frameset', 'head', 'iframe', 'input', 'link', 'math', 'meta', 'noembed',
    'noframes', 'noscript', 'object', 'option', 'picture', 'plaintext',
    'script', 'select', 'source', 'style', 'svg', 'template', 'textarea',
    'title', 'track', 'video', 'xmp'
]
"Tags that are removed including their content"

_ALLOWED_ATTRIBUTES = {
    'a': ('href', 'title'),
    'abbr': ('title',),
    'td': ('colspan', 'rowspan'),
    'th': ('colspan', 'rowspan')
}


def is_web_url(url: Any) -> bool:
    """Whether the value is an absolute http(s) URL.

    Args:
        url (Any): The value to check.

    Returns:
        bool: Whether it's a http(s) URL.
    """
    if not isinstance(url, str) or any(ord(c) < 33 for c in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ('http', 'https') and bool(parts.netloc)


@lru_cache(512)
def sanitize_html(html: str) -> str:
    """Make HTML from a third party safe to insert in the web-UI, by only
    keeping a small set of tags, attributes and http(s) links.

    Args:
        html (str): The HTML to sanitise.

    Returns:
        str: The safe HTML.
    """
    if '<' not in html:
        # Without a tag, there is nothing that can be harmful
        return html

    soup = BeautifulSoup(html, 'html.parser')

    # Comments, CDATA, doctypes and processing instructions
    for text in soup.find_all(string=True):
        if isinstance(text, PreformattedString):
            text.extract()

    for el in soup.find_all(_REMOVED_TAGS):
        el.decompose()

    for el in soup.find_all(True):
        if not isinstance(el, Tag):
            continue

        if el.name not in _ALLOWED_TAGS:
            el.unwrap()
            continue

        allowed = _ALLOWED_ATTRIBUTES.get(el.name, ())
        el.attrs = {
            k: v
            for k, v in el.attrs.items()
            if k in allowed and isinstance(v, str)
        }

        if el.name == 'a':
            if not is_web_url(el.attrs.get('href')):
                el.attrs.pop('href', None)
            el.attrs['target'] = '_blank'
            el.attrs['rel'] = 'noopener noreferrer'

    return str(soup)
