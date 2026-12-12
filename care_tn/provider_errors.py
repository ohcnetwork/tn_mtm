import logging
from enum import StrEnum
from http import HTTPStatus
from typing import Literal

import requests
from rest_framework import status
from rest_framework.exceptions import APIException

logger = logging.getLogger(__name__)


class ProviderFailure(StrEnum):
    CONFIGURATION = "configuration"
    CONNECTION = "connection"
    TIMEOUT = "timeout"
    TLS = "tls"
    HTTP_STATUS = "http_status"
    RESPONSE = "response"
    SIGNATURE = "signature"
    PREVIEW_CACHE = "preview_cache"


class ProviderError(Exception):
    def __init__(
        self,
        message: str = "",
        *,
        failure: ProviderFailure | None = None,
        upstream_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.failure = failure
        self.upstream_status = upstream_status


def connection_failure(error: Exception) -> ProviderFailure:
    if isinstance(error, requests.exceptions.SSLError):
        return ProviderFailure.TLS
    if isinstance(error, requests.Timeout):
        return ProviderFailure.TIMEOUT
    return ProviderFailure.CONNECTION


class HouseholdProviderUnavailable(APIException):
    status_code = status.HTTP_502_BAD_GATEWAY

    def __init__(
        self,
        provider: Literal["NHM", "PDS"],
        failure: ProviderFailure,
        *,
        upstream_status: int | None = None,
        settings_prefix: str | None = None,
    ) -> None:
        if failure in (ProviderFailure.CONFIGURATION, ProviderFailure.PREVIEW_CACHE):
            self.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

        prefix = settings_prefix or provider
        detail = {
            ProviderFailure.CONFIGURATION: f"Check {provider}_USERNAME and {provider}_PASSWORD in the Care API environment.",
            ProviderFailure.CONNECTION: f"The Care API could not connect to {provider}.",
            ProviderFailure.TIMEOUT: f"The Care API request to {provider} timed out.",
            ProviderFailure.TLS: f"The Care API could not establish a TLS connection to {provider}.",
            ProviderFailure.HTTP_STATUS: f"{provider} returned HTTP {upstream_status} to the Care API.",
            ProviderFailure.RESPONSE: f"Care could not read the household response from {provider}.",
            ProviderFailure.SIGNATURE: f"Care could not verify the {provider} response signature. Check {prefix}_JWT_SECRET.",
            ProviderFailure.PREVIEW_CACHE: "Care could not save the household preview. Check the Care API cache.",
        }[failure]
        if failure == ProviderFailure.CONFIGURATION and provider == "PDS":
            detail += f" Also check {prefix}_DEPARTMENT and PDS_IDENTITY_KEY."
            if settings_prefix is not None:
                detail += f" Check {prefix}_USERNAME and {prefix}_PASSWORD if overriding the PDS credentials."
        if failure == ProviderFailure.HTTP_STATUS and upstream_status in (
            HTTPStatus.UNAUTHORIZED,
            HTTPStatus.FORBIDDEN,
        ):
            detail += " Check the provider credentials and access for this deployment."

        logger.warning(
            "Household provider failure: provider=%s reason=%s upstream_http_status=%s",
            provider,
            failure.value,
            upstream_status,
        )
        super().__init__(
            {"detail": detail, "code": f"{provider.lower()}_{failure.value}"}
        )
