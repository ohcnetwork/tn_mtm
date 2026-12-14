from uuid import uuid4

from rest_framework import status
from rest_framework.test import APITestCase

from care.emr.models.organization import (
    FacilityOrganizationUser,
    Organization,
    OrganizationUser,
)
from care.emr.models.patient import (
    Patient,
    PatientIdentifier,
    PatientIdentifierConfig,
)
from care.emr.models.tag_config import TagConfig
from care.facility.models.facility import REVERSE_REVERSE_FACILITY_TYPES, Facility
from care.security.models import PermissionModel, RoleModel, RolePermission
from care.security.permissions.base import PermissionController
from care.security.permissions.patient import PatientPermissions
from care.security.permissions.patient_identifier_config import (
    PatientIdentifierConfigPermissions,
)
from care.security.roles.role import RoleContext
from care.users.models import User
from care_tn.models import PatientPrimaryFacility

LIST_PATIENTS = PatientPermissions.can_list_patients.name
READ_IDENTIFIER_CONFIGS = (
    PatientIdentifierConfigPermissions.can_read_patient_identifier_config.name
)
PEOPLE_URL = "/api/care_tn/people/"


def make_facility(name, creator):
    return Facility.objects.create(
        name=name,
        facility_type=REVERSE_REVERSE_FACILITY_TYPES["Other"],
        address="Annagramam",
        created_by=creator,
    )


class PrimaryFacilityAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="tn-primary-facility-user")
        cls.admin = User.objects.create_user(
            username="tn-primary-facility-superuser", is_superuser=True
        )
        cls.parent = Organization.objects.create(name="District", org_type="govt")
        cls.organization = Organization.objects.create(
            name="Ward", org_type="govt", parent=cls.parent
        )
        cls.sibling = Organization.objects.create(
            name="Other Ward", org_type="govt", parent=cls.parent
        )
        cls.facility = make_facility("Aviyanur HSC", cls.admin)
        cls.other_facility = make_facility("Oraiyur HSC", cls.admin)
        cls.patient = cls.create_patient("Visible Patient", cls.facility)
        cls.hidden = cls.create_patient(
            "Hidden Patient", cls.facility, organization=cls.sibling
        )
        cls.elsewhere = cls.create_patient("Elsewhere Patient", cls.other_facility)
        cls.create_patient("Unassigned Patient", None)
        cls.instance_tag = TagConfig.objects.create(
            display="Follow-up", category="other", status="active", resource="patient"
        )
        cls.facility_tag = TagConfig.objects.create(
            display="Visited",
            category="other",
            status="active",
            resource="patient",
            facility=cls.facility,
        )

    @classmethod
    def create_patient(cls, name, facility, *, organization=None):
        patient = Patient.objects.create(
            name=name,
            year_of_birth=1990,
            geo_organization=organization or cls.organization,
        )
        if facility:
            PatientPrimaryFacility.objects.create(patient=patient, facility=facility)
        return patient

    def setUp(self):
        self.client.force_authenticate(self.user)

    def grant(self, organization, *slugs):
        role = self.make_role(RoleContext.GOVT_ORG, *slugs)
        OrganizationUser.objects.create(
            organization=organization, user=self.user, role=role
        )

    def grant_in_facility(self, facility, *slugs):
        role = self.make_role(RoleContext.FACILITY, *slugs)
        FacilityOrganizationUser.objects.create(
            organization=facility.default_internal_organization,
            user=self.user,
            role=role,
        )

    @staticmethod
    def make_role(context, *slugs):
        metadata = PermissionController.get_permissions()
        role = RoleModel.objects.create(
            name=f"Test role {uuid4()}", contexts=[context.value]
        )
        for slug in slugs:
            permission, _ = PermissionModel.objects.get_or_create(
                slug=slug,
                defaults={
                    "name": metadata[slug].name,
                    "description": metadata[slug].description,
                    "context": metadata[slug].context.value,
                },
            )
            RolePermission.objects.create(role=role, permission=permission)
        return role

    @staticmethod
    def identify(patient, config, value):
        PatientIdentifier.objects.create(patient=patient, config=config, value=value)

    def link(self, patient):
        return PatientPrimaryFacility.objects.get(patient=patient)

    def assert_people(self, query, *patients):
        response = self.client.get(PEOPLE_URL, query)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["count"], len(patients))
        self.assertCountEqual(
            [person["patient"]["id"] for person in response.data["results"]],
            [str(patient.external_id) for patient in patients],
        )
        return response.data["results"]

    def tag(self, patient, *, instance=(), facility=()):
        patient.instance_tags = [tag.id for tag in instance]
        patient.facility_tags = {str(self.facility.id): [tag.id for tag in facility]}
        patient.save(update_fields=["instance_tags", "facility_tags"])

    def test_listing_requires_authentication(self):
        self.client.force_authenticate(user=None)
        response = self.client.get(PEOPLE_URL)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_list_contains_only_patients_care_lets_the_user_list(self):
        self.assert_people({"facility": self.facility.external_id})

        self.grant(self.organization, LIST_PATIENTS)
        [person] = self.assert_people(
            {"facility": self.facility.external_id}, self.patient
        )
        self.assertEqual(
            person,
            {
                "id": str(self.link(self.patient).external_id),
                "patient": {
                    "id": str(self.patient.external_id),
                    "name": "Visible Patient",
                    "gender": "",
                    "year_of_birth": 1990,
                },
                "facility": str(self.facility.external_id),
                "instance_tags": [],
                "facility_tags": [],
            },
        )
        self.assert_people({}, self.patient, self.elsewhere)
        self.assert_people({"patient": self.elsewhere.external_id}, self.elsewhere)
        self.assert_people({"patient": self.hidden.external_id})

        self.client.force_authenticate(self.admin)
        self.assert_people(
            {"facility": self.facility.external_id}, self.patient, self.hidden
        )

    def test_deleted_patients_and_facilities_are_excluded(self):
        self.client.force_authenticate(self.admin)
        Patient.objects.filter(pk=self.hidden.pk).update(deleted=True)
        Facility.objects.filter(pk=self.other_facility.pk).update(deleted=True)
        self.assert_people({}, self.patient)

    def test_tag_filter_matches_instance_and_facility_tags(self):
        self.client.force_authenticate(self.admin)
        self.tag(
            self.patient, instance=[self.instance_tag], facility=[self.facility_tag]
        )
        self.tag(self.hidden, instance=[self.instance_tag])
        both = [self.instance_tag.external_id, self.facility_tag.external_id]
        facility = {"facility": self.facility.external_id}

        [person] = self.assert_people(
            {**facility, "tags": self.facility_tag.external_id}, self.patient
        )
        self.assertEqual(
            [tag["display"] for tag in person["instance_tags"]], ["Follow-up"]
        )
        self.assertEqual(
            [tag["display"] for tag in person["facility_tags"]], ["Visited"]
        )
        self.assertEqual(
            str(person["facility_tags"][0]["id"]), str(self.facility_tag.external_id)
        )
        self.assert_people({**facility, "tags": both}, self.patient, self.hidden)
        self.assert_people(
            {**facility, "tags": both, "tags_behavior": "all"}, self.patient
        )
        partly_unknown = [self.instance_tag.external_id, uuid4()]
        self.assert_people(
            {**facility, "tags": partly_unknown}, self.patient, self.hidden
        )
        self.assert_people({**facility, "tags": partly_unknown, "tags_behavior": "all"})
        self.assert_people({**facility, "tags": uuid4()})

    def test_name_filter_matches_part_of_the_patient_name(self):
        self.client.force_authenticate(self.admin)
        self.assert_people({"name": "visi"}, self.patient)
        self.assert_people(
            {"name": " PATIENT ", "facility": self.facility.external_id},
            self.patient,
            self.hidden,
        )
        self.assert_people({"name": ""}, self.patient, self.hidden, self.elsewhere)
        self.assert_people({"name": "Unassigned"})

    def test_identifier_filter_matches_like_care_patient_search(self):
        self.client.force_authenticate(self.admin)
        exact = PatientIdentifierConfig.objects.create(status="active")
        partial = PatientIdentifierConfig.objects.create(
            status="active",
            config={"retrieve_config": {"retrieve_partial_search": True}},
        )
        self.identify(self.patient, exact, "TN-123")
        self.identify(self.hidden, exact, "TN-1234")
        self.identify(self.patient, partial, "Ward 7 North")
        self.identify(self.hidden, partial, "ward 7 south")
        self.identify(self.elsewhere, partial, "TN-123")

        def search(config, value):
            return {"identifier_config": config.external_id, "identifier": value}

        # Without partial search the whole value must match exactly.
        self.assert_people(search(exact, "TN-123"), self.patient)
        self.assert_people(search(exact, " TN-1234 "), self.hidden)
        self.assert_people(search(exact, "tn-123"))
        self.assert_people(search(exact, "TN"))

        # With it, every word must appear in the value, in any case or order.
        self.assert_people(search(partial, "7 WARD"), self.patient, self.hidden)
        self.assert_people(search(partial, "north"), self.patient)
        self.assert_people(search(partial, "TN-123"), self.elsewhere)
        self.assert_people(search(partial, "ward east"))

    def test_facility_identifier_configs_need_permission_in_the_facility(self):
        self.grant(self.organization, LIST_PATIENTS)
        config = PatientIdentifierConfig.objects.create(
            status="active", facility=self.facility
        )
        self.identify(self.patient, config, "HSC-1")
        query = {"identifier_config": config.external_id, "identifier": "HSC-1"}

        response = self.client.get(PEOPLE_URL, query)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.grant_in_facility(self.other_facility, READ_IDENTIFIER_CONFIGS)
        response = self.client.get(PEOPLE_URL, query)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.grant_in_facility(self.facility, READ_IDENTIFIER_CONFIGS)
        self.assert_people(query, self.patient)

    def test_invalid_filters_are_rejected(self):
        config = PatientIdentifierConfig.objects.create(status="active")
        for query in (
            {"facility": "aviyanur"},
            {"patient": "12"},
            {"tags": "follow-up"},
            {"tags": ""},
            {"tags": uuid4(), "tags_behavior": "some"},
            {"name": "x" * 201},
            {"identifier": "TN-123"},
            {"identifier_config": config.external_id},
            {"identifier_config": config.external_id, "identifier": " "},
            {"identifier_config": "smart-card", "identifier": "TN-123"},
            {"identifier_config": uuid4(), "identifier": "TN-123"},
        ):
            with self.subTest(query=query):
                response = self.client.get(PEOPLE_URL, query)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_retrieve_requires_access_to_the_patient(self):
        url = f"{PEOPLE_URL}{self.link(self.patient).external_id}/"
        self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)

        self.grant(self.organization, LIST_PATIENTS)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["patient"]["id"], str(self.patient.external_id))
        self.assertEqual(response.data["facility"], str(self.facility.external_id))

        hidden_url = f"{PEOPLE_URL}{self.link(self.hidden).external_id}/"
        self.assertEqual(
            self.client.get(hidden_url).status_code, status.HTTP_404_NOT_FOUND
        )
        self.assertEqual(
            self.client.get(f"{PEOPLE_URL}{uuid4()}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
