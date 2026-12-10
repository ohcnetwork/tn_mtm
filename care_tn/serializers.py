from care.emr.models.patient import Patient
from rest_framework import serializers

from care_tn.models import Household


class HouseholdSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)
    organization = serializers.UUIDField(
        source="organization.external_id", read_only=True
    )

    class Meta:
        model = Household
        fields = ("id", "organization", "address")


class HouseholdPatientSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)

    class Meta:
        model = Patient
        fields = ("id", "name", "gender", "year_of_birth")
        read_only_fields = fields


class NHMHouseholdImportRequestSerializer(serializers.Serializer):
    ration_shop_code = serializers.CharField(max_length=64)
    district_id = serializers.IntegerField(min_value=1, allow_null=True, default=None)
    taluk_id = serializers.IntegerField(min_value=1, allow_null=True, default=None)
    village_id = serializers.IntegerField(min_value=1, allow_null=True, default=None)
    dry_run = serializers.BooleanField(default=True)


class NHMHouseholdImportResultSerializer(serializers.Serializer):
    fetched = serializers.IntegerField(min_value=0)
    created = serializers.IntegerField(min_value=0)
    skipped = serializers.IntegerField(min_value=0)
    dry_run = serializers.BooleanField()
