"""Access that a role in a facility gives to its households and patients.

Care lets facility staff see a patient only through an active encounter. HSC
staff work with the people of their area without encounters, so a role in a
patient's primary facility also lets the user list and view that patient.
"""

from django.db.models import Q

from care.emr.models.organization import FacilityOrganizationUser
from care.emr.models.patient import Patient
from care.security.authorization import AuthorizationController, AuthorizationHandler
from care.security.permissions.patient import PatientPermissions
from care_tn.models import PatientPrimaryFacility

LIST_PATIENTS = PatientPermissions.can_list_patients.name


def facilities_with_permission(user, permissions):
    """Ids of the facilities where one of the user's roles has any of the
    permissions, in any of the facility's organizations."""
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


def primary_facility_patients(facility_ids):
    return PatientPrimaryFacility.objects.filter(
        facility_id__in=facility_ids, patient__deleted=False
    ).values("patient_id")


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
    """Adds the patients of the user's primary facilities to what Care allows.

    Only listing and viewing the patient record change: clinical data and
    every write still follow Care's rules.
    """

    def get_filtered_patients(self, qs, user):
        earlier = handler_before(PrimaryFacilityPatientAccess, "get_filtered_patients")
        if user.is_superuser:
            return earlier.get_filtered_patients(qs, user)
        facility_ids = list(facilities_with_permission(user, [LIST_PATIENTS]))
        if not facility_ids:
            return earlier.get_filtered_patients(qs, user)
        visible = earlier.get_filtered_patients(Patient.objects.all(), user)
        return qs.filter(
            Q(pk__in=visible.values("pk"))
            | Q(pk__in=primary_facility_patients(facility_ids))
        )

    def can_view_patient_obj(self, user, patient):
        earlier = handler_before(PrimaryFacilityPatientAccess, "can_view_patient_obj")
        if earlier.can_view_patient_obj(user, patient):
            return True
        return PatientPrimaryFacility.objects.filter(
            patient=patient,
            facility_id__in=facilities_with_permission(user, [LIST_PATIENTS]),
        ).exists()
