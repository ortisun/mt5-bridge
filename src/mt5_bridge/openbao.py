"""A small client for OpenBao, where the bridge reads MT5 account credentials.

OpenBao is the open-source fork of HashiCorp Vault and keeps its HTTP API, so
this module speaks the Vault API: a KV v2 secrets engine read through
``/v1/{mount}/data/...`` and listed through ``/v1/{mount}/metadata/...``.
It depends on nothing outside the standard library: a secret store client is
on the path of every terminal login and must not pull a dependency tree in.

Only how to reach OpenBao comes from the environment (plan §112, ADR-079):
the address, the mount, the prefix and either a token or an AppRole
``role_id``/``secret_id``. The credentials themselves stay in OpenBao. No
message raised here carries a token, a ``secret_id`` or a secret's value, and
``OpenBaoSettings.secrets`` gives the log redaction what it must hide.

Every request goes through a ``Transport`` callable, so a test scripts the
answers and never opens a socket.
"""

import json
import re
import ssl
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from math import isfinite
from typing import cast
from urllib.parse import urlsplit

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_SEGMENT = re.compile(r"[A-Za-z0-9._-]+")


class OpenBaoError(Exception):
    """OpenBao could not be reached or gave an answer the bridge cannot use.

    The message names the operation and the HTTP status only: an OpenBao
    error body can echo the request, so it is never copied into the message.
    """


def _segments(path: str, what: str) -> tuple[str, ...]:
    """The path's segments, refusing anything that could leave the prefix.

    Each segment is a plain name, so ``..``, an empty segment or a percent
    escape cannot reach another mount or another engine's endpoint.
    """
    segments = tuple(path.split("/"))
    for segment in segments:
        if segment in {".", ".."} or _SEGMENT.fullmatch(segment) is None:
            raise ValueError(f"invalid OpenBao {what}: segments must match [A-Za-z0-9._-]+")
    return segments


def _check_address(address: str) -> str:
    """The address without its trailing slash, refused unless it is http(s).

    Plain ``http`` is accepted only for a loopback host: a token or a
    ``secret_id`` must never cross the network in clear. The address is not
    echoed in the message, since a malformed one may carry user information.
    """
    parts = urlsplit(address)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("MT5_BRIDGE_OPENBAO_ADDR must be an http(s) URL without credentials")
    try:
        _ = parts.port
    except ValueError:
        raise ValueError("MT5_BRIDGE_OPENBAO_ADDR has an invalid port") from None
    if parts.scheme == "http" and parts.hostname not in _LOOPBACK_HOSTS:
        raise ValueError("MT5_BRIDGE_OPENBAO_ADDR must use https unless the host is loopback")
    return address.rstrip("/")


@dataclass(frozen=True, slots=True)
class OpenBaoSettings:
    """Where OpenBao is and how the bridge authenticates to it.

    A static ``token`` wins over AppRole when both are set. The token, the
    ``role_id`` and the ``secret_id`` are kept out of ``repr`` so a settings
    object in a log line or a traceback shows no credential.
    """

    address: str
    mount: str = "secret"
    prefix: str = "mt5-bridge"
    token: str | None = field(default=None, repr=False)
    role_id: str | None = field(default=None, repr=False)
    secret_id: str | None = field(default=None, repr=False)
    ca_cert: str | None = None
    namespace: str | None = None
    timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "address", _check_address(self.address))
        _segments(self.mount, "mount")
        _segments(self.prefix, "prefix")
        if (self.role_id is None) != (self.secret_id is None):
            raise ValueError("OpenBao AppRole needs both a role_id and a secret_id")
        if self.token is None and self.role_id is None:
            raise ValueError("OpenBao needs a token or an AppRole role_id and secret_id")
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("OpenBao timeout must be a positive number of seconds")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> OpenBaoSettings | None:
        """The settings, or ``None`` when no OpenBao address is configured.

        Values are trimmed and a blank variable counts as unset, the same
        rule as ``secrets.EnvironmentSecretReader``.
        """

        def value(name: str) -> str | None:
            return env.get(f"MT5_BRIDGE_OPENBAO_{name}", "").strip() or None

        address = value("ADDR")
        if address is None:
            return None
        timeout = value("TIMEOUT_SECONDS")
        return cls(
            address=address,
            mount=value("MOUNT") or "secret",
            prefix=value("PREFIX") or "mt5-bridge",
            token=value("TOKEN"),
            role_id=value("ROLE_ID"),
            secret_id=value("SECRET_ID"),
            ca_cert=value("CACERT"),
            namespace=value("NAMESPACE"),
            timeout_seconds=5.0 if timeout is None else float(timeout),
        )

    def secrets(self) -> frozenset[str]:
        """The configured token and ``secret_id``, for the log redaction."""
        return frozenset(value for value in (self.token, self.secret_id) if value)


@dataclass(frozen=True, slots=True)
class HttpRequest:
    method: str
    url: str
    headers: Mapping[str, str] = field(repr=False)
    body: bytes | None = field(repr=False)
    timeout: float


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    body: bytes = field(repr=False)


Transport = Callable[[HttpRequest], HttpResponse]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses redirects: urllib would resend ``X-Vault-Token`` to any host."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def urllib_transport(ca_cert: str | None) -> Transport:
    """A transport on ``urllib.request`` that verifies TLS against ``ca_cert``.

    An HTTP error status comes back as an ``HttpResponse`` so the client
    decides what it means; only a failure to talk to OpenBao raises. Redirects
    are not followed and the environment's proxy settings are ignored, so the
    token goes to the configured address and nowhere else.
    """
    context = ssl.create_default_context(cafile=ca_cert)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=context),
        _NoRedirect(),
    )

    def send(request: HttpRequest) -> HttpResponse:
        prepared = urllib.request.Request(
            request.url,
            data=request.body,
            headers=dict(request.headers),
            method=request.method,
        )
        try:
            with opener.open(prepared, timeout=request.timeout) as response:
                return HttpResponse(status=int(response.status), body=response.read())
        except urllib.error.HTTPError as error:
            with error:
                return HttpResponse(status=error.code, body=error.read())
        except (urllib.error.URLError, OSError) as error:
            raise OpenBaoError(
                f"OpenBao {request.method} request failed: {type(error).__name__}"
            ) from None

    return send


def _parse(body: bytes, operation: str) -> object:
    # Decimal keeps a number's text as written, so "1.10" stays "1.10".
    try:
        return cast(object, json.loads(body, parse_float=Decimal))
    except ValueError:
        raise OpenBaoError(f"OpenBao {operation} answer is not JSON") from None


def _object(value: object, operation: str, name: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise OpenBaoError(f"OpenBao {operation} answer has no object {name!r}")
    return cast(dict[str, object], value)


def _answer(body: bytes, operation: str, *names: str) -> Mapping[str, object]:
    """The JSON object at ``names`` in the answer, e.g. ``data.data`` for a KV v2 read."""
    current = _object(_parse(body, operation), operation, "root")
    for depth, name in enumerate(names, start=1):
        current = _object(current.get(name), operation, ".".join(names[:depth]))
    return current


def _scalar(value: object, operation: str, key: str) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str | int | Decimal):
        return str(value)
    raise OpenBaoError(f"OpenBao {operation} answer has a non-scalar value for key {key!r}")


class OpenBaoClient:
    """Reads and lists a KV v2 engine under ``{mount}/{prefix}``.

    With AppRole the client logs in on first use and caches the token; a 403
    means the token expired or was revoked, so it logs in again once and
    retries the request once. A static token is the operator's to renew, so
    a 403 with it is an error. Safe to share between threads.
    """

    def __init__(self, settings: OpenBaoSettings, transport: Transport | None = None) -> None:
        self._settings = settings
        self._transport = transport if transport is not None else urllib_transport(settings.ca_cert)
        self._lock = threading.Lock()
        self._token = settings.token

    def read(self, path: str) -> dict[str, str] | None:
        """The secret's fields as strings, or ``None`` when it does not exist."""
        url = self._url("data", _segments(path, "path"))
        response = self._authorised("GET", url)
        if response.status == 404:
            return None
        self._check(response, "read")
        data = _answer(response.body, "read", "data", "data")
        return {key: _scalar(value, "read", key) for key, value in data.items()}

    def list(self, path: str) -> tuple[str, ...]:
        """The leaf keys under ``path``, sorted; sub-folders are left out."""
        url = self._url("metadata", _segments(path, "path"))
        response = self._authorised("LIST", url)
        if response.status == 404:
            return ()
        self._check(response, "list")
        data = _answer(response.body, "list", "data")
        keys = data.get("keys")
        if not isinstance(keys, list):
            raise OpenBaoError("OpenBao list answer has no list 'data.keys'")
        leaves: list[str] = []
        for key in cast(list[object], keys):
            if not isinstance(key, str):
                raise OpenBaoError("OpenBao list answer has a non-string key")
            if not key.endswith("/"):
                leaves.append(key)
        return tuple(sorted(leaves))

    def _url(self, kind: str, segments: tuple[str, ...]) -> str:
        settings = self._settings
        return "/".join((settings.address, "v1", settings.mount, kind, settings.prefix, *segments))

    def _headers(self, token: str | None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if token is not None:
            headers["X-Vault-Token"] = token
        if self._settings.namespace is not None:
            headers["X-Vault-Namespace"] = self._settings.namespace
        return headers

    def _send(
        self, method: str, url: str, token: str | None, body: bytes | None = None
    ) -> HttpResponse:
        headers = self._headers(token)
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = HttpRequest(
            method=method,
            url=url,
            headers=headers,
            body=body,
            timeout=self._settings.timeout_seconds,
        )
        return self._transport(request)

    def _authorised(self, method: str, url: str) -> HttpResponse:
        token = self._current_token()
        response = self._send(method, url, token)
        if response.status == 403 and self._settings.token is None:
            response = self._send(method, url, self._renewed_token(token))
        return response

    def _current_token(self) -> str:
        with self._lock:
            if self._token is None:
                self._token = self._login()
            return self._token

    def _renewed_token(self, rejected: str) -> str:
        """A fresh AppRole token, unless another thread already replaced ``rejected``."""
        with self._lock:
            if self._token is None or self._token == rejected:
                self._token = None
                self._token = self._login()
            return self._token

    def _login(self) -> str:
        settings = self._settings
        body = json.dumps({"role_id": settings.role_id, "secret_id": settings.secret_id})
        url = f"{settings.address}/v1/auth/approle/login"
        response = self._send("POST", url, None, body.encode())
        self._check(response, "AppRole login")
        auth = _answer(response.body, "AppRole login", "auth")
        token = auth.get("client_token")
        if not isinstance(token, str) or not token:
            raise OpenBaoError("OpenBao AppRole login answer has no 'auth.client_token'")
        return token

    @staticmethod
    def _check(response: HttpResponse, operation: str) -> None:
        if not 200 <= response.status < 300:
            raise OpenBaoError(f"OpenBao {operation} failed: HTTP {response.status}")


class OpenBaoSecretReader:
    """A ``secrets.SecretReader`` backed by OpenBao, for ``main.boot`` to read through."""

    def __init__(self, client: OpenBaoClient) -> None:
        self._client = client

    def read(self, path: str) -> Mapping[str, str] | None:
        return self._client.read(path)

    def list(self, path: str) -> tuple[str, ...]:
        return self._client.list(path)


__all__ = [
    "HttpRequest",
    "HttpResponse",
    "OpenBaoClient",
    "OpenBaoError",
    "OpenBaoSecretReader",
    "OpenBaoSettings",
    "Transport",
    "urllib_transport",
]
