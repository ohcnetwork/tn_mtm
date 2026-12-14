"""Create Care facilities from the pilot register, keyed by extensions.core.slug."""

import csv
import json
import re
from dataclasses import dataclass

from care.emr.extensions.base import ExtensionResource
from care.emr.models.organization import Organization
from care.emr.registries.extensions.registry import ExtensionRegistry
from care.facility.models.facility import REVERSE_REVERSE_FACILITY_TYPES, Facility
from care.security.authorization import AuthorizationController
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.models import Q
from django.db.models.functions import Lower, Trim
from jsonschema.exceptions import ValidationError as SchemaError

FIELDS = (
    "facility_slug",
    "name",
    "facility_type",
    "phc_slug",
    "geo_key",
    "address",
    "pincode",
    "phone_number",
    "is_public",
    "description",
    "extensions",
)
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
FACILITY_LOCK = 0x43415245544E4641


@dataclass
class Entry:
    slug: str
    geo_key: str
    facility: Facility


def parse_entry(row):
    if None in row or None in row.values():
        raise ValueError("wrong number of fields")
    row = {k: v.strip() for k, v in row.items()}
    slug = row["facility_slug"]
    if not SLUG.fullmatch(slug) or not SLUG.fullmatch(row["phc_slug"]):
        raise ValueError("expected lowercase facility and PHC slugs")
    if not row["geo_key"].startswith("lgd:"):
        raise ValueError("expected an LSG source key")
    if row["facility_type"] not in REVERSE_REVERSE_FACILITY_TYPES:
        raise ValueError("unknown Care facility type")
    if row["is_public"].lower() not in {"false", "true"}:
        raise ValueError("is_public must be true or false")
    if row["pincode"] and not re.fullmatch(r"[1-9][0-9]{5}", row["pincode"]):
        raise ValueError("expected a six-digit Indian PIN code or an empty cell")

    extensions = json.loads(row["extensions"])
    if not isinstance(extensions, dict) or set(extensions) != {"core"}:
        raise ValueError("extensions must contain one core object")
    core = extensions["core"]
    if (
        not isinstance(core, dict)
        or core.get("slug") != slug
        or core.get("phc_slug") != row["phc_slug"]
    ):
        raise ValueError("facility_slug and phc_slug must match the core extension")
    handler = ExtensionRegistry.get_extension_obj(
        ExtensionResource.facility.value, "core"
    )
    if handler is None:
        raise CommandError("Care's core facility extension is unavailable")
    handler.validate(core)
    extensions["core"] = handler.serialize_extensions(core)
    if (
        not isinstance(extensions["core"], dict)
        or extensions["core"].get("slug") != slug
    ):
        raise ValueError("the extension did not preserve the facility slug")

    # Care's database allows an unknown PIN. The API create spec requires an integer.
    facility = Facility(
        name=row["name"],
        description=row["description"],
        facility_type=REVERSE_REVERSE_FACILITY_TYPES[row["facility_type"]],
        address=row["address"],
        pincode=int(row["pincode"]) if row["pincode"] else None,
        phone_number=row["phone_number"],
        is_public=row["is_public"].lower() == "true",
        features=[],
        extensions=extensions,
    )
    for field in ("name", "facility_type", "address", "phone_number"):
        facility._meta.get_field(field).clean(getattr(facility, field), facility)
    return Entry(slug, row["geo_key"], facility)


def read_facilities(path):
    entries = []
    names, slugs = set(), set()
    try:
        with path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file, strict=True)
            if tuple(reader.fieldnames or ()) != FIELDS:
                raise CommandError(f"{path}: expected columns {', '.join(FIELDS)}")
            for row in reader:
                try:
                    entry = parse_entry(row)
                    name = entry.facility.name.casefold()
                    if entry.slug in slugs or name in names:
                        raise ValueError("duplicate facility name or slug")
                except (ValueError, ValidationError, SchemaError) as error:
                    raise CommandError(f"{path}:{reader.line_num}: {error}") from error
                slugs.add(entry.slug)
                names.add(name)
                entries.append(entry)
    except (OSError, UnicodeError, csv.Error) as error:
        raise CommandError(f"Could not read {path}: {error}") from error
    if not entries:
        raise CommandError("No facilities found")
    return entries


def resolve_locations(entries):
    keys = {entry.geo_key for entry in entries}
    locations = {}
    for org in Organization._base_manager.filter(
        org_type="govt", metadata__care_tn_geography__key__in=list(keys)
    ).select_related("root_org"):
        key = org.metadata["care_tn_geography"]["key"]
        root = org.root_org or org
        if (
            key in locations
            or org.deleted
            or not org.active
            or root.deleted
            or not root.active
        ):
            raise CommandError(f"Ambiguous or inactive LSG location {key}")
        if root.metadata.get("care_tn_hierarchy") != "lsgd":
            raise CommandError(f"{key} is outside the LSGD hierarchy")
        locations[key] = org
    if missing := keys - locations.keys():
        raise CommandError(
            f"Missing LSG locations {sorted(missing)}. Run import_tn_lsg first."
        )
    return locations


@transaction.atomic
def import_facilities(entries, username, *, dry_run):
    user_model = get_user_model()
    try:
        creator = user_model.objects.get(username=username, is_active=True)
    except user_model.DoesNotExist:
        raise CommandError(
            "Specify an active Care username with --created-by"
        ) from None
    if not AuthorizationController.call("can_create_facility", creator):
        raise CommandError("The selected user cannot create facilities")
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [FACILITY_LOCK])
    locations = resolve_locations(entries)
    results = []
    for entry in entries:
        obj = entry.facility
        obj.geo_organization = locations[entry.geo_key]
        matches = list(
            Facility._base_manager.annotate(normalized=Lower(Trim("name"))).filter(
                Q(extensions__core__slug__iexact=entry.slug)
                | Q(normalized=obj.name.lower())
            )[:2]
        )
        if matches:
            previous = matches[0]
            prior_core = previous.extensions.get("core")
            if (
                len(matches) != 1
                or previous.deleted
                or not previous.is_active
                or previous.name.strip().casefold() != obj.name.casefold()
                or previous.geo_organization_id != obj.geo_organization_id
                or previous.facility_type != obj.facility_type
                or not isinstance(prior_core, dict)
                or any(
                    prior_core.get(key) != value
                    for key, value in obj.extensions["core"].items()
                )
            ):
                raise CommandError(f"Conflicting existing facility for {entry.slug}")
            results.append((entry.slug, previous.external_id, "existing"))
            continue
        if dry_run:
            results.append((entry.slug, None, "planned"))
            continue
        # Facility.save provisions the root organization, administrator and caches.
        obj.created_by = creator
        obj.save()
        results.append((entry.slug, obj.external_id, "created"))
    return results
