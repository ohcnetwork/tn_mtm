from care.emr.models.base import EMRBaseModel
from django.db import models


class Household(EMRBaseModel):
    organization = models.ForeignKey(
        "emr.Organization",
        on_delete=models.CASCADE,
        related_name="+",
    )
    address = models.TextField()
    nhm_address_key = models.CharField(max_length=64, null=True, editable=False)
    patients = models.ManyToManyField("emr.Patient", blank=True, related_name="+")

    class Meta:
        ordering = ("-id",)
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "nhm_address_key"],
                name="tn_household_org_nhm_unique",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "-id"],
                condition=models.Q(deleted=False),
                name="tn_household_org_active_idx",
            ),
        ]
