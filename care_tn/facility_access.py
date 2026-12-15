"""Access that a role in a facility gives to its households and patients.

Care lets facility staff reach a patient only through an active encounter. HSC
staff serve the people of their area without encounters, so a role with
``can_list_patients`` in a patient's primary facility also lets the user list
and view that patient. Care lets anyone who can view a patient list and open
the patient's encounters, so HSC staff can too, as area staff can. Clinical
data checked with ``can_view_clinical_data``, questionnaire responses and
every change to a patient keep Care's rules.
"""

from care.emr.models.organization import FacilityOrganizationUser
from care.security.authorization import AuthorizationController, AuthorizationHandler
from care.security.permissions.patient import PatientPermissions
from care_tn.models import PatientPrimaryFacility

LIST_PATIENTS = PatientPermissions.can_list_patients.name


def facilities_with_permission(user, permissions):
    """Ids of the facilities where one of the user's roles, in any of the
    facility's organizations, has any of the permissions."""
    roles = AuthorizationHandler().get_role_from_permissions(permissions)
    return FacilityOrganizationUser.objects.filter(
        user=user,
        role_id__in=roles,
        organization__deleted=False,
        organization__facility__deleted=False,
    ).values_list("organization__facility_id", flat=True)


def has_facility_permission(user, facility, permissions):
    if user.is_superuser:
        return True
    if facility is None or facility.deleted:
        return False
    return (
        facilities_with_permission(user, permissions)
        .filter(organization__facility=facility)
        .exists()
    )


def handler_before(handler, name):
    """The handler that would answer ``name`` if ``handler`` were not
    registered, so that the override keeps Care's and earlier plugs' rules."""
    previous = None
    for controller in (
        AuthorizationController.internal_authz_controllers
        + AuthorizationController.override_authz_controllers
    ):
        if controller is handler:
            break
        if callable(getattr(controller, name, None)):
            previous = controller
    return previous()


class PrimaryFacilityPatientAccess(AuthorizationHandler):
    """Adds the patients of the user's primary facilities to what the earlier
    handlers allow."""

    def get_filtered_patients(self, qs, user):
        earlier = handler_before(PrimaryFacilityPatientAccess, "get_filtered_patients")
        visible = earlier.get_filtered_patients(qs, user)
        if user.is_superuser:
            return visible
        facility_ids = list(facilities_with_permission(user, [LIST_PATIENTS]))
        if not facility_ids:
            return visible
        primary = PatientPrimaryFacility.objects.filter(
            facility_id__in=facility_ids
        ).values("patient_id")
        # Handlers narrow the queryset they are given, so both sides are
        # subsets of qs and their union reads the patients once.
        return visible | qs.filter(pk__in=primary)

    def can_view_patient_obj(self, user, patient):
        earlier = handler_before(PrimaryFacilityPatientAccess, "can_view_patient_obj")
        if earlier.can_view_patient_obj(user, patient):
            return True
        return PatientPrimaryFacility.objects.filter(
            patient=patient,
            facility_id__in=facilities_with_permission(user, [LIST_PATIENTS]),
        ).exists()
