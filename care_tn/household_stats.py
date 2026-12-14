from django.db.models import Count, Q

from care.emr.models.organization import Organization, OrganizationUser
from care.security.authorization import AuthorizationHandler
from care_tn.household_status import VERIFIED, VISITED_NOT_VERIFIED, visit_tag_matches
from care_tn.models import Household
from care_tn.permissions import HouseholdPermissions


def organizations_with_household_access(user, organization_ids):
    organizations = {
        organization.external_id: organization
        for organization in Organization.objects.filter(
            external_id__in=organization_ids
        ).only("id", "external_id", "parent_cache")
    }
    requested = [
        organizations[organization_id]
        for organization_id in dict.fromkeys(organization_ids)
        if organization_id in organizations
    ]
    if user.is_superuser or not requested:
        return requested

    scope = {pk for org in requested for pk in (org.pk, *org.parent_cache)}
    roles = AuthorizationHandler().get_role_from_permissions(
        [
            HouseholdPermissions.can_view_tn_households.name,
            HouseholdPermissions.can_manage_tn_households.name,
        ]
    )
    assigned = set(
        OrganizationUser.objects.filter(
            user=user, role_id__in=roles, organization_id__in=scope
        ).values_list("organization_id", flat=True)
    )
    return [
        org for org in requested if assigned.intersection([org.pk, *org.parent_cache])
    ]


def household_stats(organizations):
    results = {
        org.pk: {
            "organization": org.external_id,
            "total": 0,
            "verified": 0,
            "not_verified": 0,
            "not_visited": 0,
        }
        for org in organizations
    }
    if not results:
        return []

    scope = list(results)
    owners = (
        Organization.objects.filter(Q(pk__in=scope) | Q(parent_cache__overlap=scope))
        .order_by()
        .values("pk")
    )
    # Aggregate each owning organization once even if several requested areas
    # overlap. EXISTS avoids duplicating households that have multiple tags.
    per_owner = (
        Household.objects.filter(organization_id__in=owners)
        .order_by()
        .values_list("organization_id", "organization__parent_cache")
        .annotate(
            total=Count("pk"),
            verified=Count("pk", filter=visit_tag_matches(VERIFIED)),
            visited=Count(
                "pk",
                filter=visit_tag_matches(VERIFIED, VISITED_NOT_VERIFIED),
            ),
        )
    )
    for owner_id, ancestors, total, verified, visited in per_owner.iterator():
        for organization_id in (owner_id, *ancestors):
            if summary := results.get(organization_id):
                summary["total"] += total
                summary["verified"] += verified
                summary["not_verified"] += visited - verified
                summary["not_visited"] += total - visited
    return list(results.values())


def facility_household_stats(households):
    totals = {"total": 0, "verified": 0, "not_verified": 0, "not_visited": 0}
    areas = []
    per_area = (
        households.order_by("organization__name")
        .values_list("organization__external_id", "organization__name")
        .annotate(
            total=Count("pk"),
            verified=Count("pk", filter=visit_tag_matches(VERIFIED)),
            visited=Count(
                "pk",
                filter=visit_tag_matches(VERIFIED, VISITED_NOT_VERIFIED),
            ),
        )
    )
    for organization, name, total, verified, visited in per_area:
        area = {
            "organization": organization,
            "name": name,
            "total": total,
            "verified": verified,
            "not_verified": visited - verified,
            "not_visited": total - visited,
        }
        areas.append(area)
        for key in totals:
            totals[key] += area[key]
    return {**totals, "areas": areas}
