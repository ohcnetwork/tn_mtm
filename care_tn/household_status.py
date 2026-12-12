from django.db.models import Exists, OuterRef

from care_tn.models import Household, normalize_household_tag

VERIFIED = normalize_household_tag("Address verified")
VISITED_NOT_VERIFIED = normalize_household_tag("Visited, not verified")
VISIT_STATUSES = ("verified", "not_verified", "not_visited")


def visit_tag_matches(*labels):
    return Exists(
        Household.tags.through.objects.filter(
            household_id=OuterRef("pk"),
            householdtag__organization_id=OuterRef("organization_id"),
            householdtag__normalized_name__in=labels,
        )
    )


def filter_by_visit_status(households, visit_status):
    if visit_status == "not_visited":
        return households.filter(~visit_tag_matches(VERIFIED, VISITED_NOT_VERIFIED))
    verified = visit_tag_matches(VERIFIED)
    if visit_status == "verified":
        return households.filter(verified)
    return households.filter(visit_tag_matches(VISITED_NOT_VERIFIED), ~verified)
