import csv
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import batched

from care.emr.models.organization import Organization
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

CSV_FIELDS = ("key", "parent_key", "name", "kind", "ward_number", "source_metadata")
LSG_ROOT = ("lgd:state:33", "LSGD")
SOURCE_FIELD = "care_tn_geography"
BATCH_SIZE = 500
ROOTS_LOCK_ID = 0x43415245544E4F52
NAME_MAX_LENGTH = Organization._meta.get_field("name").max_length  # noqa: SLF001
PARENT_KINDS = {
    "district": {"state"},
    "block_panchayat": {"district"},
    "grama_panchayat": {"block_panchayat"},
    "town_panchayat": {"district"},
    "municipality": {"district"},
    "corporation": {"district"},
    "ward": {"town_panchayat", "municipality", "corporation", "grama_panchayat"},
}


@dataclass(slots=True)
class Location:
    key: str
    parent_key: str
    name: str
    kind: str
    ward_number: int | None
    source_metadata: dict
    depth: int


@dataclass
class Geography:
    levels: dict[int, list[Location]] = field(default_factory=lambda: defaultdict(list))
    children: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    counts: Counter[str] = field(default_factory=Counter)


def read_geography(path):
    geography = Geography()
    locations = {}
    ward_numbers = set()
    ward_codes = set()
    try:
        with path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file, strict=True)
            if tuple(reader.fieldnames or ()) != CSV_FIELDS:
                msg = f"{path}: expected columns {', '.join(CSV_FIELDS)}"
                raise CommandError(msg)
            for row in reader:
                try:
                    location = parse_location(row, locations)
                    if location.kind == "ward":
                        identity = (location.parent_key, location.ward_number)
                        if identity in ward_numbers:
                            raise ValueError(f"duplicate ward number {identity}")
                        ward_numbers.add(identity)
                        for code in location.source_metadata["lgd_ward_codes"]:
                            if code in ward_codes:
                                raise ValueError(f"duplicate LGD ward code {code}")
                            ward_codes.add(code)
                except ValueError as error:
                    msg = f"{path}:{reader.line_num}: {error}"
                    raise CommandError(msg) from error
                locations[location.key] = location
                geography.levels[location.depth].append(location)
                geography.counts[location.kind] += 1
                if location.parent_key:
                    geography.children[location.parent_key].add(location.kind)
    except (OSError, UnicodeError, csv.Error) as error:
        msg = f"Could not read geography CSV {path}: {error}"
        raise CommandError(msg) from error
    if not locations:
        msg = f"{path}: geography CSV contains no locations"
        raise CommandError(msg)
    return geography


def parse_location(row, locations):
    if None in row or any(value is None for value in row.values()):
        raise ValueError("wrong number of fields")
    key, parent_key, name, kind, ward, source = (
        row[field].strip() for field in CSV_FIELDS
    )
    if not key or key in locations:
        msg = f"missing or duplicate location key {key!r}"
        raise ValueError(msg)
    if not name or len(name) > NAME_MAX_LENGTH:
        msg = f"invalid organization name for {key!r}"
        raise ValueError(msg)
    if not parent_key:
        if (key, name) != LSG_ROOT or kind != "state":
            msg = f"{key!r} has no parent and is not the LSGD root"
            raise ValueError(msg)
        depth = 0
    else:
        parent = locations.get(parent_key)
        if parent is None:
            msg = f"{key!r} has unknown or unordered parent {parent_key!r}"
            raise ValueError(msg)
        if parent.kind not in PARENT_KINDS.get(kind, ()):
            msg = f"invalid parent type {parent.kind!r} for {kind!r} {key!r}"
            raise ValueError(msg)
        depth = parent.depth + 1

    ward_number = None
    if kind == "ward" and ward.isascii() and ward.isdecimal() and int(ward) > 0:
        ward_number = int(ward)
    elif kind == "ward" or ward:
        msg = f"invalid ward number for {kind!r} {key!r}"
        raise ValueError(msg)
    source_metadata = json.loads(source) if source else {}
    if not isinstance(source_metadata, dict):
        msg = f"source_metadata must be a JSON object for {key!r}"
        raise ValueError(msg)
    namespace = kind if kind in {"state", "district", "ward"} else "body"
    if kind == "ward":
        codes = source_metadata.get("lgd_ward_codes")
        if not isinstance(codes, list) or not codes:
            raise ValueError(f"missing LGD ward codes at {key!r}")
    else:
        codes = [source_metadata.get("lgd_code")]
    if not all(
        isinstance(code, str) and code.isascii() and code.isdecimal() for code in codes
    ):
        raise ValueError(f"invalid LGD codes at {key!r}")
    if key != f"lgd:{namespace}:{codes[0]}":
        raise ValueError(f"LGD source key does not match codes at {key!r}")

    return Location(key, parent_key, name, kind, ward_number, source_metadata, depth)


def organization_metadata(location, child_kinds):
    metadata = {
        "country": "India",
        "govt_org_type": location.kind,
        SOURCE_FIELD: {"key": location.key, "source": location.source_metadata},
    }
    if location.key == LSG_ROOT[0]:
        metadata["care_tn_hierarchy"] = "lsgd"
    if child_kinds and location.kind == "district":
        metadata["govt_org_children_type"] = "local_body"
    elif len(child_kinds) == 1:
        metadata["govt_org_children_type"] = next(iter(child_kinds))
    if location.ward_number is not None:
        metadata["govt_org_id"] = location.ward_number
    return metadata


def imported_organizations():
    # Include soft-deleted locations in the identity check.
    locations = Organization._base_manager.filter(  # noqa: SLF001
        org_type="govt",
        metadata__care_tn_geography__key__startswith="lgd:",
    ).values_list("metadata__care_tn_geography__key", "pk", "parent_id")
    keys = {}
    for key, pk, parent_id in locations.iterator(chunk_size=BATCH_SIZE):
        if key in keys:
            message = f"More than one existing organization has source key {key!r}"
            raise CommandError(message)
        keys[key] = (pk, parent_id)
    return keys


def existing_organizations(batch, parents, keys):
    # An existing soft-deleted match must not silently produce a duplicate.
    organizations = Organization._base_manager.filter(org_type="govt").only(  # noqa: SLF001
        "id",
        "parent_id",
        "root_org_id",
        "name",
        "parent_cache",
        "level_cache",
        "metadata",
        "deleted",
        "has_children",
    )
    if batch[0].depth == 0:
        root = batch[0]
        root_match = Q(name__iexact=root.name) | Q(metadata__care_tn_hierarchy="lsgd")
        if root.key in keys:
            root_match |= Q(pk=keys[root.key][0])
        organizations = organizations.filter(root_match, parent__isnull=True)
        roots = list(organizations)
        if len(roots) > 1:
            raise CommandError("Multiple organizations match the LSGD root")
        if roots:
            metadata = roots[0].metadata
            source = metadata.get(SOURCE_FIELD)
            if metadata.get("care_tn_hierarchy") not in (None, "lsgd") or (
                source is not None
                and (not isinstance(source, dict) or source.get("key") != root.key)
            ):
                raise CommandError("Conflicting hierarchy on LSGD root")
        return {(None, root.key): roots}, defaultdict(list)
    organizations = organizations.filter(
        parent_id__in={parents[location.parent_key].pk for location in batch}
    )
    by_key, by_name = defaultdict(list), defaultdict(list)
    for organization in organizations.iterator(chunk_size=BATCH_SIZE):
        source = organization.metadata.get(SOURCE_FIELD)
        if isinstance(source, dict) and source.get("key"):
            by_key[organization.parent_id, source["key"]].append(organization)
        else:
            by_name[organization.parent_id, organization.name.casefold()].append(
                organization
            )
    return by_key, by_name


def match_organization(location, parent_id, by_key, by_name):
    matches = by_key[parent_id, location.key] or [
        organization
        for organization in by_name[parent_id, location.name.casefold()]
        if organization.metadata.get("govt_org_type") in (None, location.kind)
        and organization.metadata.get(SOURCE_FIELD) is None
        and (
            location.ward_number is None
            or organization.metadata.get("govt_org_id")
            in (None, location.ward_number, str(location.ward_number))
        )
    ]
    if len(matches) > 1:
        msg = f"Ambiguous existing organizations for {location.key!r} ({location.name})"
        raise CommandError(msg)
    if matches and matches[0].deleted:
        msg = f"Organization {location.key!r} ({location.name}) was soft-deleted"
        raise CommandError(msg)
    return matches[0] if matches else None


def check_hierarchy(organization, location, root_id, parent_cache):
    if (
        organization.root_org_id != root_id
        or organization.parent_cache != parent_cache
        or organization.level_cache != location.depth
    ):
        msg = (
            f"Existing organization {organization.pk} has inconsistent hierarchy caches"
        )
        raise CommandError(msg)
    if organization.metadata.get("govt_org_type") not in (None, location.kind):
        msg = (
            f"Existing organization {organization.pk} has a conflicting government type"
        )
        raise CommandError(msg)


def apply_batch(batch, geography, parents, keys, counts):
    by_key, by_name = existing_organizations(batch, parents, keys)
    created, updated = [], []
    for location in batch:
        parent = parents.get(location.parent_key)
        parent_id = parent.pk if parent else None
        previous = keys.get(location.key)
        if previous is not None and previous[1] != parent_id:
            message = f"Cannot reparent existing organization {location.key!r} ({location.name})"
            raise CommandError(message)
        root_id = (parent.root_org_id or parent_id) if parent else None
        parent_cache = [*parent.parent_cache, parent_id] if parent else []
        child_kinds = geography.children.get(location.key, set())
        metadata = organization_metadata(location, child_kinds)
        organization = match_organization(location, parent_id, by_key, by_name)
        if organization is None:
            # Match the fields normally filled by Organization.set_organization_cache().
            organization = Organization(
                name=location.name,
                org_type="govt",
                system_generated=True,
                parent_id=parent_id,
                root_org_id=root_id,
                parent_cache=parent_cache,
                level_cache=location.depth,
                has_children=bool(child_kinds),
                metadata=metadata,
            )
            created.append(organization)
        else:
            check_hierarchy(organization, location, root_id, parent_cache)
            merged_metadata = organization.metadata | metadata
            has_children = organization.has_children or bool(child_kinds)
            if (
                merged_metadata != organization.metadata
                or has_children != organization.has_children
            ):
                organization.metadata = merged_metadata
                organization.has_children = has_children
                organization.modified_date = timezone.now()
                updated.append(organization)
            else:
                counts["unchanged"] += 1

        if child_kinds:
            parents[location.key] = organization

    if created:
        Organization.objects.bulk_create(created, batch_size=BATCH_SIZE)
        counts["created"] += len(created)
    if updated:
        Organization.objects.bulk_update(
            updated,
            ("metadata", "has_children", "modified_date"),
            batch_size=BATCH_SIZE,
        )
        counts["updated"] += len(updated)


def adopt_lsg_root(external_id):
    """Make an existing top-level organization the LSGD root.

    Care can already hold the same LGD tree under a root with another name, such as
    "Tamil Nadu". Adopting that root lets the import match the tree by name instead
    of building a second copy.
    """
    roots = Organization._base_manager.filter(  # noqa: SLF001
        org_type="govt", parent__isnull=True
    )
    root = roots.select_for_update().filter(external_id=external_id).first()
    if root is None or root.deleted or not root.active:
        msg = f"No active top-level government organization has ID {external_id}"
        raise CommandError(msg)
    if root.metadata.get("care_tn_hierarchy") not in (None, "lsgd"):
        msg = f"{root.name} already belongs to another hierarchy"
        raise CommandError(msg)
    others = roots.filter(
        Q(metadata__care_tn_hierarchy="lsgd") | Q(name__iexact=LSG_ROOT[1])
    ).exclude(pk=root.pk)
    if others.exists():
        msg = "Another top-level organization is already the LSGD root"
        raise CommandError(msg)
    if root.metadata.get("care_tn_hierarchy") != "lsgd":
        root.metadata = {**root.metadata, "care_tn_hierarchy": "lsgd"}
        root.modified_date = timezone.now()
        root.save(update_fields=["metadata", "modified_date"])
    return root


@transaction.atomic
def import_organizations(geography, adopt_root=None):
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [ROOTS_LOCK_ID])
    if adopt_root is not None:
        adopt_lsg_root(adopt_root)
    counts = Counter()
    parents = {}
    keys = imported_organizations()
    for _, locations in sorted(geography.levels.items()):
        for batch in batched(locations, BATCH_SIZE, strict=False):
            apply_batch(batch, geography, parents, keys, counts)
    return counts
