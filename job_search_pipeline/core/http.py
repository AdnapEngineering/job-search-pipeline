"""Plain (blocking) GETs of public job-board pages and APIs, the headers every fetcher sends, and failure logging.

Stage 1's feed download and Stage 2 fetch many pages at once with aiohttp and use only the headers from here.
"""
import errno
import ipaddress
import logging
import socket
import ssl
from typing import Any

import aiohttp
import requests

USER_AGENT = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) '
              'Chrome/122.0.0.0 Safari/537.36')
HTML_HEADERS = {
    'User-Agent': USER_AGENT,
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
}
JSON_HEADERS = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
_FEED_HEADERS = {'User-Agent': USER_AGENT, 'Accept': 'application/rss+xml, application/xml'}


_NETWORK_ERRORS = (requests.RequestException, aiohttp.ClientError, ConnectionError, TimeoutError, socket.gaierror,
                   ssl.SSLError)


def _get(url: str, headers: dict[str, str], timeout: float) -> requests.Response:
    response = requests.get(url, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response


def get_json(url: str, timeout: float = 30) -> Any:
    """The JSON at `url`. Raises OSError (requests' errors are) when it can't be read, ValueError when it isn't JSON."""
    return _get(url, JSON_HEADERS, timeout).json()


def post_json(url: str, payload: Any, timeout: float = 30) -> Any:
    """The JSON a POST of `payload` to `url` answers with (Workday's job search). Raises like get_json."""
    response = requests.post(url, json=payload, headers=JSON_HEADERS, timeout=timeout)
    response.raise_for_status()
    return response.json()


def get_text(url: str, timeout: float = 30) -> str:
    """The page or feed at `url`, read as UTF-8 whatever the server calls it. Raises OSError when it can't be read."""
    return _get(url, _FEED_HEADERS, timeout).content.decode('utf-8', errors='replace')


def _is_public(address: str) -> bool:
    """True for an internet address: not this computer, the local network or another reserved range."""
    ip = ipaddress.ip_address(address.partition('%')[0])  # an IPv6 address can carry a "%eth0" zone
    return ip.is_global and not ip.is_multicast


def public_socket(addr_info: tuple[Any, Any, int, str, tuple[Any, ...]]) -> socket.socket:
    """The socket_factory of every aiohttp connector that opens posting links: refuses addresses that aren't public.

    Postings are written by strangers, and their links can redirect. This runs just before each connection, with the
    address the host name resolved to, so it covers redirects and public names that point at a private address."""
    family, kind, proto, _, sockaddr = addr_info
    if not _is_public(sockaddr[0]):
        raise OSError(errno.EACCES, f"refused: {sockaddr[0]} is not a public address")
    return socket.socket(family=family, type=kind, proto=proto)


def log_failure(log: logging.Logger, what: str, error: BaseException) -> None:
    """Warn that `what` failed. A network error is a line; anything else (a full disk, a bug) keeps its traceback."""
    network = isinstance(error, _NETWORK_ERRORS)
    log.warning("%s: %s: %s", what, type(error).__name__, error, exc_info=None if network else error)
