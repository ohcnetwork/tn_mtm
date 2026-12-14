import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from http import HTTPStatus
from unicodedata import normalize
from zoneinfo import ZoneInfo

import jwt
import requests
import sentry_sdk

from care_tn.provider_errors import ProviderError, ProviderFailure, connection_failure

PDS_BASE_URL = "https://makkalsevai.tn.gov.in/sfdb/dataservices"
PDS_RATION_CARD_BASE_URL = "https://makkalsevai.tn.gov.in:8443/sfdb/dataservices"
PDS_NUMBER = re.compile(r"[0-9]{12}")
PDS_GENDERS = {"F": "female", "M": "male", "T": "transgender"}
MASKED_AADHAAR = re.compile(r"[Xx*]{4}[ -]?[Xx*]{4}[ -]?([0-9]{4})")
INDIAN_MOBILE = re.compile(r"(?:\+91|91)?([6-9][0-9]{9})")
PINCODE = re.compile(r"[1-9][0-9]{5}")
MIN_BIRTH_YEAR = 1900
MAX_MEMBERS = 100
MAX_ADDRESS_LENGTH = 4000
MAX_RELATIONSHIP_LENGTH = 100


class PDSLookupError(ProviderError):
    """A lookup failure safe to report without PDS request or response data."""


class PDSHouseholdNotFound(PDSLookupError):  # noqa: N818
    """PDS had no household for the supplied identifier."""


class PDSLookupUnavailable(PDSLookupError):  # noqa: N818
    """The PDS integration has not been configured."""


@dataclass(frozen=True, slots=True, repr=False)
class PDSMember:
    name: str
    gender: str | None
    date_of_birth: date | None
    phone_number: str | None
    relationship: str | None
    source_reference: str | None
    name_tamil: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class PDSHousehold:
    card_number: str
    address: str
    district: str
    taluk: str
    village: str
    pincode: str | None
    members: tuple[PDSMember, ...]
    ration_shop_code: str | None = None


def fetch_pds_household(aadhaar: str) -> PDSHousehold:
    if not isinstance(aadhaar, str) or PDS_NUMBER.fullmatch(aadhaar) is None:
        message = "PDS requires a 12-digit Aadhaar number."
        raise PDSLookupError(message)

    username, password = os.getenv("PDS_USERNAME"), os.getenv("PDS_PASSWORD")
    department = os.getenv("PDS_DEPARTMENT", "").strip() or "rcs"
    result = _fetch_payload(
        PDS_BASE_URL,
        department,
        f"getPdsDataForRCS/{aadhaar}",
        (username, password),
        os.getenv("PDS_JWT_SECRET") or None,
    )
    return _normalize_household(result)


def fetch_pds_household_by_ration_card(ration_card_number: str) -> PDSHousehold:
    if (
        not isinstance(ration_card_number, str)
        or PDS_NUMBER.fullmatch(ration_card_number) is None
    ):
        message = "PDS requires a 12-digit ration card number."
        raise PDSLookupError(message)

    username = os.getenv("PDS_RATION_CARD_USERNAME")
    password = os.getenv("PDS_RATION_CARD_PASSWORD")
    if not username and not password:
        username, password = os.getenv("PDS_USERNAME"), os.getenv("PDS_PASSWORD")
    department = os.getenv("PDS_RATION_CARD_DEPARTMENT", "").strip() or "nhm"
    signing_key = os.getenv("PDS_RATION_CARD_JWT_SECRET") or os.getenv("PDS_JWT_SECRET")
    result = _fetch_payload(
        PDS_RATION_CARD_BASE_URL,
        department,
        f"pdsdata/{ration_card_number}",
        (username, password),
        signing_key or None,
    )
    return _normalize_household(result, ration_card=True)


def _fetch_payload(base_url, department, path, auth, signing_key):
    username, password = auth
    if not username or not password or not re.fullmatch(r"[A-Za-z0-9_-]+", department):
        message = "PDS credentials or department are not configured."
        raise PDSLookupUnavailable(message)

    try:
        # The provider requires the identifier in its URL. Keep outgoing HTTP spans
        # out of the request transaction and discard its breadcrumbs.
        with sentry_sdk.isolation_scope() as scope:
            scope.span = None
            sentry_sdk.get_current_scope().span = None
            response = requests.get(
                f"{base_url}/{department}/{path}",
                auth=auth,
                headers={"Accept": "application/json", "Cache-Control": "no-store"},
                timeout=(5, 30),
                allow_redirects=False,
            )
    except (requests.RequestException, UnicodeError) as error:
        message = "Could not complete the HTTPS request to PDS."
        raise PDSLookupError(message, failure=connection_failure(error)) from None

    if response.status_code == HTTPStatus.NOT_FOUND:
        raise PDSHouseholdNotFound
    if response.status_code != HTTPStatus.OK:
        message = "PDS did not return a successful HTTP response."
        raise PDSLookupError(
            message,
            failure=ProviderFailure.HTTP_STATUS,
            upstream_status=response.status_code,
        )

    return _decode_response(response, signing_key)


def _decode_response(response, signing_key):
    try:
        envelope = response.json()
    except ValueError:
        message = "PDS did not return valid JSON."
        raise PDSLookupError(message, failure=ProviderFailure.RESPONSE) from None

    token = envelope.get("data") if isinstance(envelope, dict) else None
    if not isinstance(token, str) or not token.rpartition(".")[2]:
        message = "PDS did not return a JWT in its data field."
        raise PDSLookupError(message, failure=ProviderFailure.RESPONSE)

    try:
        if jwt.get_unverified_header(token).get("alg") != "HS256":
            message = "PDS returned a JWT with an unexpected algorithm."
            raise PDSLookupError(message, failure=ProviderFailure.RESPONSE)
        # Without a signing key, PDS supplies the data envelope over verified
        # HTTPS. This token is never used for authentication or authorization.
        return jwt.decode(
            token,
            key=signing_key or "",
            algorithms=["HS256"],
            options={"verify_signature": signing_key is not None},
        )
    except jwt.InvalidSignatureError:
        message = "PDS returned a JWT whose signature could not be verified."
        raise PDSLookupError(message, failure=ProviderFailure.SIGNATURE) from None
    except (jwt.PyJWTError, OverflowError, TypeError, ValueError):
        message = "PDS returned an invalid JWT."
        raise PDSLookupError(message, failure=ProviderFailure.RESPONSE) from None


def _clean_text(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or "\x00" in value:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def _required_text(row, field):
    value = _clean_text(row.get(field))
    if not value:
        message = "PDS returned incomplete household data."
        raise PDSLookupError(message, failure=ProviderFailure.RESPONSE)
    return value


def _comparable_text(value):
    return " ".join(normalize("NFKC", value).casefold().split())


def _household_identity(row):
    card_number = row.get("RationCardNo")
    if type(card_number) is int and card_number > 0:
        card_number = str(card_number)
    else:
        card_number = _required_text(row, "RationCardNo")
    return (
        card_number,
        _required_text(row, "district_name"),
        _required_text(row, "taluk_name"),
        _required_text(row, "village_name"),
    )


def _pincode(row):
    value = row.get("pincode")
    if type(value) is int:
        value = str(value)
    if isinstance(value, str):
        value = value.strip()
    if value is None or value == "":
        return None
    if not isinstance(value, str) or PINCODE.fullmatch(value) is None:
        message = "PDS returned an invalid household PIN code."
        raise PDSLookupError(message, failure=ProviderFailure.RESPONSE)
    return value


def _ration_card_row(row):
    # Use the canonical card number returned for the family. The lookup
    # identifier may also be a UFC, as shown in the provider documentation.
    return {
        "RationCardNo": row.get("pdsNewNumber"),
        "district_name": row.get("districtName"),
        "taluk_name": row.get("talukName"),
        "village_name": row.get("villageName"),
        "pincode": row.get("pincode"),
        "addressInEnglish": ", ".join(
            line
            for field in ("addressL1", "addressL2", "addressL3")
            if (line := _clean_text(row.get(field)))
        ),
        "name_in_english": row.get("nameEng"),
        "name_in_tamil": row.get("nameTam"),
        "sex": row.get("sex"),
        "dob": row.get("dob"),
        "mobileNumber": row.get("mobileNumber"),
        "AadharNumber": row.get("aadharNumber"),
        "FamilyRelationship": row.get("relation"),
        "ration_shop_code": row.get("rationShopCode"),
    }


def _normalize_household(payload, *, ration_card=False):
    result = payload.get("Result")
    if (
        not isinstance(result, dict)
        or result.get("Status") is not True
        or result.get("statusCode") != HTTPStatus.OK
        or not isinstance(result.get("Data"), list)
    ):
        message = "PDS did not return a successful household result."
        raise PDSLookupError(message, failure=ProviderFailure.RESPONSE)

    rows = result["Data"]
    if not rows:
        raise PDSHouseholdNotFound
    if len(rows) > MAX_MEMBERS or any(not isinstance(row, dict) for row in rows):
        message = "PDS returned invalid household members."
        raise PDSLookupError(message, failure=ProviderFailure.RESPONSE)

    if ration_card:
        rows = [_ration_card_row(row) for row in rows]

    first = _household_identity(rows[0])
    shared = tuple(map(_comparable_text, first))
    for row in rows[1:]:
        if tuple(map(_comparable_text, _household_identity(row))) != shared:
            message = "PDS returned members with inconsistent household details."
            raise PDSLookupError(message, failure=ProviderFailure.RESPONSE)

    card_number, district, taluk, village = first
    pincodes = {_pincode(row) for row in rows}
    pincodes.discard(None)
    if len(pincodes) > 1:
        message = "PDS returned members with inconsistent household PIN codes."
        raise PDSLookupError(message, failure=ProviderFailure.RESPONSE)

    addresses = [
        _clean_text(row.get("addressInEnglish"))
        or _clean_text(row.get("addressInTamil"))
        for row in rows
    ]
    address = next((value for value in addresses if value), None)
    if address is None or len(address) > MAX_ADDRESS_LENGTH:
        message = "PDS did not return a usable household address."
        raise PDSLookupError(message, failure=ProviderFailure.RESPONSE)

    shop_codes = [_clean_text(row.get("ration_shop_code")) for row in rows]
    shop_code = next((code for code in shop_codes if code), None)
    return PDSHousehold(
        card_number=card_number,
        address=address,
        district=district,
        taluk=taluk,
        village=village,
        pincode=next(iter(pincodes), None),
        members=tuple(_normalize_member(row) for row in rows),
        ration_shop_code=shop_code if shop_code and len(shop_code) <= 20 else None,
    )


def _normalize_member(row):
    name_tamil = _clean_text(row.get("name_in_tamil"))
    name = _clean_text(row.get("name_in_english")) or _required_text(
        row, "name_in_tamil"
    )
    sex = _clean_text(row.get("sex"))
    phone = _clean_text(row.get("mobileNumber")) or ""
    mobile = INDIAN_MOBILE.fullmatch(re.sub(r"[ -]", "", phone))
    masked_aadhaar = MASKED_AADHAAR.fullmatch(
        _clean_text(row.get("AadharNumber")) or ""
    )
    relationship = _clean_text(row.get("FamilyRelationship"))
    if relationship and (
        len(relationship) > MAX_RELATIONSHIP_LENGTH or relationship.upper() == "NULL"
    ):
        relationship = None
    return PDSMember(
        name=name,
        gender=PDS_GENDERS.get(sex.upper()) if sex else None,
        date_of_birth=_parse_date_of_birth(row.get("dob")),
        phone_number=f"+91{mobile[1]}" if mobile else None,
        relationship=relationship,
        source_reference=masked_aadhaar[1] if masked_aadhaar else None,
        name_tamil=name_tamil if name_tamil and len(name_tamil) <= 200 else None,
    )


def _parse_date_of_birth(value):
    value = _clean_text(value)
    if value is None or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    if (
        parsed.year < MIN_BIRTH_YEAR
        or parsed > datetime.now(ZoneInfo("Asia/Kolkata")).date()
    ):
        return None
    return parsed
