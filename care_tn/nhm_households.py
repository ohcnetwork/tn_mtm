import json
import os
from hashlib import sha256
from http import HTTPStatus
from unicodedata import normalize
from uuid import UUID

import jwt
import requests
from django.db import transaction

from care.emr.models.organization import Organization
from care_tn.models import Household
from care_tn.provider_errors import ProviderError, ProviderFailure, connection_failure

NHM_ENDPOINT = "https://makkalsevai.tn.gov.in/sfdb/dataservices/NHM/nhm-api/getList"


class NHMImportError(ProviderError):
    """An import failure safe to report without request or response data."""


def configured_nhm_shop(organization_uuid, ration_shop_code):
    try:
        mapping = json.loads(os.getenv("NHM_ORGANIZATION_SHOPS", "{}"))
        if not isinstance(mapping, dict):
            return None

        shops_by_organization = {}
        for key, codes in mapping.items():
            organization_id = UUID(key)
            if (
                organization_id in shops_by_organization
                or not isinstance(codes, list)
                or any(not isinstance(code, str) or not code.strip() for code in codes)
            ):
                return None
            shops_by_organization[organization_id] = {
                code.strip().casefold(): code.strip() for code in codes
            }
    except ValueError:
        return None

    return shops_by_organization.get(organization_uuid, {}).get(
        ration_shop_code.strip().casefold()
    )


def fetch_nhm_addresses(ration_shop_code, *, district_id, taluk_id, village_id):
    username, password = os.getenv("NHM_USERNAME"), os.getenv("NHM_PASSWORD")
    if not username or not password:
        message = "Set NHM_USERNAME and NHM_PASSWORD in the command environment."
        raise NHMImportError(message, failure=ProviderFailure.CONFIGURATION)
    signing_key = os.getenv("NHM_JWT_SECRET") or None
    location_filters = {
        "districtId": district_id,
        "talukId": taluk_id,
        "villageId": village_id,
    }
    parameters = {
        "rationShopCode": ration_shop_code,
        **{
            name: value for name, value in location_filters.items() if value is not None
        },
    }

    try:
        response = requests.post(
            NHM_ENDPOINT,
            params=parameters,
            auth=(username, password),
            headers={"Accept": "application/json"},
            timeout=(5, 60),
            allow_redirects=False,
        )
    except (requests.RequestException, UnicodeError) as error:
        message = "Could not complete the HTTPS request to NHM."
        raise NHMImportError(message, failure=connection_failure(error)) from None

    if not HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
        message = f"NHM returned HTTP {response.status_code}."
        raise NHMImportError(
            message,
            failure=ProviderFailure.HTTP_STATUS,
            upstream_status=response.status_code,
        )
    try:
        envelope = response.json()
    except ValueError:
        message = "NHM did not return valid JSON."
        raise NHMImportError(message, failure=ProviderFailure.RESPONSE) from None

    token = envelope.get("data") if isinstance(envelope, dict) else None
    if not isinstance(token, str) or not token.rpartition(".")[2]:
        message = "NHM did not return a JWT in the data field."
        raise NHMImportError(message, failure=ProviderFailure.RESPONSE)
    try:
        if jwt.get_unverified_header(token).get("alg") != "HS256":
            message = "NHM returned a JWT with an unexpected algorithm."
            raise NHMImportError(message, failure=ProviderFailure.RESPONSE)
        # Without a separate signing key the JWT is a data envelope delivered
        # by the fixed HTTPS endpoint. It is never used to authenticate a user.
        payload = jwt.decode(
            token,
            key=signing_key or "",
            algorithms=["HS256"],
            options={"verify_signature": signing_key is not None},
        )
    except jwt.InvalidSignatureError:
        message = "NHM returned a JWT whose signature could not be verified."
        raise NHMImportError(message, failure=ProviderFailure.SIGNATURE) from None
    except (jwt.PyJWTError, OverflowError, TypeError, ValueError):
        message = "NHM returned an invalid JWT."
        raise NHMImportError(message, failure=ProviderFailure.RESPONSE) from None

    return validate_address_response(payload.get("data", payload))


def validate_address_response(data):
    # NHM can wrap the status and household list in an outer Result object.
    if (
        isinstance(data, dict)
        and "status" not in data
        and "statusCode" not in data
        and isinstance(data.get("Result"), dict)
    ):
        data = data["Result"]

    if (
        not isinstance(data, dict)
        or data.get("status") is not True
        or data.get("statusCode") != HTTPStatus.OK
    ):
        message = "NHM did not return a successful household response."
        raise NHMImportError(message, failure=ProviderFailure.RESPONSE)

    records = data.get("Result")
    total = data.get("totalRecordCount")
    if not isinstance(records, list) or type(total) is not int or total != len(records):
        message = "NHM household data does not match its declared record count."
        raise NHMImportError(message, failure=ProviderFailure.RESPONSE)

    addresses = []
    for number, row in enumerate(records, start=1):
        address = row.get("addressInEnglish") if isinstance(row, dict) else None
        if not isinstance(address, str) or not address.strip() or "\x00" in address:
            message = f"NHM household record {number} has an invalid address."
            raise NHMImportError(message, failure=ProviderFailure.RESPONSE)
        try:
            address.encode("utf-8")
        except UnicodeEncodeError:
            message = f"NHM household record {number} has an invalid address."
            raise NHMImportError(message, failure=ProviderFailure.RESPONSE) from None
        addresses.append(address.strip())
    return addresses


def new_nhm_households(organization_id, addresses, ration_shop_code, *, actor=None):
    # Include soft-deleted records to preserve deliberate removals on later imports.
    existing_keys = Household._base_manager.filter(  # noqa: SLF001
        organization_id=organization_id, nhm_address_key__isnull=False
    ).values_list("nhm_address_key", flat=True)
    known = set(existing_keys.iterator())
    households = []
    for address in addresses:
        normalized = " ".join(normalize("NFKC", address).casefold().split())
        key = sha256(normalized.encode("utf-8")).hexdigest()
        if key in known:
            continue
        known.add(key)
        households.append(
            Household(
                organization_id=organization_id,
                address=address,
                nhm_address_key=key,
                meta={"nhm": {"ration_shop_code": ration_shop_code}},
                created_by=actor,
                updated_by=actor,
            )
        )
    return households


@transaction.atomic
def save_nhm_households(organization_id, addresses, ration_shop_code, *, actor=None):
    try:
        # Serialize imports for this organization after the HTTP request completes.
        Organization.objects.select_for_update(no_key=True).only("id").get(
            pk=organization_id
        )
    except Organization.DoesNotExist:
        message = "The target Care organization is no longer available."
        raise NHMImportError(message) from None

    households = new_nhm_households(
        organization_id, addresses, ration_shop_code, actor=actor
    )
    Household.objects.bulk_create(households, batch_size=500)
    return len(households)
