"""Which ration shops each facility (an HSC) serves.

The lookup is a through table between Care facilities and ration shop codes. Bulk
imports consult it before linking a household to a facility: the household's shop
must be mapped to that facility. Rows are keyed by facility slug and shop code, so
the same CSV loads on any instance.
"""

import csv
import re
from collections import Counter
from dataclasses import dataclass

from django.core.management.base import CommandError
from django.db import transaction

from care.facility.models.facility import Facility
from care_tn.models import (
    RATION_SHOP_CODE_MAX_LENGTH,
    FacilityRationShop,
    RationShop,
    normalize_shop_code,
)

CSV_FIELDS = ("facility_slug", "ration_shop_code")
SHOP_CODE = re.compile(rf"[0-9A-Z]{{4,{RATION_SHOP_CODE_MAX_LENGTH}}}")


@dataclass(frozen=True)
class ShopLink:
    facility_slug: str
    code: str


def parse_link(row):
    if None in row or None in row.values():
        raise ValueError("wrong number of fields")
    row = {key: value.strip() for key, value in row.items()}
    code = normalize_shop_code(row["ration_shop_code"])
    if not SHOP_CODE.fullmatch(code):
        raise ValueError(f"invalid ration shop code {row['ration_shop_code']!r}")
    if not row["facility_slug"]:
        raise ValueError("missing facility slug")
    return ShopLink(row["facility_slug"], code)


def read_links(path):
    links, seen = [], set()
    try:
        with path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file, strict=True)
            if tuple(reader.fieldnames or ()) != CSV_FIELDS:
                raise CommandError(f"{path}: expected columns {', '.join(CSV_FIELDS)}")
            for row in reader:
                try:
                    link = parse_link(row)
                    if (link.facility_slug, link.code) in seen:
                        raise ValueError("duplicate facility and shop")
                except ValueError as error:
                    raise CommandError(f"{path}:{reader.line_num}: {error}") from error
                seen.add((link.facility_slug, link.code))
                links.append(link)
    except (OSError, UnicodeError, csv.Error) as error:
        raise CommandError(f"Could not read {path}: {error}") from error
    if not links:
        raise CommandError(f"{path}: no ration shops found")
    return links


def facilities_by_slug(slugs):
    facilities = {}
    for facility in Facility.objects.filter(extensions__core__slug__in=list(slugs)):
        slug = facility.extensions["core"]["slug"]
        if slug in facilities:
            raise CommandError(f"More than one facility has slug {slug}")
        facilities[slug] = facility
    if missing := set(slugs) - facilities.keys():
        raise CommandError(
            f"Missing facilities {sorted(missing)}. Run import_tn_facilities first."
        )
    return facilities


@transaction.atomic
def import_links(links, *, prune=False, dry_run=False):
    """Create the listed links. Returns counts by outcome.

    With prune, links of the listed facilities that the file omits are deleted.
    Links of other facilities are never touched.
    """
    counts = Counter()
    facilities = facilities_by_slug({link.facility_slug for link in links})
    shops = {shop.code: shop for shop in RationShop.objects.all()}
    existing = {
        (row.facility_id, row.ration_shop.code): row
        for row in FacilityRationShop.objects.filter(
            facility__in=facilities.values()
        ).select_related("ration_shop")
    }
    listed = set()
    for link in links:
        facility = facilities[link.facility_slug]
        shop = shops.get(link.code)
        if shop is None:
            shop = shops[link.code] = RationShop.objects.create(code=link.code)
            counts["shops created"] += 1
        listed.add((facility.pk, link.code))
        if (facility.pk, link.code) in existing:
            counts["unchanged"] += 1
        else:
            FacilityRationShop.objects.create(facility=facility, ration_shop=shop)
            counts["created"] += 1
    if prune:
        stale = [row.pk for key, row in existing.items() if key not in listed]
        FacilityRationShop.objects.filter(pk__in=stale).delete()
        counts["pruned"] += len(stale)
    if dry_run:
        transaction.set_rollback(True)
    return counts


def facility_shops(facility):
    """The codes of the facility's mapped shops."""
    return set(
        FacilityRationShop.objects.filter(facility=facility).values_list(
            "ration_shop__code", flat=True
        )
    )


def facility_for_shop(code):
    """The one facility serving the shop, or None when no facility or several do."""
    code = normalize_shop_code(code)
    if not code:
        return None
    links = list(
        FacilityRationShop.objects.filter(
            ration_shop__code=code, facility__deleted=False
        ).select_related("facility")[:2]
    )
    return links[0].facility if len(links) == 1 else None
