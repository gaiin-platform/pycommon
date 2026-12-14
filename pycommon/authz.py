"""authz.py

This module provides utilities and functions for performing authorization checks
across various projects. It centralizes the logic for determining user permissions
and access control, ensuring consistency and security throughout the codebase.

The module is designed to be extensible and reusable, allowing for integration
with different authentication and authorization systems.

Copyright (c) 2025 Vanderbilt University
Authors: Jules White, Allen Karns, Karely Rodriguez, Max Moundas, Sam Hays
"""

import json
import os
import re
from datetime import datetime
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Tuple

import boto3
import jwt
import requests
from boto3.dynamodb.conditions import Key
from dotenv import load_dotenv
from jsonschema import SchemaError
from jsonschema import validate as json_validate
from jsonschema.exceptions import ValidationError
from requests import Response

from pycommon.api_utils import TokenV1
from pycommon.const import NO_RATE_LIMIT, UNLIMITED, APIAccessType
from pycommon.dal.providers.aws.resource_perms import DynamoDBOperation
from pycommon.decorators import required_env_vars
from pycommon.encoders import CustomPydanticJSONEncoder
from pycommon.exceptions import (
    ClaimException,
    HTTPBadRequest,
    HTTPException,
    HTTPUnauthorized,
    UnknownApiUserException,
)
from pycommon.logger import getLogger
from pycommon.lzw import is_lzw_compressed_format, lzw_uncompress

logger = getLogger("authz")

ALGORITHMS = ["RS256"]

# API Gateway's ``cors: true`` only answers the OPTIONS preflight. For Lambda-proxy
# integrations the function must put CORS headers on the real response itself, or
# browsers will refuse to expose it. Matches the preflight's Allow-Origin value;
# requests authenticate with a bearer token (no cookies), so "*" is safe here.
CORS_HEADERS: Dict[str, str] = {"Access-Control-Allow-Origin": "*"}

# PyJWT errors that mean "the signature was fine but a claim was not acceptable"
_JWT_CLAIM_ERRORS = (
    jwt.InvalidIssuerError,
    jwt.InvalidAudienceError,
    jwt.MissingRequiredClaimError,
    jwt.ImmatureSignatureError,
    jwt.InvalidIssuedAtError,
)

# used to minimize the number of calls to OAuth issuer for JWKS
JWKS_CACHE_TTL = 60 * 5  # 5 minutes
JWKS_CACHE_TIME = None

# Globals needed by this file
load_dotenv(dotenv_path=".env.local")

# Global state for validation (similar to ops.py pattern)
_validate_rules: Optional[Dict[str, Any]] = None
_permission_checker: Optional[Callable] = None
_access_types: Optional[List[str]] = [APIAccessType.FULL_ACCESS.value]


def setup_validated(
    validate_rules: Dict[str, Any],
    permission_checker: Callable,
):
    """
    Setup validation rules and permission checker for the validated decorator.

    Args:
        validate_rules: Dictionary containing validation rules for operations
        permission_checker: Function to check permissions, should accept
                          (user, type, op, data) and return a callable that
                          accepts (user, data)
    """
    global _validate_rules, _permission_checker
    _validate_rules = validate_rules
    _permission_checker = permission_checker


def set_validate_rules(validate_rules: Dict[str, Any]):
    """
    Set validation rules for the validated decorator.

    Args:
        validate_rules: Dictionary containing validation rules for operations
    """
    global _validate_rules
    _validate_rules = validate_rules


def set_permission_checker(permission_checker: Callable):
    """
    Set permission checker for the validated decorator.

    Args:
        permission_checker: Function to check permissions, should accept
                          (user, type, op, data) and return a callable that
                          accepts (user, data)
    """
    global _permission_checker
    _permission_checker = permission_checker


def add_api_access_types(access_types: List[str]):
    """
    Set the access types for the validated decorator.

    Args:
        access_types: List of access types to set.
    """
    global _access_types
    _access_types += access_types


def get_jwks_for_url(oauth_issuer_base_url: str, fail_open: bool = True) -> dict:
    """Retrieve the JSON Web Key Set (JWKS) from the OAuth issuer.

    Note that this function is memoized and will cache the result for
    subsequent calls with the same issuer URL. The cache is invalidated
    every 5 minutes to reduce stale keys being available.

    We provide a "fail_closed" or "fail_open" mechanism here. If the
    JWKS cannot be retrieved and the "fail_open" parameter is set to True,
    the function will return the matching from the cache if available,
    otherwise it will raise an exception. If "fail_open" is False, the
    function will raise an exception if the JWKS cannot be retrieved.

    The fail_open is defaulted to True because we assume that an outage of
    the OAuth issuer should not take down the entire system and likely does
    not represent some kind of token revocation or similar security action.
    It would be safer to default to False and that is a call the deploying
    system should make.

    Args:
        oauth_issuer_base_url (str): The base URL of the OAuth issuer.
        fail_open (bool): Whether to fail open (True) or closed (False)

    Returns:
        dict: The JWKS retrieved from the issuer.

    Raises:
        ClaimException: If the JWKS cannot be retrieved or is invalid.
    """
    jwks = None
    try:
        global JWKS_CACHE_TIME
        # start by getting the cache if it exists
        jwks = _get_jwks_for_url(oauth_issuer_base_url, fail_open)
        # if its been too long since we snagged an updated jwks
        if (
            JWKS_CACHE_TIME is None
            or (datetime.now() - JWKS_CACHE_TIME).total_seconds() > JWKS_CACHE_TTL
        ):
            _get_jwks_for_url.cache_clear()
            # this'll update the cache and return the new version
            jwks = _get_jwks_for_url(oauth_issuer_base_url, fail_open)
            # restart the cache timer
            JWKS_CACHE_TIME = datetime.now()
        return jwks
    except requests.exceptions.ConnectionError:
        # if we reach this point, we've tried to get a new JWKS but the
        # endpoint is unreachable. So we take our fail open/closed logic
        # into account.
        if fail_open:
            if jwks is not None:
                return jwks
        raise ClaimException(f"JWKS endpoint unreachable. fail_open = {fail_open}")


@lru_cache(maxsize=1)
def _get_jwks_for_url(oauth_issuer_base_url: str, fail_open: bool) -> dict:
    """Retrieve the JSON Web Key Set (JWKS) from the OAuth issuer.

    This is the private implementation that is cached and actually
    retrieves the JWKS.

    Args:
        kid (str): The key ID to retrieve the JWKS for.

    Returns:
        dict: The JWKS for the specified key ID.
    """
    jwks_url: str = f"{oauth_issuer_base_url}/.well-known/jwks.json"

    try:
        jwks_response: Response = requests.get(jwks_url)
        if not jwks_response.ok:
            raise ClaimException(
                f"Failed to retrieve JWKS from {jwks_url}, status code: {jwks_response.status_code}"  # noqa: E501
            )
        jwks_data: dict = jwks_response.json()
        return jwks_data
    except json.JSONDecodeError as e:
        logger.error(f"Error decoding JSON response from JWKS: {e}")
        raise ClaimException("Invalid JWKS response")


def _jwk_to_public_key(jwk: Dict[str, Any]) -> Any:
    """Convert a JWKS entry into an RS256 public key usable by ``jwt.decode``."""
    return jwt.PyJWK.from_dict(jwk, algorithm="RS256").key


@required_env_vars(
    {
        "ACCOUNTS_DYNAMO_TABLE": [
            DynamoDBOperation.GET_ITEM
        ],  # DynamoDB table for user accounts
        "COGNITO_USERS_DYNAMODB_TABLE": [
            DynamoDBOperation.GET_ITEM
        ],  # DynamoDB table for cognito users
    }
)
def get_claims(token: str) -> dict:
    """Retrieve and validate claims from a JSON Web Token (JWT).

    This function decodes a JWT, validates it against the JWKS (JSON Web Key Set)
    retrieved from the OAuth issuer, and retrieves user claims. It also determines
    the user's default account and allowed access types.

    Args:
        token (str): The JWT access token to validate and decode.

    Returns:
        dict: A dictionary containing the user's claims, including:
            - `username` (str): The validated username.
            - `account` (str): The user's default account.
            - `allowed_access` (list): A list of allowed access types.

    Raises:
        ClaimException: If the token is invalid, the JWKS cannot be retrieved,
                        the RSA key for the token is not found, or the user's
                        claims cannot be validated.
    """

    # https://cognito-idp.<Region>.amazonaws.com/<userPoolId>/.well-known/jwks.json

    if token is None or not isinstance(token, str):
        logger.error("No valid access token found.")
        raise ClaimException("No Valid Access Token Found")

    # Guaranteed by required_env_vars decorator
    oauth_issuer_base_url: str = os.getenv("OAUTH_ISSUER_BASE_URL")  # type: ignore
    oauth_audience: str = os.getenv("OAUTH_AUDIENCE")  # type: ignore
    accounts_table_name: str = os.getenv("ACCOUNTS_DYNAMO_TABLE")  # type: ignore

    idp_prefix: str = (os.getenv("IDP_PREFIX") or "").lower()

    # Try to get the jwks here and fail otherwise
    jwks_data = get_jwks_for_url(oauth_issuer_base_url, fail_open=True)
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as e:
        # Malformed JWT (bad base64, missing header, etc.) — return 401, not 502
        logger.error(f"Malformed JWT header: {e}")
        raise ClaimException("Invalid JWT token: malformed header")

    # This datastructure is:
    # { "keys": [ {}, {}, ... ] }
    rsa_key: Optional[dict] = None
    for key in jwks_data.get("keys", []):
        if key.get("kid") == header.get("kid"):
            rsa_key = key
            break

    if not rsa_key:
        logger.error(f"No RSA key found for kid: {header.get('kid')}")
        raise ClaimException("No valid RSA key found in JWKS")

    # Finally, decode
    try:
        # The key is pinned to RS256 so a JWKS entry can never be used with a
        # different algorithm (e.g. as an HMAC secret).
        signing_key = _jwk_to_public_key(rsa_key)
        # Audience is checked manually below: Cognito ACCESS tokens carry no
        # 'aud' claim, and PyJWT would reject them if an audience were passed.
        payload = jwt.decode(
            token,
            signing_key,
            algorithms=ALGORITHMS,
            issuer=oauth_issuer_base_url,
            options={"verify_aud": False},
        )
    except jwt.ExpiredSignatureError as e:
        logger.error(f"JWT token has expired: {e}")
        raise ClaimException("JWT token has expired")
    except _JWT_CLAIM_ERRORS as e:
        logger.error(f"JWT claims error: {e}")
        raise ClaimException("Invalid JWT claims")
    except jwt.PyJWTError as e:
        logger.error(f"JWT decoding error: {e}")
        raise ClaimException("Invalid JWT token")

    # If the token carries an 'aud' claim, it must include our audience.
    token_aud = payload.get("aud")
    if token_aud is not None:
        audiences = [token_aud] if isinstance(token_aud, str) else list(token_aud)
        if oauth_audience not in audiences:
            logger.error(f"JWT audience mismatch: expected '{oauth_audience}'")
            raise ClaimException("Invalid JWT claims")

    # Cognito ACCESS tokens omit the 'aud' claim, so audience validation above is
    # skipped for them.  Enforce that only access tokens — not id tokens or custom
    # tokens — are accepted here.  Id tokens carry 'token_use: id' and would
    # otherwise pass signature/issuer checks even though they should never be
    # used as API bearer credentials.
    if payload.get("token_use") is not None and payload.get("token_use") != "access":
        logger.error(
            f"JWT token_use rejected: expected 'access', "
            f"got '{payload.get('token_use')}'"
        )
        raise ClaimException("Invalid JWT token: token_use must be 'access'")

    logger.debug(f"IDP_PREFIX from env: {idp_prefix}")
    logger.debug(f"Original username: {payload.get('username')}")

    from pycommon.dal import DAL, Backend

    dal = DAL(Backend.AWS)
    user = None

    if payload.get("immutable_id"):
        logger.info(f"Using immutable_id for user: {payload['immutable_id']}")
        user = payload["immutable_id"]
    elif payload.get("sub"):
        try:
            dal.User.get_by_user_id(user_id=payload["sub"])
            user = payload["sub"]
            logger.info(f"Using sub for user: {user}")
        except Exception as e:
            # Check error type by class name for compatibility
            error_type = type(e).__name__

            if error_type == "NotFound":
                # User not found in cognito table - expected for some users
                logger.debug(
                    f"Sub {payload['sub']} not found in cognito table, "
                    "falling back to username"
                )
            elif error_type == "PermissionDenied" or "AccessDenied" in str(e):
                # Permission denied - IAM policy issue
                logger.error(
                    f"Permission denied looking up sub {payload['sub']}: {e}, "
                    "falling back to username. Check IAM policy for "
                    "COGNITO_USERS_DYNAMODB_TABLE access."
                )
            else:
                # Other unexpected errors (connection, etc.)
                logger.warning(
                    f"Unexpected error looking up sub {payload['sub']}: "
                    f"{error_type}: {e}, falling back to username",
                    exc_info=True,
                )

    # If sub not found, fallback to old IDP prefix username logic
    if not user:
        user = payload["username"]
        if len(idp_prefix) > 0 and user.startswith(idp_prefix + "_"):
            user = user.split(idp_prefix + "_", 1)[1]
            logger.info(f"User matched IDP prefix pattern, updated to: {user}")

    dynamodb = boto3.resource("dynamodb")
    table = dynamodb.Table(accounts_table_name)
    account: Optional[str] = None
    rate_limit: Optional[dict] = NO_RATE_LIMIT
    response = table.get_item(Key={"user": user})
    if "Item" not in response:
        logger.warning(f"User {user} has no accounts")

    accounts: List[dict] = response.get("Item", {}).get("accounts", [])
    for acct in accounts:
        # isDefault is optional in a saved account list (only id + name are required).
        if acct.get("isDefault"):
            account = acct["id"]
            if acct.get("rateLimit"):
                rate_limit = acct["rateLimit"]

    if not account:
        logger.warning("Setting account to general_account")
        account = "general_account"

    payload["account"] = account
    payload["rate_limit"] = rate_limit
    payload["username"] = user
    # Here we can established the allowed access according to the feature
    # flags in the future. For now it is set to full_access, which says they
    # can do the operation upon entry of the validated function
    # current access types include: asssistants, share, dual_embedding,
    # chat, file_upload
    payload["allowed_access"] = [APIAccessType.FULL_ACCESS.value]
    return payload


def _validate_data(
    name: str,
    op: str,
    data: Dict[str, Any],
    api_accessed: bool,
    validator_rules: Dict[str, Any],
) -> None:
    """Validate the input data against a JSON schema.

    Args:
        name (str): The name of the operation.
        op (str): The operation being performed.
        data (dict): The input data to validate.
        api_accessed (bool): Whether the API is being accessed.
        validator_rules (dict): The validation rules.

    Raises:
        ValidationError: If the data does not conform to the schema.
    """
    logger.debug(
        f"_validate_data called with name={name}, op={op}, api_accessed={api_accessed}"
    )

    validator: dict = validator_rules.get(
        "api_validators" if api_accessed else "validators", None
    )
    logger.debug(
        f"Using {'api_validators' if api_accessed else 'validators'} from rules"
    )

    if not validator:
        logger.error("No validator found, raising ValidationError")
        raise ValidationError("No validator found for the operation")

    if name in validator and op in validator[name]:
        logger.debug(f"Found validator for {name}/{op}")
        schema: dict = validator[name][op]
        # Always check for compressed data first, regardless of schema
        if "data" in data and is_lzw_compressed_format(data["data"]):
            logger.debug("Compressed data detected in data['data'], decompressing...")
            try:
                decompressed = lzw_uncompress(data["data"])
                data["data"] = decompressed
                logger.debug(
                    f"Data decompressed successfully. Type: \
                    {type(decompressed).__name__}"
                )
            except Exception as e:
                logger.error(f"Failed to decompress data['data']: {e}")
                raise ValidationError(f"Failed to decompress data: {e}")

        if schema != {}:
            validate_data = data["data"]
        else:
            validate_data = data

        logger.debug(f"Validating data of type: {type(validate_data).__name__}")
        logger.debug(
            f"Original data['data'] type: {type(data.get('data', 'N/A')).__name__}"
        )
        logger.debug(f"Schema empty: {schema == {}}")
        try:
            json_validate(instance=validate_data, schema=schema)
            logger.debug("JSON validation passed")
        except ValidationError as e:
            logger.error(f"JSON validation failed: {e.message}")
            logger.debug(f"Schema Expected: {schema}")
            logger.debug(f"Raw data['data']: {data.get('data', 'N/A')}")
            logger.debug(f"Data being validated: {validate_data}")
            validation_target = (
                "full data object" if schema == {} else 'data["data"] only'
            )
            logger.debug(f"Validation target: {validation_target}")
            raise ValidationError(f"Invalid data: {e.message}")
        except SchemaError as e:
            logger.error(f"Schema error: {e.message}")
            raise ValidationError(f"Invalid schema: {e.message}")
    else:
        logger.error(f"Invalid data or path: {name} - op:{op} - data: {data}")
        raise ValidationError("Invalid data or path")


def _parse_and_validate(
    current_user: str,
    event: Dict[str, Any],
    op: str,
    api_accessed: bool,
    validator_rules: dict,
    validate_body: bool = True,
    permission_checker: Optional[Callable] = None,
) -> List[Any]:
    """Parse and validate the input event.

    Args:
        current_user (str): The current user performing the operation.
        event (dict): The input event.
        op (str): The operation being performed.
        api_accessed (bool): Whether the API is being accessed.
        validate_body (bool): Whether to validate the request body.
        permission_checker (Callable, optional): Function to check permissions.
            Should accept (user, type, op, data) and return a callable that accepts (user, data).

    Returns:
        list: A list containing the name and validated data.

    Raises:
        HTTPBadRequest: If the input is invalid or the user lacks permissions.
        HTTPUnauthorized: If the user does not have permission to perform the operation.
    """  # noqa: E501
    logger.debug("Getting path from event...")
    # Handle both API Gateway and Lambda Function URL events
    name: Optional[str] = None

    # First try API Gateway format
    if "path" in event:
        logger.debug("API Gateway format detected")
        name = event.get("path")
    # Then try Lambda Function URL formats
    elif "rawPath" in event:
        logger.debug("Lambda Function URL format detected")
        name = event.get("rawPath")
    elif "requestContext" in event and "http" in event["requestContext"]:
        logger.debug("Lambda Function URL alternative format detected")
        name = event["requestContext"]["http"].get("path")
    elif "requestContext" in event and "path" in event["requestContext"]:
        logger.debug("Container Lambda Function URL format detected")
        name = event["requestContext"].get("path")

    logger.debug(
        f"_parse_and_validate started for user: {current_user}, "
        f"op: {op}, path: {name}"
    )
    logger.debug(f"api_accessed: {api_accessed}, validate_body: {validate_body}")

    data: dict = {}
    logger.debug("Parsing request body...")
    try:
        data = json.loads(event["body"]) if event.get("body") else {}
        logger.debug("Body parsed successfully")
    except json.decoder.JSONDecodeError:
        logger.error("JSON decode error in body parsing")
        raise HTTPBadRequest("Unable to parse JSON body.")

    if not name:
        logger.error("No path found in event")
        raise HTTPBadRequest("Unable to perform the operation, invalid request.")

    if validate_body:
        logger.debug("Validating data...")
        try:
            _validate_data(name, op, data, api_accessed, validator_rules)
            logger.debug("Data validation completed successfully")
        except ValidationError as e:
            logger.error(f"Validation error: {e}")
            raise HTTPBadRequest(e.message)

    logger.debug("Checking permissions...")
    try:
        # If the permission checker exists, is callable, returns a callabe and
        # that callable returns False, then we raise an HTTPUnauthorized
        if permission_checker is not None:
            logger.debug("Permission checker exists, calling it...")
            permission_result = permission_checker(current_user, name, op, data)
            logger.debug("Permission checker returned, calling result function...")
            if not permission_result(current_user, data):
                logger.error("User does not have permission to perform the operation.")
                raise HTTPUnauthorized(
                    "User does not have permission to perform the operation."
                )
            logger.debug("Permission check passed")
        else:
            logger.debug("No permission checker set")
    except (NameError, TypeError) as e:
        # This  means our permission checker is not defined
        logger.debug(f"Permission checker error (expected): {e}")
        pass

    logger.debug(f"_parse_and_validate completed successfully, returning name={name}")
    return [name, data]


@required_env_vars(
    {
        "API_KEYS_DYNAMODB_TABLE": [
            DynamoDBOperation.QUERY
        ]  # DynamoDB table for API key lookups
    }
)
def api_claims(event: Dict[str, Any], context: dict, token: str) -> Dict[str, Any]:
    """Retrieve and validate API claims based on the provided token.

    Args:
        event (Dict[str, Any]): The input event containing request details.
        context (Any): The execution context of the Lambda function.
        token (str): The API key token to validate.

    Returns:
        Dict[str, Any]: A dictionary containing the username,
                        account ID, and allowed access types.

    Raises:
        ValueError: If the API keys table name is not provided in the environment variables.
        LookupError: If the API key is not found in the database.
        PermissionError: If the API key is inactive, expired, or lacks required access rights.
        HTTPUnauthorized: If the rate limit is exceeded.
        RuntimeError: If an internal server error occurs during the database operation.
    """  # noqa: E501
    logger.info("API route was taken")
    api_keys_table_name: str = os.getenv("API_KEYS_DYNAMODB_TABLE")  # type: ignore

    # Set up DynamoDB connection
    dynamodb = boto3.resource("dynamodb")

    table = dynamodb.Table(api_keys_table_name)

    # determine if we have a new or old key type
    lookup_value: str = token
    if lookup_value[:7] == "amp-v1-":
        # this is a new key, we need to look up the hash
        token_v1 = TokenV1(lookup_value)
        lookup_value = token_v1.key  # hash

    # Retrieve item from DynamoDB
    response = table.query(
        IndexName="ApiKeyIndex",
        KeyConditionExpression="apiKey = :apiKeyVal",
        ExpressionAttributeValues={":apiKeyVal": lookup_value},
    )
    items = response.get("Items", [])

    if not items:
        logger.error("API key does not exist.")
        raise LookupError("API key not found.")

    item = items[0]

    # Check if the API key is active
    if not item.get("active", False):
        logger.error("API key is inactive.")
        raise PermissionError("API key is inactive.")

    # Optionally check the expiration date if applicable
    expiration_date = item.get("expirationDate")
    if (
        expiration_date
        and datetime.strptime(expiration_date, "%Y-%m-%d") <= datetime.now()
    ):
        logger.error("API key has expired.")
        raise PermissionError("API key has expired.")

    # Check for access rights
    access = item.get("accessTypes", [])
    if not any(access_type in access for access_type in _access_types):
        logger.error("API key doesn't have access to the functionality.")
        raise PermissionError(
            "API key does not have access to the required functionality."
        )

    # Determine API user
    current_user = _determine_api_user(item)

    # Check rate limits
    rate_limit = item.get("rateLimit", {})

    limited, msg = is_rate_limited(current_user, rate_limit)
    if limited:
        raise HTTPUnauthorized(msg)

    # Update last accessed timestamp
    table.update_item(
        Key={"api_owner_id": item["api_owner_id"]},
        UpdateExpression="SET lastAccessed = :now",
        ExpressionAttributeValues={":now": datetime.now().isoformat()},
    )
    logger.info("Last Access updated.")

    return {
        "username": current_user,
        "account": item["account"]["id"],
        "allowed_access": access,
        "rate_limit": rate_limit,
        "api_key_id": item["api_owner_id"],
        "purpose": item.get("purpose"),
    }


def _determine_api_user(data: Dict[str, Any]) -> str:
    """
    Determines the API user based on the api_owner_id field in the provided data.

    The function inspects the 'api_owner_id' to extract the key type (owner, delegate, or system)
    and returns the corresponding user identifier from the data dictionary.

    Args:
        data (Dict[str, Any]): The dictionary containing API key metadata, including 'api_owner_id'.

    Returns:
        str: The user identifier associated with the API key.

    Raises:
        Exception: If the key type is invalid, unrecognized, or the expected user field is missing.

    Security Considerations:
        - Assumes 'api_owner_id' is trusted and well-formed. If user input can control this field,
          additional validation/sanitization may be required.
        - Raises a generic Exception on error; consider using a more specific exception type for production.
    """  # noqa: E501
    # Precompile regex for efficiency and safety;
    # pattern is non-greedy and safe for typical short strings.
    key_type_pattern = re.compile(r"/(.*?)Key/")
    match: Optional[re.Match] = key_type_pattern.search(data.get("api_owner_id", ""))
    key_type: Optional[str] = match.group(1) if match else None

    if key_type == "owner":
        user = data.get("owner")
    elif key_type == "delegate":
        user = data.get("delegate")
    elif key_type == "system":
        user = data.get("systemId")
    else:
        logger.error(f"Unknown or missing key type in api_owner_id: {key_type}")
        raise UnknownApiUserException("Invalid or unrecognized key type.")

    if not user or not isinstance(user, str):
        raise UnknownApiUserException(
            f"Missing or invalid user identifier for key type '{key_type}'."
        )

    return user


@required_env_vars(
    {
        "COST_CALCULATIONS_DYNAMO_TABLE": [
            DynamoDBOperation.QUERY
        ]  # DynamoDB table for rate limit calculations
    }
)
def is_rate_limited(current_user: str, rate_limit: dict) -> Tuple[bool, str]:
    """
    Checks if the current user has exceeded their rate limit based on usage data stored in DynamoDB.

    Args:
        current_user (str): The identifier for the user whose rate limit is being checked.
        rate_limit (dict): A dictionary containing rate limit configuration, including 'period' and 'rate'.

    Returns:
        Tuple[bool, str]: A tuple containing a boolean indicating if the user is rate limited and a message.
                          The message indicates the reason for the boolean and may include details that the
                          end-user should not see.
    """  # noqa: E501

    logger.debug(f"Rate limit config: {rate_limit}")
    period: Optional[str] = rate_limit.get("period")
    if period is None:
        return False, "Rate limit period is not specified in the rate_limit data"
    if period == UNLIMITED:
        return False, "No rate limit set"

    cost_calc_table: str = os.getenv("COST_CALCULATIONS_DYNAMO_TABLE")  # type: ignore

    dynamodb = boto3.resource("dynamodb")
    table = dynamodb.Table(cost_calc_table)
    try:
        logger.debug("Query cost calculation table")
        response = table.query(KeyConditionExpression=Key("id").eq(current_user))
        items = response.get("Items", [])
        if not items:
            return False, "Table entry does not exist. Cannot verify if rate limited."

        rate_data: dict = items[0]

        col_name = f"{period.lower()}Cost"
        spent = rate_data.get(col_name)
        if spent is None:
            return False, f"Column {col_name} not found in rate data"

        if period == "Hourly":
            current_hour = datetime.now().hour
            if not isinstance(spent, list) or current_hour >= len(spent):
                return False, "Hourly cost data is missing or malformed."
            spent = spent[current_hour]  # Get the current hour's usage

        logger.debug(f"Amount spent {spent}")
        rate_val: Optional[str] = rate_limit.get("rate")
        if rate_val is None:
            return False, "Rate value missing in rate_limit."

        rate: float = float(rate_limit.get("rate", 0))
        period = rate_limit.get("period", None)
        is_limited: bool = spent >= rate
        if is_limited:
            return True, f"rate limit exceeded (${rate:.2f}/{period})"

        return False, "Rate limit not exceeded"

    except boto3.exceptions.Boto3Error as error:
        logger.error(f"Boto3 error during rate limit DynamoDB operation: {error}")
        return False, "Error accessing DynamoDB for rate limit check"
    except Exception as error:
        logger.error(f"Unexpected error during rate limit DynamoDB operation: {error}")
        return False, "Unexpected error during rate limit check"


def _parse_token(event: Dict[str, Any]) -> str:
    """Parse the authorization token from the event headers.

    Args:
        event (Dict[str, Any]): The input event.

    Returns:
        str: The parsed token.

    Raises:
        HTTPUnauthorized: If no valid token is found.
    """
    token: Optional[str] = None
    normalized_headers: Dict[str, str] = {
        k.lower(): v for k, v in event["headers"].items()
    }
    authorization_key: str = "authorization"

    if authorization_key in normalized_headers:
        parts: List[str] = normalized_headers[authorization_key].split()
        if len(parts) == 2:
            scheme: str
            scheme, token = parts
            if scheme.lower() != "bearer":
                token = None

    if token is None:
        raise HTTPUnauthorized("No Access Token Found")

    return token


def _init_poll_status_record(
    table_name: str, request_id: str, user: str, status: str
) -> None:
    """
    Initialize a poll status record in DynamoDB.

    Args:
        table_name: DynamoDB table name for poll status
        request_id: Unique request identifier (pollRequestId from frontend)
        user: Username from auth claims
        status: Initial status (typically 'processing')
    """
    import time
    from datetime import datetime

    import boto3

    dynamodb = boto3.resource("dynamodb")
    table = dynamodb.Table(table_name)

    # Calculate TTL: 20 minutes from now (cleanup for unclaimed results)
    ttl = int(time.time()) + (20 * 60)

    table.put_item(
        Item={
            "requestId": request_id,
            "user": user,
            "status": status,
            "createdAt": datetime.utcnow().isoformat(),
            "updatedAt": datetime.utcnow().isoformat(),
            "ttl": ttl,
            "lastLog": "Processing request...",
            "lastLogLevel": "INFO",
        }
    )


def _finalize_poll_status_record(
    table_name: str,
    request_id: str,
    user: str,
    status: str,
    result: Dict[str, Any] = None,
    error: str = None,
) -> None:
    """
    Finalize a poll status record and delete it (failsafe cleanup).

    Args:
        table_name: DynamoDB table name for poll status
        request_id: Unique request identifier
        user: Username from auth claims
        status: Final status ('completed' or 'failed')
        result: Optional result data (for completed status)
        error: Optional error message (for failed status)
    """
    from datetime import datetime

    import boto3

    dynamodb = boto3.resource("dynamodb")
    table = dynamodb.Table(table_name)

    try:
        # First, update the record with final status
        update_expr = "SET #status = :status, updatedAt = :time, completedAt = :time"
        expr_attr_names = {"#status": "status"}
        expr_attr_values = {":status": status, ":time": datetime.utcnow().isoformat()}

        if result:
            update_expr += ", #result = :result"
            expr_attr_names["#result"] = "result"
            # Store compact result (just success/failure and key data)
            compact_result = {
                "success": result.get("success", False),
                "data": result.get("data", {}) if result.get("success") else None,
            }
            expr_attr_values[":result"] = compact_result

        if error:
            update_expr += ", #error = :error"
            expr_attr_names["#error"] = "error"
            expr_attr_values[":error"] = error[:1000]  # Limit error length

        table.update_item(
            Key={"requestId": request_id, "user": user},
            UpdateExpression=update_expr,
            ExpressionAttributeNames=expr_attr_names,
            ExpressionAttributeValues=expr_attr_values,
        )

        # Record stays in DynamoDB for frontend to retrieve via getPollStatus
        # TTL (14 days) will automatically clean up completed/failed records

    except Exception as e:
        # Don't fail the request if cleanup fails
        # TTL will eventually clean it up
        logger.warning(f"Failed to finalize poll status record: {e}")


def _claims_for_token(
    event: Dict[str, Any], context: Any, token: str, api_accessed: bool
) -> Dict[str, Any]:
    """Resolve claims for a bearer token, mapping API-key rejections to HTTP errors.

    ``api_claims`` signals a bad key with LookupError / PermissionError /
    UnknownApiUserException. None of those are HTTPExceptions, so left alone they
    escape the Lambda as a crash (API Gateway 502) instead of a 401/403.
    """
    if not api_accessed:
        return get_claims(token)
    try:
        return api_claims(event, context, token)
    except UnknownApiUserException as e:
        raise HTTPUnauthorized("Incorrect API key provided.") from e
    except LookupError as e:
        # Only the "key not found" LookupError raised by api_claims itself. Subclasses
        # such as KeyError/IndexError are bugs or malformed records, not bad keys.
        if type(e) is not LookupError:
            raise
        raise HTTPUnauthorized("Incorrect API key provided.") from e
    except PermissionError as e:
        raise HTTPException(403, str(e) or "Permission denied.") from e


def validated(
    op: str,
    validate_body: bool = True,
    support_polling: bool = False,
) -> Callable:
    """Validate input data and permissions for an API operation.

    Args:
        op (str): The operation being performed.
        validate_body (bool): Whether to validate the request body.
        support_polling (bool): Support pollRequestId-based status tracking.
                               When True, the decorator will:
                               - Extract pollRequestId from body before validation
                               - Track progress via logger writes to DynamoDB
                               - Update status to completed/failed automatically
                               - Clean up poll status record after completion

    Returns:
        Callable: The decorated function.

    Note:
        Uses global _validate_rules and _permission_checker set
        via setup_validated()
    """

    def decorator(f: Callable) -> Callable:
        def wrapper(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
            # Capture Lambda start time immediately for accurate cost tracking
            from datetime import datetime

            lambda_start_time = datetime.utcnow()

            # Poll tracking state
            poll_request_id = None
            poll_status_table = None

            # Initialize usage tracker
            from pycommon.metrics import get_usage_tracker

            tracker = get_usage_tracker()
            tracking_context = {}

            # Skip tracking if validate_body=False (agent loop routing)
            should_track = validate_body

            try:
                token = _parse_token(event)
                api_accessed = token[:4] == "amp-"

                claims = _claims_for_token(event, context, token, api_accessed)

                current_user = claims["username"]
                logger.info(f"User: {current_user}")
                if current_user is None:
                    raise HTTPUnauthorized("User not found.")

                # Extract pollRequestId BEFORE validation (so it's not in schema)
                if support_polling:
                    try:
                        body = json.loads(event.get("body", "{}"))
                        # pollRequestId is at same level as "data", not inside it
                        poll_request_id = body.get("pollRequestId")

                        if poll_request_id:
                            # Remove so it doesn't go through validation
                            body.pop("pollRequestId", None)
                            event["body"] = json.dumps(body)

                            # Initialize poll status record (fail-safe)
                            poll_status_table = os.environ.get("POLL_STATUS_TABLE")
                            if not poll_status_table:
                                logger.warning(
                                    "Poll tracking requested but POLL_STATUS_TABLE "
                                    "env var not set - skipping poll tracking"
                                )
                            else:
                                _init_poll_status_record(
                                    table_name=poll_status_table,
                                    request_id=poll_request_id,
                                    user=current_user,
                                    status="processing",
                                )

                                # Activate poll tracking for logger
                                from pycommon.logger import activate_poll_tracking

                                activate_poll_tracking(poll_request_id, current_user)
                                logger.info(
                                    f"Poll tracking activated: {poll_request_id}"
                                )
                    except Exception as poll_error:
                        # Don't fail the request if poll setup fails
                        logger.warning(f"Failed to setup poll tracking: {poll_error}")

                logger.debug("Prior to call _parse_and_validate...")
                logger.debug(
                    f"Validation rules available: {_validate_rules is not None}"
                )
                logger.debug(
                    f"Permission checker available: {_permission_checker is not None}"
                )

                [name, data] = _parse_and_validate(
                    current_user,
                    event,
                    op,
                    api_accessed,
                    _validate_rules or {},
                    validate_body,
                    _permission_checker,
                )
                logger.debug(f"_parse_and_validate completed successfully. name={name}")

                logger.debug("Setting up data dictionary...")
                data["access_token"] = token
                data["account"] = claims["account"]
                data["api_key_id"] = claims.get("api_key_id")
                data["rate_limit"] = claims["rate_limit"]
                data["api_accessed"] = api_accessed
                data["allowed_access"] = claims["allowed_access"]
                data["purpose"] = claims.get(
                    "purpose"
                )  # helps identify group system users for ex.
                logger.debug("Data dictionary setup complete, calling main function...")

                # Start tracking (skip if validate_body=False for agent loop)
                # Pass lambda_start_time for accurate billing (includes auth/validation)
                if should_track:
                    tracking_context = tracker.start_tracking(
                        user=current_user,
                        operation=op,
                        endpoint=name,
                        api_accessed=api_accessed,
                        context=context,
                        start_time=lambda_start_time,
                    )

                result = f(event, context, current_user, name, data)
                logger.debug("Main function completed successfully")

                # Create response dictionary
                result_dict = {
                    "statusCode": 200,
                    "headers": dict(CORS_HEADERS),
                    "body": json.dumps(result, cls=CustomPydanticJSONEncoder),
                }

                # Mark poll status as completed and clean up
                if poll_request_id and poll_status_table:
                    try:
                        # Deactivate poll tracking BEFORE finalization
                        # to prevent any subsequent logs from overwriting status
                        from pycommon.logger import deactivate_poll_tracking

                        deactivate_poll_tracking()

                        _finalize_poll_status_record(
                            table_name=poll_status_table,
                            request_id=poll_request_id,
                            user=current_user,
                            status="completed",
                            result=result,
                        )
                        logger.debug(
                            f"Poll status completed for request {poll_request_id}"
                        )
                    except Exception as poll_error:
                        logger.warning(f"Failed to finalize poll status: {poll_error}")

                # End tracking and record metrics
                if should_track and tracking_context:
                    metrics = tracker.end_tracking(
                        tracking_context=tracking_context,
                        result=result_dict,
                        claims=claims,
                        error_type=None,
                    )
                    tracker.record_metrics(metrics)

                return result_dict
            except HTTPException as e:
                logger.error(f"HTTPException caught: {e.status_code} - {e}")

                result_dict = {
                    "statusCode": e.status_code,
                    "headers": dict(CORS_HEADERS),
                    "body": json.dumps({"error": f"Error: {e.status_code} - {e}"}),
                }

                # Mark poll status as failed and clean up
                if poll_request_id and poll_status_table:
                    try:
                        # Deactivate poll tracking BEFORE finalization
                        from pycommon.logger import deactivate_poll_tracking

                        deactivate_poll_tracking()

                        _finalize_poll_status_record(
                            table_name=poll_status_table,
                            request_id=poll_request_id,
                            user=(
                                current_user
                                if "current_user" in locals()
                                else "unknown"
                            ),
                            status="failed",
                            error=f"{type(e).__name__}: {str(e)}",
                        )
                    except Exception as poll_error:
                        logger.warning(
                            f"Failed to mark poll status as failed: {poll_error}"
                        )

                # Track failed request
                if should_track and tracking_context:
                    metrics = tracker.end_tracking(
                        tracking_context=tracking_context,
                        result=result_dict,
                        claims=(
                            claims if "claims" in locals() else {"account": "unknown"}
                        ),
                        error_type=type(e).__name__,
                    )
                    tracker.record_metrics(metrics)

                return result_dict
            except ClaimException as e:
                # Malformed/invalid JWT — return 401 instead of crashing with 502
                # Poll records are left to expire via TTL
                logger.error(f"ClaimException (invalid token): {e}")
                return {
                    "statusCode": 401,
                    "headers": dict(CORS_HEADERS),
                    "body": json.dumps(
                        {"error": "Unauthorized: invalid or malformed token"}
                    ),
                }
            except Exception as e:
                logger.error(f"Unexpected exception caught: {type(e).__name__} - {e}")
                import traceback

                logger.error(f"Traceback: {traceback.format_exc()}")

                # Mark poll status as failed and clean up
                if poll_request_id and poll_status_table:
                    try:
                        # Deactivate poll tracking BEFORE finalization
                        from pycommon.logger import deactivate_poll_tracking

                        deactivate_poll_tracking()

                        _finalize_poll_status_record(
                            table_name=poll_status_table,
                            request_id=poll_request_id,
                            user=(
                                current_user
                                if "current_user" in locals()
                                else "unknown"
                            ),
                            status="failed",
                            error=f"{type(e).__name__}: {str(e)}",
                        )
                    except Exception as poll_error:
                        logger.warning(
                            f"Failed to mark poll status as failed: {poll_error}"
                        )

                # Return a JSON 500 (with CORS headers) rather than raising: a raised
                # exception becomes an API Gateway 502 with no CORS headers, which a
                # browser reports only as an opaque network error. The traceback is
                # logged above and the failure is still tracked below.
                result_dict = {
                    "statusCode": 500,
                    "headers": dict(CORS_HEADERS),
                    "body": json.dumps({"error": "Internal server error"}),
                }

                # Track unexpected errors
                if should_track and tracking_context:
                    metrics = tracker.end_tracking(
                        tracking_context=tracking_context,
                        result=result_dict,
                        claims=(
                            claims if "claims" in locals() else {"account": "unknown"}
                        ),
                        error_type=type(e).__name__,
                    )
                    tracker.record_metrics(metrics)

                return result_dict
            finally:
                # Always deactivate poll tracking
                if support_polling and poll_request_id:
                    try:
                        from pycommon.logger import deactivate_poll_tracking

                        deactivate_poll_tracking()
                    except Exception:
                        pass  # Ignore deactivation errors

        return wrapper

    return decorator
