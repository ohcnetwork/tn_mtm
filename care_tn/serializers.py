from decimal import Decimal

from django.db import transaction
from rest_framework import serializers

from care.emr.models.organization import Organization
from care.emr.models.patient import Patient
from care.emr.resources.patient.spec import GenderChoices
from care.emr.tagging.base import PatientFacilityTagManager, PatientInstanceTagManager
from care.users.models import User
from care_tn.household_status import VISIT_STATUSES
from care_tn.identifiers import smart_card_config
from care_tn.models import (
    HOUSEHOLD_TAG_MAX_LENGTH,
    FacilityRationShop,
    Household,
    HouseholdTag,
    PatientPrimaryFacility,
    normalize_household_tag,
)


class UserSummarySerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)

    class Meta:
        model = User
        fields = ("id", "username", "first_name", "last_name")
        read_only_fields = fields


class HouseholdSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)
    organization = serializers.UUIDField(
        source="organization.external_id", read_only=True
    )
    facility = serializers.UUIDField(
        source="facility.external_id", read_only=True, allow_null=True
    )
    family_head = serializers.CharField(
        source="family_head.name", read_only=True, allow_null=True
    )
    smart_card_number = serializers.SerializerMethodField()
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
    updated_by = UserSummarySerializer(read_only=True)

    class Meta:
        model = Household
        fields = (
            "id",
            "organization",
            "facility",
            "address",
            "village_name",
            "taluk_name",
            "district_name",
            "ration_shop_code",
            "family_head",
            "smart_card_number",
            "tags",
            "latitude",
            "longitude",
            "modified_date",
            "updated_by",
        )
        # PDS details and the family head come from PDS imports only.
        read_only_fields = (
            "village_name",
            "taluk_name",
            "district_name",
            "ration_shop_code",
        )

    def get_smart_card_number(self, household) -> str | None:
        # Read from the family head's cached identifiers; look the config up once.
        if "smart_card_config" not in self.context:
            config = smart_card_config()
            self.context["smart_card_config"] = config and str(config.external_id)
        config_id = self.context["smart_card_config"]
        head = household.family_head
        if head is None or config_id is None:
            return None
        return next(
            (
                identifier["value"]
                for identifier in head.instance_identifiers or []
                if identifier.get("config") == config_id
            ),
            None,
        )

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


class FacilityHouseholdCreateSerializer(HouseholdSerializer):
    """A household that a facility's staff register in an area it serves."""

    organization = serializers.UUIDField()

    def validate_organization(self, value):
        area = Organization.objects.filter(org_type="govt", external_id=value).first()
        if area is None:
            raise serializers.ValidationError("Choose a government area.")
        # A facility serves the areas under its own area.
        served = self.context["facility"].geo_organization_id
        if served is None or (area.pk != served and served not in area.parent_cache):
            raise serializers.ValidationError("Choose an area this facility serves.")
        return area

    def to_representation(self, household):
        return HouseholdSerializer(household, context=self.context).data


class FacilityAreaSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)
    parents = serializers.SerializerMethodField()
    households = serializers.IntegerField(read_only=True)

    class Meta:
        model = Organization
        fields = ("id", "name", "parents", "households")
        read_only_fields = fields

    def get_parents(self, area) -> list[str]:
        # Names of the areas between the facility's own area and this one.
        names = self.context["parent_names"]
        return [names[pk] for pk in area.parent_cache if pk in names]


def instance_tags(patient):
    """The patient's instance tags as Care's patient API renders them: tag
    configs with their parent, colour and expiry."""
    return PatientInstanceTagManager().render_tags(patient)


def facility_tags(patient, facility):
    """The patient's tags from that facility, rendered like instance tags."""
    if facility is None:
        return []
    return PatientFacilityTagManager(facility).render_tags(patient)


class PatientSummarySerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)

    class Meta:
        model = Patient
        fields = ("id", "name", "gender", "year_of_birth")
        read_only_fields = fields


class HouseholdPatientSerializer(PatientSummarySerializer):
    relationship = serializers.CharField(read_only=True, allow_null=True)
    name_tamil = serializers.CharField(read_only=True, allow_null=True)
    instance_tags = serializers.SerializerMethodField()
    facility_tags = serializers.SerializerMethodField()

    class Meta(PatientSummarySerializer.Meta):
        fields = (
            *PatientSummarySerializer.Meta.fields,
            "relationship",
            "name_tamil",
            "instance_tags",
            "facility_tags",
        )
        read_only_fields = fields

    def get_instance_tags(self, patient) -> list[dict]:
        return instance_tags(patient)

    def get_facility_tags(self, patient) -> list[dict]:
        # The household's facility; a household without one has none.
        return facility_tags(patient, self.context.get("facility"))


class HouseholdStatsRequestSerializer(serializers.Serializer):
    organization_ids = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=False, max_length=200
    )


class HouseholdListFilterSerializer(serializers.Serializer):
    address = serializers.CharField(required=False, allow_blank=True, max_length=120)
    visit_status = serializers.ChoiceField(choices=VISIT_STATUSES, required=False)
    smart_card_number = serializers.RegexField(r"\A[0-9]{12}\Z", required=False)
    ordering = serializers.ChoiceField(
        choices=("address", "-address", "modified_date", "-modified_date"),
        required=False,
    )


class OrganizationHouseholdStatsSerializer(serializers.Serializer):
    organization = serializers.UUIDField()
    total = serializers.IntegerField(min_value=0)
    verified = serializers.IntegerField(min_value=0)
    not_verified = serializers.IntegerField(min_value=0)
    not_visited = serializers.IntegerField(min_value=0)


class HouseholdStatsResponseSerializer(serializers.Serializer):
    results = OrganizationHouseholdStatsSerializer(many=True)


class AreaHouseholdStatsSerializer(OrganizationHouseholdStatsSerializer):
    name = serializers.CharField()


class FacilityHouseholdStatsSerializer(serializers.Serializer):
    total = serializers.IntegerField(min_value=0)
    verified = serializers.IntegerField(min_value=0)
    not_verified = serializers.IntegerField(min_value=0)
    not_visited = serializers.IntegerField(min_value=0)
    areas = AreaHouseholdStatsSerializer(many=True)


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


class PDSHouseholdLookupRequestSerializer(serializers.Serializer):
    aadhaar = serializers.RegexField(
        r"\A[2-9][0-9]{11}\Z",
        max_length=12,
        write_only=True,
        error_messages={"invalid": "Enter a valid 12-digit Aadhaar number."},
    )
    household_id = serializers.UUIDField(required=False)

    def validate_aadhaar(self, value):
        if not isinstance(self.initial_data.get("aadhaar"), str):
            message = "Enter Aadhaar as a 12-digit string."
            raise serializers.ValidationError(message)
        return value


class PDSRationCardLookupRequestSerializer(serializers.Serializer):
    ration_card_number = serializers.RegexField(
        r"\A[0-9]{12}\Z",
        max_length=12,
        write_only=True,
        error_messages={"invalid": "Enter a valid 12-digit ration card number."},
    )
    household_id = serializers.UUIDField(required=False)

    def validate_ration_card_number(self, value):
        if not isinstance(self.initial_data.get("ration_card_number"), str):
            message = "Enter the ration card number as a 12-digit string."
            raise serializers.ValidationError(message)
        return value


class PDSMemberPreviewSerializer(serializers.Serializer):
    name = serializers.CharField()
    gender = serializers.CharField(allow_null=True)
    date_of_birth = serializers.DateField(allow_null=True)
    phone_number = serializers.CharField(allow_blank=True)
    relationship = serializers.CharField(allow_blank=True)
    name_tamil = serializers.CharField(allow_blank=True, required=False)


class PDSHouseholdPreviewSerializer(serializers.Serializer):
    token = serializers.UUIDField()
    address = serializers.CharField()
    members = PDSMemberPreviewSerializer(many=True)


class PDSMemberDetailsSerializer(serializers.Serializer):
    index = serializers.IntegerField(min_value=0)
    gender = serializers.ChoiceField(
        choices=[gender.value for gender in GenderChoices], required=False
    )
    date_of_birth = serializers.DateField(required=False)
    phone_number = serializers.CharField(max_length=30, required=False)


class PDSHouseholdImportRequestSerializer(HouseholdSerializer):
    token = serializers.UUIDField()
    address = serializers.CharField(required=False, max_length=4000)
    phone_number = serializers.CharField(max_length=30, required=False)
    member_details = PDSMemberDetailsSerializer(
        many=True, max_length=100, required=False
    )

    class Meta(HouseholdSerializer.Meta):
        fields = (
            "token",
            "address",
            "latitude",
            "longitude",
            "phone_number",
            "member_details",
        )

    def validate(self, attrs):
        if ("latitude" in attrs) != ("longitude" in attrs):
            message = "Supply latitude and longitude together."
            raise serializers.ValidationError(message)
        return super().validate(attrs)


class PatientPrimaryFacilitySerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)
    patient = PatientSummarySerializer(read_only=True)
    facility = serializers.UUIDField(source="facility.external_id", read_only=True)
    instance_tags = serializers.SerializerMethodField()
    facility_tags = serializers.SerializerMethodField()

    class Meta:
        model = PatientPrimaryFacility
        fields = ("id", "patient", "facility", "instance_tags", "facility_tags")
        read_only_fields = fields

    def get_instance_tags(self, link) -> list[dict]:
        return instance_tags(link.patient)

    def get_facility_tags(self, link) -> list[dict]:
        # The primary facility's tags.
        return facility_tags(link.patient, link.facility)


class PatientPrimaryFacilityListFilterSerializer(serializers.Serializer):
    facility = serializers.UUIDField(required=False)
    patient = serializers.UUIDField(required=False)
    name = serializers.CharField(required=False, allow_blank=True, max_length=200)
    identifier_config = serializers.UUIDField(required=False)
    identifier = serializers.CharField(required=False, max_length=1024)
    tags = serializers.ListField(child=serializers.UUIDField(), required=False)
    tags_behavior = serializers.ChoiceField(choices=("any", "all"), default="any")

    def validate(self, attrs):
        if ("identifier_config" in attrs) != ("identifier" in attrs):
            msg = "identifier_config and identifier must be given together."
            raise serializers.ValidationError(msg)
        return attrs


class FacilityRationShopSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)
    facility = serializers.UUIDField(source="facility.external_id", read_only=True)
    facility_slug = serializers.SerializerMethodField()
    facility_name = serializers.CharField(source="facility.name", read_only=True)
    ration_shop_code = serializers.CharField(source="ration_shop.code", read_only=True)
    households = serializers.IntegerField(read_only=True)
    last_household_update = serializers.DateTimeField(read_only=True, allow_null=True)

    class Meta:
        model = FacilityRationShop
        fields = (
            "id",
            "facility",
            "facility_slug",
            "facility_name",
            "ration_shop_code",
            "households",
            "last_household_update",
            "modified_date",
        )
        read_only_fields = fields

    def get_facility_slug(self, link) -> str | None:
        core = (link.facility.extensions or {}).get("core")
        return core.get("slug") if isinstance(core, dict) else None


class FacilityRationShopFilterSerializer(serializers.Serializer):
    facility = serializers.CharField(required=False, help_text="Facility UUID or slug")
    ration_shop_code = serializers.CharField(required=False)
