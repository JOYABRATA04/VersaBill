
import base64
import logging

import requests
from django.core.cache import cache

from .crypto import decrypt_secret
from .models import SmsProviderMaster


class MessageCentralError(Exception):
    """Raised when Message Central API communication fails."""


class OTPChallengeExpired(Exception):
    """The provider requires the user to request a fresh challenge."""


logger = logging.getLogger(__name__)
TOKEN_CACHE_SECONDS = 23 * 60 * 60
REQUEST_TIMEOUT = 15
OTP_LENGTH = 6
OTP_REJECTED_CODES = {"700", "702"}
OTP_CLOSED_CODES = {"505", "703", "705"}


def _configuration():
    """Load the single enabled Message Central configuration."""

    providers = list(
        SmsProviderMaster.objects.filter(is_enabled=True).order_by("pk")[:2]
    )

    if not providers:
        raise MessageCentralError(
            "No enabled SMS provider is configured in Django Admin."
        )

    if len(providers) > 1:
        raise MessageCentralError(
            "Multiple SMS providers are enabled. Enable only one."
        )

    provider = providers[0]

    try:
        password = decrypt_secret(provider.password_encrypted)
    except RuntimeError as exc:
        raise MessageCentralError(
            "Could not decrypt Message Central credentials. "
            "Check the encryption configuration."
        ) from exc

    config = {
        "provider_id": provider.pk,
        "updated_at": provider.updated_at.isoformat(),
        "base_url": provider.base_url.rstrip("/"),
        "customer_id": provider.customer_id.strip(),
        "email": provider.email.strip(),
        "password": password,
        "country_code": provider.country_code.strip(),
    }

    if not all(
        config[field]
        for field in ("base_url", "customer_id", "password", "country_code")
    ):
        raise MessageCentralError(
            "Message Central configuration is incomplete. "
            "Check the SMS Provider settings in Django Admin."
        )

    return config


def _token_cache_key(config):
    """Keep authentication tokens separate for each configuration."""

    return (
        "versabill:message_central:auth_token:"
        f"{config['provider_id']}:"
        f"{config['updated_at']}"
    )


def get_auth_token(force_refresh=False):
    """Return a cached token or request a new one."""

    config = _configuration()
    cache_key = _token_cache_key(config)

    if not force_refresh:
        cached_token = cache.get(cache_key)
        if cached_token:
            return cached_token

    encoded_password = base64.b64encode(
        config["password"].encode("utf-8")
    ).decode("ascii")

    params = {
        "customerId": config["customer_id"],
        "key": encoded_password,
        "scope": "NEW",
        "country": config["country_code"],
    }

    if config["email"]:
        params["email"] = config["email"]

    try:
        response = requests.get(
            f"{config['base_url']}/auth/v1/authentication/token",
            params=params,
            headers={"accept": "*/*"},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        result = response.json()

    except (requests.RequestException, ValueError) as exc:
        raise MessageCentralError(
            "Could not generate Message Central authentication token."
        ) from exc

    if not isinstance(result, dict):
        raise MessageCentralError(
            "Message Central returned an invalid authentication response."
        )

    token = result.get("token")

    if not token or str(result.get("status")) != "200":
        raise MessageCentralError(
            "Message Central rejected the authentication request."
        )

    cache.set(cache_key, token, timeout=TOKEN_CACHE_SECONDS)
    return token


def _api_request(method, endpoint, params, *, accepted_declines=()):
    """Send an authenticated request to Message Central."""

    config = _configuration()
    token = get_auth_token()

    url = f"{config['base_url']}{endpoint}"

    headers = {
        "authToken": token,
        "accept": "application/json",
    }

    response = None
    try:
        response = requests.request(
            method=method,
            url=url,
            params=params,
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )

        if response.status_code == 401:
            token = get_auth_token(force_refresh=True)
            headers["authToken"] = token

            response = requests.request(
                method=method,
                url=url,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )

        result = response.json()

    except (requests.RequestException, ValueError) as exc:
        logger.warning(
            "Message Central request failed endpoint=%s error_type=%s http_status=%s",
            endpoint, type(exc).__name__, getattr(response, "status_code", None),
        )
        raise MessageCentralError(
            "Message Central API request failed."
        ) from exc

    if not isinstance(result, dict):
        logger.warning("Message Central invalid response endpoint=%s http_status=%s", endpoint, response.status_code)
        raise MessageCentralError(
            "Message Central returned an invalid API response."
        )

    response_code = str(result.get("responseCode"))
    status = response.status_code
    if response_code in accepted_declines and (
        200 <= status < 300 or status in {400, 404, 409, 410, 422}
        or (status >= 600 and str(status) == response_code)
    ):
        return result

    if not 200 <= status < 300 or response_code != "200":
        logger.warning(
            "Message Central rejected request endpoint=%s http_status=%s provider_code=%s",
            endpoint, status, response_code if len(response_code) == 3 and response_code.isascii() and response_code.isdecimal() else "unknown",
        )
        raise MessageCentralError(
            "Message Central rejected the API request."
        )

    return result


def send_otp(mobile_number, otp_length=OTP_LENGTH):
    """Send a six-digit SMS OTP to an Indian mobile number."""

    if (
        not isinstance(mobile_number, str)
        or not mobile_number.isdigit()
        or len(mobile_number) != 10
        or mobile_number[0] not in "6789"
    ):
        raise MessageCentralError(
            "Expected a valid 10-digit Indian mobile number."
        )

    if otp_length != OTP_LENGTH:
        raise MessageCentralError(
            "VersaBill currently supports six-digit OTPs only."
        )

    config = _configuration()

    result = _api_request(
        method="POST",
        endpoint="/verification/v3/send",
        params={
            "customerId": config["customer_id"],
            "countryCode": config["country_code"],
            "mobileNumber": mobile_number,
            "flowType": "SMS",
            "otpLength": OTP_LENGTH,
        },
    )

    data = result.get("data")

    if not isinstance(data, dict):
        raise MessageCentralError(
            "Message Central returned an invalid OTP response."
        )

    verification_id = data.get("verificationId")

    if not verification_id:
        raise MessageCentralError(
            "Message Central did not return a verification ID."
        )

    return {
        "verification_id": str(verification_id),
        "timeout": data.get("timeout"),
        "transaction_id": data.get("transactionId"),
    }


def validate_otp(verification_id, code):
    """Validate an OTP using its Message Central verification ID."""

    if not isinstance(verification_id, str) or not verification_id:
        raise MessageCentralError(
            "Verification session is missing."
        )

    if (
        not isinstance(code, str)
        or len(code) != OTP_LENGTH
        or not code.isdigit()
    ):
        return False

    result = _api_request(
        method="GET",
        endpoint="/verification/v3/validateOtp",
        params={
            "verificationId": verification_id,
            "code": code,
        },
        accepted_declines=OTP_REJECTED_CODES | OTP_CLOSED_CODES,
    )

    response_code = str(result.get("responseCode"))
    if response_code in OTP_CLOSED_CODES:
        raise OTPChallengeExpired
    if response_code in OTP_REJECTED_CODES:
        return False

    data = result.get("data")

    if not isinstance(data, dict):
        return False

    return data.get("verificationStatus") == "VERIFICATION_COMPLETED"
