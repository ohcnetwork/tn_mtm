from unicodedata import normalize
from uuid import uuid4

from django.db import models

from care.emr.models.base import EMRBaseModel
from care.emr.models.patient import PatientOrganization

HOUSEHOLD_TAG_MAX_LENGTH = 100


def normalize_household_tag(name):
    return normalize("NFC", name.strip()).casefold()


def patients_in_organization(patients, organization_id):
    assignments = PatientOrganization.objects.filter(
        patient_id=models.OuterRef("pk"), organization__deleted=False
    ).filter(
        models.Q(organization_id=organization_id)
        | models.Q(organization__parent_cache__contains=[organization_id])
    )
    geographic_membership = models.Q(geo_organization__deleted=False) & (
        models.Q(geo_organization_id=organization_id)
        | models.Q(geo_organization__parent_cache__contains=[organization_id])
    )
    return patients.filter(geographic_membership | models.Exists(assignments))


class HouseholdTag(models.Model):
    organization = models.ForeignKey(
        "emr.Organization", on_delete=models.CASCADE, related_name="+"
    )
    name = models.CharField(max_length=HOUSEHOLD_TAG_MAX_LENGTH)
    normalized_name = models.TextField()

    class Meta:
        ordering = ("normalized_name",)
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "normalized_name"],
                name="tn_household_tag_org_unique",
            ),
        ]

    def __str__(self):
        return self.name


class Household(EMRBaseModel):
    organization = models.ForeignKey(
        "emr.Organization",
        on_delete=models.CASCADE,
        related_name="+",
    )
    facility = models.ForeignKey(
        "facility.Facility",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    address = models.TextField()
    latitude = models.DecimalField(
        max_digits=22, decimal_places=16, null=True, blank=True
    )
    longitude = models.DecimalField(
        max_digits=22, decimal_places=16, null=True, blank=True
    )
    nhm_address_key = models.CharField(max_length=64, null=True, editable=False)
    pds_family_key = models.CharField(
        max_length=64, null=True, unique=True, editable=False
    )
    patients = models.ManyToManyField("emr.Patient", blank=True, related_name="+")
    tags = models.ManyToManyField(HouseholdTag, blank=True, related_name="+")

    @property
    def tag_names(self):
        return [tag.name for tag in self.tags.all()]

    class Meta:
        ordering = ("-id",)
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "nhm_address_key"],
                name="tn_household_org_nhm_unique",
            ),
            models.CheckConstraint(
                condition=models.Q(latitude__isnull=True, longitude__isnull=True)
                | models.Q(
                    latitude__isnull=False,
                    longitude__isnull=False,
                    latitude__range=(-90, 90),
                    longitude__range=(-180, 180),
                ),
                name="tn_household_valid_coordinates",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "-id"],
                condition=models.Q(deleted=False),
                name="tn_household_org_active_idx",
            ),
        ]


class PDSHouseholdMember(models.Model):
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="+")
    patient = models.ForeignKey(
        "emr.Patient", on_delete=models.CASCADE, related_name="+"
    )
    source_key = models.CharField(max_length=64, editable=False)
    relationship = models.CharField(max_length=100, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["household", "source_key"],
                name="tn_household_pds_member_unique",
            ),
        ]

    def __str__(self):
        return f"Household {self.household_id}, patient {self.patient_id}"


class PatientPrimaryFacility(models.Model):
    """The facility a patient primarily belongs to. Set outside the plug's API."""

    external_id = models.UUIDField(default=uuid4, unique=True, editable=False)
    patient = models.OneToOneField(
        "emr.Patient", on_delete=models.CASCADE, related_name="+"
    )
    facility = models.ForeignKey(
        "facility.Facility", on_delete=models.CASCADE, related_name="+"
    )
    created_date = models.DateTimeField(auto_now_add=True)
    modified_date = models.DateTimeField(auto_now=True)

    @property
    def tag_names(self):
        from care.emr.tagging.base import (
            PatientFacilityTagManager,
            PatientInstanceTagManager,
        )

        tags = [
            *PatientInstanceTagManager().render_tags(self.patient),
            *PatientFacilityTagManager(self.facility).render_tags(self.patient),
        ]
        return sorted(tag["display"] for tag in tags)

    class Meta:
        ordering = ("-modified_date", "-id")

    def __str__(self):
        return f"Patient {self.patient_id}, facility {self.facility_id}"
