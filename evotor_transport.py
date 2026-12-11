"""Stage-aware HTTPS transport and bounded retry settings for Evotor GETs."""

import http.client
import math
import os
import socket
import time
import urllib.request
from contextvars import ContextVar
from dataclasses import dataclass


attempt_deadline = ContextVar("evotor_attempt_deadline", default=None)
network_phase = ContextVar("evotor_network_phase", default="open")


def _number(name, default, minimum, maximum, cast=float):
    try:
        value = cast(os.environ.get(name, default))
        if not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError
        return value
    except (ValueError, OverflowError):
        # Include only the setting name in the error.
        raise ValueError(name) from None


@dataclass(frozen=True)
class EvotorSettings:
    attempt_timeout: float
    sync_timeout: float
    max_attempts: int
    retry_delay: float
    max_delay: float

    @classmethod
    def from_environment(cls):
        return cls(
            _number("NEXUS_EVOTOR_ATTEMPT_TIMEOUT", 12, 0.5, 60),
            _number("NEXUS_EVOTOR_SYNC_TIMEOUT", 20, 1, 120),
            _number("NEXUS_EVOTOR_MAX_ATTEMPTS", 2, 1, 4, int),
            _number("NEXUS_EVOTOR_RETRY_BASE_DELAY", 0.25, 0, 5),
            _number("NEXUS_EVOTOR_RETRY_MAX_DELAY", 2, 0, 10),
        )

    def delay(self, failed_attempt):
        return min(self.max_delay, self.retry_delay * 2 ** (failed_attempt - 1))


def _remaining():
    deadline = attempt_deadline.get()
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


class EvotorHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = self._connect_socket

    def _connect_socket(self, address, timeout, source_address):
        network_phase.set("dns")
        _remaining()
        addresses = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
        _remaining()
        network_phase.set("tcp")
        last_error = None
        for index, (family, socktype, proto, _, sockaddr) in enumerate(addresses):
            sock = None
            try:
                remaining = _remaining()
                sock = socket.socket(family, socktype, proto)
                sock.settimeout(timeout if remaining is None else remaining / (len(addresses) - index))
                if source_address:
                    sock.bind(source_address)
                sock.connect(sockaddr)
                sock.settimeout(_remaining() or timeout)
                network_phase.set("tls")
                return sock
            except OSError as exc:
                if sock is not None:
                    sock.close()
                last_error = exc
        if last_error:
            raise last_error
        raise socket.gaierror(socket.EAI_NONAME, "No usable addresses")

    def _tunnel(self):
        network_phase.set("proxy_connect")
        self.sock.settimeout(_remaining() or self.timeout)
        super()._tunnel()
        network_phase.set("tls")
        self.sock.settimeout(_remaining() or self.timeout)

    def connect(self):
        super().connect()
        network_phase.set("http_headers")
        self.sock.settimeout(_remaining() or self.timeout)


class EvotorHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(EvotorHTTPSConnection, request, context=self._context)
