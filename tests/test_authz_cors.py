"""Tests for CORS headers and API-key error mapping in the ``validated`` decorator.

Browsers refuse to expose a Lambda-proxy response unless the Lambda itself sets
``Access-Control-Allow-Origin`` (API Gateway ``cors: true`` only answers the OPTIONS
preflight). A Lambda that raises becomes a gateway 502 without any CORS headers, so
every failure that can be turned into a response must be one.

All AWS access is mocked; nothing here touches the network.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from pycommon.authz import CORS_HEADERS, setup_validated, validated
from pycommon.exceptions import (
    ClaimException,
    HTTPBadRequest,
    HTTPNotFound,
)

ACAO = "Access-Control-Allow-Origin"
OWNER_KEY_ID = "user@example.edu/ownerKey/1234"


def _allow_all(user, type, op, data):
    return lambda user, data: True


def _event(token="amp-invalid"):
    return {
        "headers": {"Authorization": f"Bearer {token}"},
        "body": "{}",
        "path": "/available_models",
    }


def _api_key_item(**overrides):
    item = {
        "apiKey": "amp-valid",
        "api_owner_id": OWNER_KEY_ID,
        "owner": "user@example.edu",
        "active": True,
        "accessTypes": ["full_access"],
        "account": {"id": "acct"},
        "rateLimit": {},
    }
    item.update(overrides)
    return item


@pytest.fixture(autouse=True)
def _validated_setup():
    setup_validated({}, _allow_all)


@pytest.fixture
def api_table():
    """Mock the API keys DynamoDB table; no real AWS client is created."""
    with (
        patch("pycommon.authz.boto3.resource") as resource,
        patch("pycommon.decorators.EnvVarTracker") as tracker_cls,
        patch("pycommon.metrics.get_usage_tracker") as get_tracker,
    ):
        tracker_cls.return_value.resolve_env_var.return_value = "mock-api-keys-table"
        get_tracker.return_value = MagicMock()
        table = MagicMock()
        table.query.return_value = {"Items": []}
        resource.return_value.Table.return_value = table
        yield table


def _handler(fn=None, **kwargs):
    @validated("read", **kwargs)
    def handler(event, context, user, name, data):
        return fn(data) if fn else {"ok": True}

    return handler


def _assert_cors(resp):
    assert resp["headers"][ACAO] == "*"


# --- the issue: unknown / rejected API keys must not crash the Lambda (502) ---


def test_unknown_api_key_returns_401_with_cors(api_table):
    api_table.query.return_value = {"Items": []}

    resp = _handler()(_event("amp-invalid"), {})

    assert resp["statusCode"] == 401
    _assert_cors(resp)
    assert "error" in json.loads(resp["body"])


def test_unknown_v1_api_key_returns_401_with_cors(api_table):
    api_table.query.return_value = {"Items": []}

    resp = _handler()(_event("amp-v1-not-a-real-key"), {})

    assert resp["statusCode"] == 401
    _assert_cors(resp)


def test_unknown_api_key_does_not_run_handler(api_table):
    called = []
    handler = _handler(lambda data: called.append(1))

    handler(_event("amp-invalid"), {})

    assert called == []


@pytest.mark.parametrize(
    "item",
    [
        _api_key_item(active=False),
        _api_key_item(expirationDate="2000-01-01"),
        _api_key_item(accessTypes=[]),
    ],
    ids=["inactive", "expired", "no-access"],
)
def test_rejected_api_key_returns_403_with_cors(api_table, item):
    api_table.query.return_value = {"Items": [item]}

    resp = _handler()(_event("amp-valid"), {})

    assert resp["statusCode"] == 403
    _assert_cors(resp)
    assert "API key" in json.loads(resp["body"])["error"]


def test_api_key_with_unknown_owner_type_returns_401_with_cors(api_table):
    api_table.query.return_value = {
        "Items": [_api_key_item(api_owner_id="user@example.edu/bogusKey/1")]
    }

    resp = _handler()(_event("amp-valid"), {})

    assert resp["statusCode"] == 401
    _assert_cors(resp)


def test_valid_api_key_still_succeeds(api_table):
    api_table.query.return_value = {"Items": [_api_key_item()]}
    with (
        patch("pycommon.authz.is_rate_limited", return_value=(False, "")),
        patch("pycommon.authz._parse_and_validate", return_value=["/x", {}]),
    ):
        resp = _handler()(_event("amp-valid"), {})

    assert resp["statusCode"] == 200
    assert json.loads(resp["body"]) == {"ok": True}
    _assert_cors(resp)


def test_malformed_api_key_record_is_a_server_error_not_a_401(api_table):
    """A KeyError is a LookupError subclass; it must not be reported as a bad key."""
    item = _api_key_item()
    del item["account"]  # api_claims reads item["account"]["id"]
    api_table.query.return_value = {"Items": [item]}
    with patch("pycommon.authz.is_rate_limited", return_value=(False, "")):
        resp = _handler()(_event("amp-valid"), {})

    assert resp["statusCode"] == 500
    _assert_cors(resp)


def test_dynamodb_failure_during_key_lookup_is_a_500_with_cors(api_table):
    api_table.query.side_effect = RuntimeError("dynamodb unavailable")

    resp = _handler()(_event("amp-valid"), {})

    assert resp["statusCode"] == 500
    _assert_cors(resp)


# --- CORS headers on every response built by the decorator ---


@patch("pycommon.authz._parse_and_validate", return_value=["/x", {"a": 1}])
@patch("pycommon.authz.get_claims")
def test_success_response_has_cors(mock_claims, _pv):
    mock_claims.return_value = {
        "username": "u",
        "account": "a",
        "allowed_access": ["full_access"],
        "rate_limit": {},
    }
    with patch("pycommon.metrics.get_usage_tracker"):
        resp = _handler()(_event("jwt-token"), {})

    assert resp["statusCode"] == 200
    assert json.loads(resp["body"]) == {"ok": True}
    _assert_cors(resp)


@patch("pycommon.authz._parse_and_validate", return_value=["/x", {}])
@patch("pycommon.authz.get_claims")
@pytest.mark.parametrize(
    "exc,status",
    [(HTTPBadRequest("bad"), 400), (HTTPNotFound("nope"), 404)],
)
def test_http_exception_response_has_cors(mock_claims, _pv, exc, status):
    mock_claims.return_value = {
        "username": "u",
        "account": "a",
        "allowed_access": ["full_access"],
        "rate_limit": {},
    }

    def boom(data):
        raise exc

    with patch("pycommon.metrics.get_usage_tracker"):
        resp = _handler(boom)(_event("jwt-token"), {})

    assert resp["statusCode"] == status
    _assert_cors(resp)


@patch("pycommon.authz.get_claims", side_effect=ClaimException("bad jwt"))
def test_claim_exception_response_has_cors(_claims):
    with patch("pycommon.metrics.get_usage_tracker"):
        resp = _handler()(_event("jwt-token"), {})

    assert resp["statusCode"] == 401
    _assert_cors(resp)
    assert "error" in json.loads(resp["body"])


def test_missing_authorization_header_has_cors():
    with patch("pycommon.metrics.get_usage_tracker"):
        resp = _handler()({"headers": {}, "body": "{}"}, {})

    assert resp["statusCode"] == 401
    _assert_cors(resp)


@patch("pycommon.authz._parse_and_validate", return_value=["/x", {}])
@patch("pycommon.authz.get_claims")
def test_unexpected_error_returns_json_500_with_cors(mock_claims, _pv):
    mock_claims.return_value = {
        "username": "u",
        "account": "a",
        "allowed_access": ["full_access"],
        "rate_limit": {},
    }

    def boom(data):
        raise ValueError("secret internal detail")

    with patch("pycommon.metrics.get_usage_tracker"):
        resp = _handler(boom)(_event("jwt-token"), {})

    assert resp["statusCode"] == 500
    _assert_cors(resp)
    body = json.loads(resp["body"])
    assert body == {"error": "Internal server error"}
    assert "secret internal detail" not in resp["body"]


@patch("pycommon.authz._parse_and_validate", return_value=["/x", {}])
@patch("pycommon.authz.get_claims")
def test_unexpected_handler_keyerror_is_500_not_401(mock_claims, _pv):
    mock_claims.return_value = {
        "username": "u",
        "account": "a",
        "allowed_access": ["full_access"],
        "rate_limit": {},
    }

    def boom(data):
        return {}["missing"]

    with patch("pycommon.metrics.get_usage_tracker"):
        resp = _handler(boom)(_event("jwt-token"), {})

    assert resp["statusCode"] == 500
    _assert_cors(resp)


@patch("pycommon.authz._parse_and_validate", return_value=["/x", {}])
@patch("pycommon.authz.get_claims")
def test_unexpected_error_is_still_tracked_as_failure(mock_claims, _pv):
    mock_claims.return_value = {
        "username": "u",
        "account": "a",
        "allowed_access": ["full_access"],
        "rate_limit": {},
    }
    tracker = MagicMock()
    tracker.start_tracking.return_value = {"t": 1}

    def boom(data):
        raise ValueError("x")

    with patch("pycommon.metrics.get_usage_tracker", return_value=tracker):
        resp = _handler(boom)(_event("jwt-token"), {})

    assert resp["statusCode"] == 500
    kwargs = tracker.end_tracking.call_args[1]
    assert kwargs["error_type"] == "ValueError"
    assert kwargs["result"]["statusCode"] == 500
    assert tracker.record_metrics.called


def test_cors_headers_constant_matches_preflight_origin():
    assert CORS_HEADERS == {ACAO: "*"}
