from decimal import Decimal

from care.emr.models.patient import Patient
from django.db import transaction
from rest_framework import serializers

from care_tn.models import (
    HOUSEHOLD_TAG_MAX_LENGTH,
    Household,
    HouseholdTag,
    normalize_household_tag,
)


class HouseholdSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)
    organization = serializers.UUIDField(
        source="organization.external_id", read_only=True
    )
    latitude = serializers.DecimalField(
        max_digits=22,
        decimal_places=16,
        min_value=Decimal(-90),
        max_value=Decimal(90),
        required=False,
        allow_null=True,
    )
    longitude = serializers.DecimalField(
        max_digits=22,
        decimal_places=16,
        min_value=Decimal(-180),
        max_value=Decimal(180),
        required=False,
        allow_null=True,
    )
    tags = serializers.ListField(
        source="tag_names",
        child=serializers.CharField(max_length=HOUSEHOLD_TAG_MAX_LENGTH),
        required=False,
    )

    class Meta:
        model = Household
        fields = ("id", "organization", "address", "tags", "latitude", "longitude")

    def validate(self, attrs):
        latitude = attrs.get("latitude", getattr(self.instance, "latitude", None))
        longitude = attrs.get("longitude", getattr(self.instance, "longitude", None))
        if (latitude is None) != (longitude is None):
            message = "Supply latitude and longitude together, or clear both."
            raise serializers.ValidationError(message)
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        tag_names = validated_data.pop("tag_names", ())
        household = super().create(validated_data)
        if tag_names:
            self.replace_tags(household, tag_names)
        return household

    def update(self, instance, validated_data):
        tag_names = validated_data.pop("tag_names", None)
        household = super().update(instance, validated_data)
        if tag_names is not None:
            self.replace_tags(household, tag_names)
        return household

    @staticmethod
    def replace_tags(household, tag_names):
        unique_names = {}
        for name in tag_names:
            unique_names.setdefault(normalize_household_tag(name), name)
        tags = []
        # Resolve new labels in a consistent order across concurrent requests.
        for normalized_name, name in sorted(unique_names.items()):
            tag, _ = HouseholdTag.objects.get_or_create(
                organization_id=household.organization_id,
                normalized_name=normalized_name,
                defaults={"name": name},
            )
            tags.append(tag)
        household.tags.set(tags)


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
