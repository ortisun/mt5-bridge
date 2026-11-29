"""The OpenBao client against a scripted transport: no socket is ever opened."""

import json

import pytest

from mt5_bridge.openbao import (
    HttpRequest,
    HttpResponse,
    OpenBaoClient,
    OpenBaoError,
    OpenBaoSecretReader,
    OpenBaoSettings,
)
from mt5_bridge.secrets import SecretReader

ADDRESS = "https://bao.internal:8200"
TOKEN = "s.static-token-value"
ROLE_ID = "role-id-value"
SECRET_ID = "secret-id-value"
LOGIN_TOKEN = "s.approle-token-value"
PASSWORD = "hunter2-password"


class FakeTransport:
    """Records every request and answers with the scripted responses in order."""

    def __init__(self, *responses: HttpResponse) -> None:
        self._responses = list(responses)
        self.requests: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        return self._responses.pop(0)


def answer(status: int, payload: object) -> HttpResponse:
    return HttpResponse(status=status, body=json.dumps(payload).encode())


def secret(values: dict[str, object]) -> HttpResponse:
    return answer(200, {"data": {"data": values, "metadata": {"version": 1}}})


def login(token: str = LOGIN_TOKEN) -> HttpResponse:
    return answer(200, {"auth": {"client_token": token, "lease_duration": 3600}})


def token_settings(**overrides: object) -> OpenBaoSettings:
    env = {"MT5_BRIDGE_OPENBAO_ADDR": ADDRESS, "MT5_BRIDGE_OPENBAO_TOKEN": TOKEN}
    env.update({f"MT5_BRIDGE_OPENBAO_{key}": str(value) for key, value in overrides.items()})
    settings = OpenBaoSettings.from_env(env)
    assert settings is not None
    return settings


def approle_settings() -> OpenBaoSettings:
    return OpenBaoSettings(address=ADDRESS, role_id=ROLE_ID, secret_id=SECRET_ID)


# Settings


def test_no_address_means_no_openbao() -> None:
    assert OpenBaoSettings.from_env({}) is None
    assert OpenBaoSettings.from_env({"MT5_BRIDGE_OPENBAO_ADDR": "  "}) is None


def test_the_settings_come_from_their_variables_trimmed() -> None:
    settings = OpenBaoSettings.from_env(
        {
            "MT5_BRIDGE_OPENBAO_ADDR": f" {ADDRESS}/ \n",
            "MT5_BRIDGE_OPENBAO_MOUNT": "kv",
            "MT5_BRIDGE_OPENBAO_PREFIX": "team/bridge",
            "MT5_BRIDGE_OPENBAO_ROLE_ID": f"{ROLE_ID}\r\n",
            "MT5_BRIDGE_OPENBAO_SECRET_ID": f" {SECRET_ID} ",
            "MT5_BRIDGE_OPENBAO_CACERT": "C:/bridge/ca.pem",
            "MT5_BRIDGE_OPENBAO_NAMESPACE": "trading",
            "MT5_BRIDGE_OPENBAO_TIMEOUT_SECONDS": "2.5",
            "MT5_BRIDGE_OPENBAO_TOKEN": " ",
        }
    )

    assert settings == OpenBaoSettings(
        address=ADDRESS,
        mount="kv",
        prefix="team/bridge",
        token=None,
        role_id=ROLE_ID,
        secret_id=SECRET_ID,
        ca_cert="C:/bridge/ca.pem",
        namespace="trading",
        timeout_seconds=2.5,
    )


def test_blank_optional_variables_take_the_defaults() -> None:
    settings = token_settings(MOUNT=" ", PREFIX="", TIMEOUT_SECONDS=" ")

    assert (settings.mount, settings.prefix, settings.timeout_seconds) == (
        "secret",
        "mt5-bridge",
        5.0,
    )
    assert (settings.ca_cert, settings.namespace) == (None, None)


@pytest.mark.parametrize(
    "env",
    [
        {"MT5_BRIDGE_OPENBAO_ADDR": ADDRESS},
        {"MT5_BRIDGE_OPENBAO_ADDR": ADDRESS, "MT5_BRIDGE_OPENBAO_ROLE_ID": ROLE_ID},
        {"MT5_BRIDGE_OPENBAO_ADDR": ADDRESS, "MT5_BRIDGE_OPENBAO_SECRET_ID": SECRET_ID},
        {
            "MT5_BRIDGE_OPENBAO_ADDR": ADDRESS,
            "MT5_BRIDGE_OPENBAO_TOKEN": TOKEN,
            "MT5_BRIDGE_OPENBAO_ROLE_ID": ROLE_ID,
        },
    ],
    ids=["no credential", "role_id only", "secret_id only", "token with half an AppRole"],
)
def test_incomplete_credentials_are_refused(env: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        OpenBaoSettings.from_env(env)


@pytest.mark.parametrize(
    "address",
    [
        "bao.internal:8200",
        "ftp://bao.internal",
        "https://",
        "https://user:pw@bao.internal",
        "https://bao.internal?x=1",
        "https://bao.internal:notaport",
        "http://bao.internal:8200",
        "http://10.0.0.5:8200",
        "http://localhost.example.com",
    ],
)
def test_an_address_that_is_not_https_or_loopback_http_is_refused(address: str) -> None:
    with pytest.raises(ValueError) as refused:
        OpenBaoSettings.from_env(
            {"MT5_BRIDGE_OPENBAO_ADDR": address, "MT5_BRIDGE_OPENBAO_TOKEN": TOKEN}
        )

    assert TOKEN not in str(refused.value)
    assert "pw" not in str(refused.value)


@pytest.mark.parametrize(
    "address",
    ["http://127.0.0.1:8200", "http://[::1]:8200", "http://localhost:8200", "http://LOCALHOST"],
)
def test_plain_http_is_allowed_for_a_loopback_host(address: str) -> None:
    assert token_settings(ADDR=address).address == address


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "soon"])
def test_a_timeout_that_is_not_a_positive_number_is_refused(value: str) -> None:
    with pytest.raises(ValueError):
        token_settings(TIMEOUT_SECONDS=value)


@pytest.mark.parametrize("name", ["MOUNT", "PREFIX"])
@pytest.mark.parametrize("value", ["../sys", "a//b", "a b", "/abs", "%2e%2e"])
def test_a_mount_or_prefix_that_is_not_plain_segments_is_refused(name: str, value: str) -> None:
    with pytest.raises(ValueError):
        token_settings(**{name: value})


def test_repr_shows_no_credential() -> None:
    text = repr(OpenBaoSettings(address=ADDRESS, token=TOKEN, role_id=ROLE_ID, secret_id=SECRET_ID))

    assert ADDRESS in text
    for value in (TOKEN, ROLE_ID, SECRET_ID):
        assert value not in text


def test_secrets_are_the_configured_token_and_secret_id() -> None:
    assert token_settings().secrets() == frozenset({TOKEN})
    assert approle_settings().secrets() == frozenset({SECRET_ID})


# Authentication


def test_a_static_token_is_sent_with_the_namespace() -> None:
    transport = FakeTransport(secret({"login": "1"}))
    client = OpenBaoClient(token_settings(NAMESPACE="trading", TIMEOUT_SECONDS="3"), transport)

    client.read("accounts/demo")

    (request,) = transport.requests
    assert request.method == "GET"
    assert request.url == f"{ADDRESS}/v1/secret/data/mt5-bridge/accounts/demo"
    assert request.headers == {"X-Vault-Token": TOKEN, "X-Vault-Namespace": "trading"}
    assert request.body is None
    assert request.timeout == 3.0


def test_no_namespace_header_without_a_namespace() -> None:
    transport = FakeTransport(secret({"login": "1"}))

    OpenBaoClient(token_settings(), transport).read("terminal")

    assert transport.requests[0].headers == {"X-Vault-Token": TOKEN}


def test_approle_logs_in_once_and_reuses_the_token() -> None:
    transport = FakeTransport(login(), secret({"login": "1"}), secret({"login": "2"}))
    client = OpenBaoClient(approle_settings(), transport)

    assert client.read("terminal") == {"login": "1"}
    assert client.read("terminal") == {"login": "2"}

    first, second, third = transport.requests
    assert (first.method, first.url) == ("POST", f"{ADDRESS}/v1/auth/approle/login")
    assert "X-Vault-Token" not in first.headers
    assert first.headers["Content-Type"] == "application/json"
    assert first.body is not None
    assert json.loads(first.body) == {"role_id": ROLE_ID, "secret_id": SECRET_ID}
    assert second.headers["X-Vault-Token"] == LOGIN_TOKEN
    assert third.headers["X-Vault-Token"] == LOGIN_TOKEN


def test_a_403_with_approle_logs_in_again_once_and_retries_once() -> None:
    transport = FakeTransport(
        login("s.old"),
        answer(403, {"errors": ["permission denied"]}),
        login("s.new"),
        secret({"login": "1"}),
    )

    assert OpenBaoClient(approle_settings(), transport).read("terminal") == {"login": "1"}

    tokens = [request.headers.get("X-Vault-Token") for request in transport.requests]
    assert tokens == [None, "s.old", None, "s.new"]


def test_a_second_403_after_the_new_login_is_an_error() -> None:
    denied = answer(403, {"errors": ["permission denied"]})
    transport = FakeTransport(login("s.old"), denied, login("s.new"), denied)

    with pytest.raises(OpenBaoError, match="HTTP 403"):
        OpenBaoClient(approle_settings(), transport).read("terminal")

    assert len(transport.requests) == 4


def test_a_static_token_is_not_retried_on_403() -> None:
    transport = FakeTransport(answer(403, {"errors": ["permission denied"]}))

    with pytest.raises(OpenBaoError, match="HTTP 403"):
        OpenBaoClient(token_settings(), transport).read("terminal")

    assert len(transport.requests) == 1


def test_a_failed_login_names_no_credential() -> None:
    transport = FakeTransport(answer(400, {"errors": [f"invalid secret id {SECRET_ID}"]}))

    with pytest.raises(OpenBaoError) as failed:
        OpenBaoClient(approle_settings(), transport).read("terminal")

    message = str(failed.value)
    assert "AppRole login" in message and "HTTP 400" in message
    assert SECRET_ID not in message and ROLE_ID not in message


@pytest.mark.parametrize(
    "payload",
    [{"auth": None}, {"auth": {}}, {"auth": {"client_token": ""}}, ["not", "an", "object"]],
)
def test_a_login_answer_without_a_token_is_an_error(payload: object) -> None:
    transport = FakeTransport(answer(200, payload))

    with pytest.raises(OpenBaoError):
        OpenBaoClient(approle_settings(), transport).read("terminal")


# Reading


def test_read_returns_the_values_as_strings() -> None:
    transport = FakeTransport(
        HttpResponse(
            status=200,
            body=b'{"data": {"data": {"login": 12345, "password": "pw",'
            b' "leverage": 1.10, "hedging": false}}}',
        )
    )

    assert OpenBaoClient(token_settings(), transport).read("terminal") == {
        "login": "12345",
        "password": "pw",
        "leverage": "1.10",
        "hedging": "false",
    }


@pytest.mark.parametrize("value", [None, ["a"], {"nested": "x"}])
def test_a_non_scalar_value_is_an_error(value: object) -> None:
    transport = FakeTransport(secret({"login": value}))

    with pytest.raises(OpenBaoError, match="login"):
        OpenBaoClient(token_settings(), transport).read("terminal")


def test_read_of_a_missing_secret_is_none() -> None:
    transport = FakeTransport(answer(404, {"errors": []}))

    assert OpenBaoClient(token_settings(), transport).read("terminal") is None


@pytest.mark.parametrize("status", [400, 429, 500, 503, 301])
def test_a_non_2xx_answer_is_an_error_that_names_no_secret(status: int) -> None:
    body = {"errors": [f"token {TOKEN} secret_id {SECRET_ID} password {PASSWORD}"]}
    transport = FakeTransport(answer(status, body))

    with pytest.raises(OpenBaoError) as failed:
        OpenBaoClient(token_settings(), transport).read("terminal")

    message = str(failed.value)
    assert f"HTTP {status}" in message and "read" in message
    for value in (TOKEN, SECRET_ID, PASSWORD):
        assert value not in message


@pytest.mark.parametrize("body", [b"<html>", b"", b"\xff\xfe", b'{"data": {}}', b'{"data": 1}'])
def test_a_malformed_read_answer_is_an_error(body: bytes) -> None:
    transport = FakeTransport(HttpResponse(status=200, body=body))

    with pytest.raises(OpenBaoError):
        OpenBaoClient(token_settings(), transport).read("terminal")


@pytest.mark.parametrize(
    "path",
    ["", "/terminal", "terminal/", "a//b", "..", "../../sys/seal", "a/./b", "a b", "a%2fb", "a?b"],
)
def test_an_invalid_path_is_refused_before_any_request(path: str) -> None:
    transport = FakeTransport()
    client = OpenBaoClient(token_settings(), transport)

    with pytest.raises(ValueError):
        client.read(path)
    with pytest.raises(ValueError):
        client.list(path)

    assert transport.requests == []


# Listing


def test_list_returns_the_sorted_leaf_keys() -> None:
    transport = FakeTransport(answer(200, {"data": {"keys": ["zeta", "folder/", "alpha", "mid"]}}))

    assert OpenBaoClient(token_settings(), transport).list("accounts") == ("alpha", "mid", "zeta")

    (request,) = transport.requests
    assert request.method == "LIST"
    assert request.url == f"{ADDRESS}/v1/secret/metadata/mt5-bridge/accounts"


def test_list_of_a_missing_folder_is_empty() -> None:
    transport = FakeTransport(answer(404, {"errors": []}))

    assert OpenBaoClient(token_settings(), transport).list("accounts") == ()


@pytest.mark.parametrize(
    "payload", [{"data": {}}, {"data": {"keys": "alpha"}}, {"data": {"keys": [1]}}]
)
def test_a_malformed_list_answer_is_an_error(payload: object) -> None:
    transport = FakeTransport(answer(200, payload))

    with pytest.raises(OpenBaoError):
        OpenBaoClient(token_settings(), transport).list("accounts")


# The SecretReader


def test_the_secret_reader_delegates_to_the_client() -> None:
    transport = FakeTransport(
        secret({"login": "1", "password": "pw", "server": "Broker-DEMO"}),
        answer(200, {"data": {"keys": ["demo"]}}),
    )
    reader: SecretReader = OpenBaoSecretReader(OpenBaoClient(token_settings(), transport))

    assert reader.read("terminal") == {"login": "1", "password": "pw", "server": "Broker-DEMO"}
    assert isinstance(reader, OpenBaoSecretReader)
    assert reader.list("accounts") == ("demo",)
