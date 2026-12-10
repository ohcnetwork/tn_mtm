from unicodedata import normalize

from care.emr.models.base import EMRBaseModel
from django.db import models

HOUSEHOLD_TAG_MAX_LENGTH = 100


def normalize_household_tag(name):
    return normalize("NFC", name.strip()).casefold()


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
    address = models.TextField()
    latitude = models.DecimalField(
        max_digits=22, decimal_places=16, null=True, blank=True
    )
    longitude = models.DecimalField(
        max_digits=22, decimal_places=16, null=True, blank=True
    )
    nhm_address_key = models.CharField(max_length=64, null=True, editable=False)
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
