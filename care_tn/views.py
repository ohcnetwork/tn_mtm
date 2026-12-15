import operator
from functools import reduce

from django.db import transaction
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils.functional import cached_property
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import (
    APIException,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from rest_framework.filters import OrderingFilter
from rest_framework.generics import ListAPIView, ListCreateAPIView
from rest_framework.parsers import JSONParser
from rest_framework.permissions import SAFE_METHODS
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet

from care.emr.api.viewsets.base import emr_exception_handler
from care.emr.api.viewsets.patient import PatientViewSet
from care.emr.locks.billing import PatientCreateLock
from care.emr.models.organization import Organization
from care.emr.models.patient import Patient, PatientIdentifier, PatientIdentifierConfig
from care.emr.models.tag_config import TagConfig
from care.facility.models.facility import Facility
from care.security.authorization import AuthorizationController, AuthorizationHandler
from care.utils.pagination.care_pagination import CareLimitOffsetPagination
from care_tn.facility_access import has_facility_permission
from care_tn.household_stats import (
    facility_household_stats,
    household_stats,
    organizations_with_household_access,
)
from care_tn.household_status import filter_by_visit_status
from care_tn.models import (
    Household,
    PatientPrimaryFacility,
    PDSHouseholdMember,
    normalize_household_tag,
    patients_in_organization,
    refresh_family_head,
)
from care_tn.nhm_households import (
    NHMImportError,
    configured_nhm_shop,
    fetch_nhm_addresses,
    new_nhm_households,
    save_nhm_households,
)
from care_tn.pds_import import family_source_key, identity_secret
from care_tn.permissions import HouseholdPermissions
from care_tn.provider_errors import HouseholdProviderUnavailable
from care_tn.serializers import (
    FacilityAreaSerializer,
    FacilityHouseholdCreateSerializer,
    FacilityHouseholdStatsSerializer,
    HouseholdListFilterSerializer,
    HouseholdPatientSerializer,
    HouseholdSerializer,
    HouseholdStatsRequestSerializer,
    HouseholdStatsResponseSerializer,
    NHMHouseholdImportRequestSerializer,
    NHMHouseholdImportResultSerializer,
    PatientPrimaryFacilityListFilterSerializer,
    PatientPrimaryFacilitySerializer,
)


class HouseholdOrganizationAccess:
    allow_view_only = False

    @cached_property
    def organization(self):
        return get_object_or_404(
            Organization.objects.all(), external_id=self.kwargs["organization_id"]
        )

    def permissions_controller(self, request):
        organization = self.organization
        permissions = [HouseholdPermissions.can_manage_tn_households.name]
        if self.allow_view_only and request.method in SAFE_METHODS:
            permissions.append(HouseholdPermissions.can_view_tn_households.name)
        if AuthorizationHandler().check_permission_in_organization(
            permissions,
            request.user,
            [organization.pk, *organization.parent_cache],
        ) or self.household_facility_allows(request.user, permissions):
            return True
        raise PermissionDenied("You do not have household access in this organization.")

    def household_facility_allows(self, user, permissions):
        # A role in a household's facility covers that household's own pages.
        # Lists, creation and imports still need a role in the organization.
        household_id = self.kwargs.get("household_id")
        if household_id is None:
            return False
        household = (
            Household.objects.filter(
                organization=self.organization,
                external_id=household_id,
                facility__isnull=False,
            )
            .select_related("facility")
            .first()
        )
        return household is not None and has_facility_permission(
            user, household.facility, permissions
        )


class HouseholdStatsView(APIView):
    parser_classes = (JSONParser,)

    @extend_schema(
        request=HouseholdStatsRequestSerializer,
        responses=HouseholdStatsResponseSerializer,
    )
    def post(self, request):
        serializer = HouseholdStatsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        organizations = organizations_with_household_access(
            request.user, serializer.validated_data["organization_ids"]
        )
        result = HouseholdStatsResponseSerializer(
            {"results": household_stats(organizations)}
        )
        return Response(result.data)


class NHMHouseholdImportUnavailable(APIException):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = (
        "NHM did not return household data. Check the details or try again later."
    )
    default_code = "nhm_household_import_unavailable"


class NHMHouseholdImportView(HouseholdOrganizationAccess, APIView):
    parser_classes = (JSONParser,)

    @extend_schema(
        request=NHMHouseholdImportRequestSerializer,
        responses=NHMHouseholdImportResultSerializer,
    )
    def post(self, request, organization_id):
        serializer = NHMHouseholdImportRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        ration_shop_code = data["ration_shop_code"]
        if not request.user.is_superuser:
            ration_shop_code = configured_nhm_shop(
                self.organization.external_id, ration_shop_code
            )
            if ration_shop_code is None:
                raise PermissionDenied(
                    "This ration shop is not configured for the selected organization."
                )

        dry_run = data["dry_run"]
        try:
            addresses = fetch_nhm_addresses(
                ration_shop_code,
                district_id=data["district_id"],
                taluk_id=data["taluk_id"],
                village_id=data["village_id"],
            )
            if dry_run:
                created = len(
                    new_nhm_households(
                        self.organization.pk, addresses, ration_shop_code
                    )
                )
            else:
                created = save_nhm_households(
                    self.organization.pk,
                    addresses,
                    ration_shop_code,
                    actor=request.user,
                )
        except NHMImportError as error:
            if error.failure is not None:
                raise HouseholdProviderUnavailable(
                    "NHM", error.failure, upstream_status=error.upstream_status
                ) from None
            raise NHMHouseholdImportUnavailable from None

        return Response(
            {
                "fetched": len(addresses),
                "created": created,
                "skipped": len(addresses) - created,
                "dry_run": dry_run,
            }
        )


class ListPagination(CareLimitOffsetPagination):
    def get_paginated_response_schema(self, schema):
        return {
            "type": "object",
            "required": ["count", "results"],
            "properties": {"count": {"type": "integer"}, "results": schema},
        }


HOUSEHOLD_LIST_PARAMETERS = [
    HouseholdListFilterSerializer,
    OpenApiParameter(
        "tag", str, description="Match a complete tag label, ignoring case."
    ),
]


def filter_households(households, query_params):
    filters = HouseholdListFilterSerializer(data=query_params)
    filters.is_valid(raise_exception=True)
    if address := filters.validated_data.get("address"):
        households = households.filter(address__icontains=address)
    if visit_status := filters.validated_data.get("visit_status"):
        households = filter_by_visit_status(households, visit_status)
    if card := filters.validated_data.get("smart_card_number"):
        # Households keep only the keyed hash of their card number.
        households = households.filter(
            pds_family_key=family_source_key(card, identity_secret())
        )
    tag = normalize_household_tag(query_params.get("tag", ""))
    if tag:
        households = households.filter(
            tags__organization_id=F("organization_id"),
            tags__normalized_name=tag,
        )
    if ordering := filters.validated_data.get("ordering"):
        households = households.order_by(ordering, "-id")
    return households


HOUSEHOLD_ACCESS = [
    HouseholdPermissions.can_view_tn_households.name,
    HouseholdPermissions.can_manage_tn_households.name,
]


def facility_with_household_access(facility_id, user):
    facility = get_object_or_404(
        Facility.objects.select_related("geo_organization"), external_id=facility_id
    )
    # A role that can view or manage households, in any of the facility's
    # organizations, gives access to all of its households, whichever
    # government organization they belong to.
    if not has_facility_permission(user, facility, HOUSEHOLD_ACCESS):
        raise PermissionDenied("You do not have access to this facility")
    return facility


def households_of(facility):
    return Household.objects.filter(facility=facility, organization__deleted=False)


def facility_households(facility_id, user):
    return households_of(facility_with_household_access(facility_id, user))


def add_member(household, patient):
    household.patients.add(patient)
    if household.facility_id:
        # A member without a primary facility takes the household's.
        PatientPrimaryFacility.objects.get_or_create(
            patient=patient, defaults={"facility_id": household.facility_id}
        )
    refresh_family_head(household)


def register_patient(request, data):
    """Create a patient as Care's patient API does, with its checks."""
    view = PatientViewSet(
        request=request, action="create", args=(), kwargs={}, format_kwarg=None
    )
    created = view.handle_create(data)
    return Patient.objects.get(external_id=created["id"])


@extend_schema_view(
    list=extend_schema(
        parameters=HOUSEHOLD_LIST_PARAMETERS,
        responses=HouseholdSerializer(many=True),
    ),
    retrieve=extend_schema(responses=HouseholdSerializer),
    create=extend_schema(
        request=HouseholdSerializer, responses={201: HouseholdSerializer}
    ),
    update=extend_schema(request=HouseholdSerializer, responses=HouseholdSerializer),
    partial_update=extend_schema(
        request=HouseholdSerializer, responses=HouseholdSerializer
    ),
    destroy=extend_schema(responses={204: None}),
)
class HouseholdViewSet(HouseholdOrganizationAccess, ModelViewSet):
    allow_view_only = True
    serializer_class = HouseholdSerializer
    pagination_class = ListPagination
    lookup_field = "external_id"
    lookup_url_kwarg = "household_id"
    lookup_value_converter = "uuid"

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Household.objects.none()
        households = Household.objects.filter(
            organization=self.organization
        ).select_related("organization", "facility", "family_head", "updated_by")
        if self.action == "list":
            households = filter_households(households, self.request.query_params)
        if self.action in ("list", "retrieve"):
            households = households.prefetch_related("tags")
        if self.request.method in ("PATCH", "PUT", "DELETE"):
            return households.select_for_update(of=("self",))
        return households

    def perform_create(self, serializer):
        serializer.save(
            organization=self.organization,
            created_by=self.request.user,
            updated_by=self.request.user,
        )

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        serializer.save(updated_by=self.request.user)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance):
        instance.deleted = True
        instance.updated_by = self.request.user
        instance.save(update_fields=["deleted", "updated_by", "modified_date"])

    def get_exception_handler(self):
        # Registering a person answers as Care's patient API does.
        if self.action == "create_patient":
            return emr_exception_handler
        return super().get_exception_handler()

    def filter_visible_patients(self, patients):
        return AuthorizationController.call(
            "get_filtered_patients", patients, self.request.user
        )

    def organization_patients(self, patients):
        return patients_in_organization(patients, self.organization.pk)

    @extend_schema(responses=HouseholdPatientSerializer(many=True))
    @action(detail=True, methods=["get"])
    def patients(self, request, *args, **kwargs):
        household = self.get_object()
        members = PDSHouseholdMember.objects.filter(
            household=household, patient_id=OuterRef("pk")
        ).order_by("-pk")
        relationship = members.exclude(relationship="").values("relationship")[:1]
        name_tamil = members.exclude(name_tamil="").values("name_tamil")[:1]
        patients = (
            self.filter_visible_patients(
                self.organization_patients(household.patients.all())
            )
            .annotate(
                relationship=Subquery(relationship),
                name_tamil=Subquery(name_tamil),
            )
            .order_by("name", "pk")
        )
        context = {"facility": household.facility}
        page = self.paginate_queryset(patients)
        if page is not None:
            return self.get_paginated_response(
                HouseholdPatientSerializer(page, many=True, context=context).data
            )
        return Response(
            HouseholdPatientSerializer(patients, many=True, context=context).data
        )

    @extend_schema(
        description=(
            "Register a person in Care and add them to the household, in one "
            "transaction. Takes Care's patient create body; geo_organization "
            "defaults to the household's area."
        ),
        request=OpenApiTypes.OBJECT,
        responses={201: HouseholdPatientSerializer},
    )
    @patients.mapping.post
    @transaction.atomic
    def create_patient(self, request, *args, **kwargs):
        household = self.get_object()
        data = dict(request.data)
        data.setdefault("geo_organization", str(self.organization.external_id))
        patient = register_patient(request, data)
        try:
            add_member(household, patient)
        except Exception:
            # Care frees its patient create lock when the request commits,
            # which this one will not: free it now, or registration stalls.
            PatientCreateLock().release()
            raise
        member = HouseholdPatientSerializer(
            patient, context={"facility": household.facility}
        )
        return Response(member.data, status=status.HTTP_201_CREATED)

    @extend_schema(request=None, responses={204: None})
    @action(
        detail=True,
        methods=["put"],
        url_path="patients/<uuid:patient_id>",
        url_name="patient-membership",
    )
    @transaction.atomic
    def add_patient(self, request, patient_id, *args, **kwargs):
        household = self.get_object()
        patients = self.organization_patients(Patient.objects.all())
        # Staff may also add a person they have just registered: until the
        # person has a primary facility, Care may not list them for the staff.
        patient = (
            self.filter_visible_patients(patients)
            .filter(external_id=patient_id)
            .first()
        ) or patients.filter(external_id=patient_id, created_by=request.user).first()
        if patient is None:
            raise NotFound
        add_member(household, patient)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={204: None})
    @add_patient.mapping.delete
    @transaction.atomic
    def remove_patient(self, request, patient_id, *args, **kwargs):
        household = self.get_object()
        patient = (
            self.filter_visible_patients(household.patients.all())
            .filter(external_id=patient_id)
            .first()
        )
        if patient is not None:
            household.patients.remove(patient)
            refresh_family_head(household)
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema_view(
    get=extend_schema(
        parameters=HOUSEHOLD_LIST_PARAMETERS,
        responses=HouseholdSerializer(many=True),
    ),
    post=extend_schema(
        request=FacilityHouseholdCreateSerializer,
        responses={201: HouseholdSerializer},
    ),
)
class FacilityHouseholdListView(ListCreateAPIView):
    pagination_class = ListPagination

    def get_serializer_class(self):
        if self.request.method == "POST":
            return FacilityHouseholdCreateSerializer
        return HouseholdSerializer

    @cached_property
    def facility(self):
        return facility_with_household_access(
            self.kwargs["facility_id"], self.request.user
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if not getattr(self, "swagger_fake_view", False):
            context["facility"] = self.facility
        return context

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Household.objects.none()
        households = filter_households(
            households_of(self.facility), self.request.query_params
        )
        return households.select_related(
            "organization", "facility", "family_head", "updated_by"
        ).prefetch_related("tags")

    def perform_create(self, serializer):
        user = self.request.user
        area = serializer.validated_data["organization"]
        manage = [HouseholdPermissions.can_manage_tn_households.name]
        # Staff who manage households in the facility, or in the area, may
        # register one there.
        if not (
            has_facility_permission(user, self.facility, manage)
            or AuthorizationHandler().check_permission_in_organization(
                manage, user, [area.pk, *area.parent_cache]
            )
        ):
            raise PermissionDenied("You cannot add households to this facility.")
        serializer.save(facility=self.facility, created_by=user, updated_by=user)


@extend_schema_view(
    get=extend_schema(
        parameters=[
            OpenApiParameter(
                "search",
                str,
                description=(
                    "Match the area's name or its parent's. Without it, list the "
                    "areas that hold the facility's households."
                ),
            )
        ]
    )
)
class FacilityAreaListView(ListAPIView):
    """The areas a facility's staff can register households in."""

    serializer_class = FacilityAreaSerializer
    pagination_class = ListPagination

    @cached_property
    def facility(self):
        return facility_with_household_access(
            self.kwargs["facility_id"], self.request.user
        )

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Organization.objects.none()
        facility = self.facility
        held = households_of(facility).filter(organization=OuterRef("pk"))
        search = self.request.query_params.get("search", "").strip()[:100]
        served = facility.geo_organization_id
        if not search:
            areas = Organization.objects.filter(
                pk__in=households_of(facility).values("organization_id")
            )
        elif served is None:
            areas = Organization.objects.none()
        else:
            # The lowest areas, where households are registered.
            areas = Organization.objects.filter(
                Q(name__icontains=search) | Q(parent__name__icontains=search),
                org_type="govt",
                has_children=False,
                parent_cache__contains=[served],
            )
        return areas.annotate(
            households=Coalesce(
                Subquery(
                    held.order_by()
                    .values("organization")
                    .annotate(count=Count("pk"))
                    .values("count")
                ),
                0,
            )
        ).order_by("-households", "parent__name", "name", "pk")

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.get_queryset())
        context = {
            **self.get_serializer_context(),
            "parent_names": self.parent_names(page),
        }
        serializer = self.get_serializer_class()(page, many=True, context=context)
        return self.get_paginated_response(serializer.data)

    def parent_names(self, areas):
        served = self.facility.geo_organization
        above = {*served.parent_cache, served.pk} if served else set()
        ids = {pk for area in areas for pk in area.parent_cache} - above
        return dict(Organization.objects.filter(pk__in=ids).values_list("pk", "name"))


class FacilityHouseholdStatsView(APIView):
    @extend_schema(responses=FacilityHouseholdStatsSerializer)
    def get(self, request, facility_id):
        households = facility_households(facility_id, request.user)
        result = FacilityHouseholdStatsSerializer(facility_household_stats(households))
        return Response(result.data)


@extend_schema_view(
    list=extend_schema(
        parameters=[PatientPrimaryFacilityListFilterSerializer],
        responses=PatientPrimaryFacilitySerializer(many=True),
    ),
    retrieve=extend_schema(responses=PatientPrimaryFacilitySerializer),
)
class PatientPrimaryFacilityViewSet(ReadOnlyModelViewSet):
    serializer_class = PatientPrimaryFacilitySerializer
    pagination_class = ListPagination
    filter_backends = (OrderingFilter,)
    ordering_fields = ("created_date", "modified_date")
    lookup_field = "external_id"
    lookup_value_converter = "uuid"

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return PatientPrimaryFacility.objects.none()
        links = PatientPrimaryFacility.objects.filter(
            patient__deleted=False, facility__deleted=False
        ).select_related("patient", "facility")
        if self.action != "list":
            return links
        # List only the patients Care itself would list for this user.
        patients = AuthorizationController.call(
            "get_filtered_patients", Patient.objects.all(), self.request.user
        )
        links = links.filter(patient__in=patients)
        filters = PatientPrimaryFacilityListFilterSerializer(
            data=self.request.query_params
        )
        filters.is_valid(raise_exception=True)
        if facility := filters.validated_data.get("facility"):
            links = links.filter(facility__external_id=facility)
        if patient := filters.validated_data.get("patient"):
            links = links.filter(patient__external_id=patient)
        if name := filters.validated_data.get("name"):
            links = links.filter(patient__name__icontains=name)
        if config := filters.validated_data.get("identifier_config"):
            links = self.filter_identifier(
                links, config, filters.validated_data["identifier"]
            )
        if tags := filters.validated_data.get("tags"):
            links = self.filter_tags(
                links, tags, filters.validated_data["tags_behavior"]
            )
        return links

    def filter_identifier(self, links, config_id, value):
        # Match identifiers the way Care's patient search does.
        config = PatientIdentifierConfig.objects.filter(external_id=config_id).first()
        if config is None:
            raise ValidationError({"identifier_config": "Identifier config not found."})
        if config.facility and not AuthorizationController.call(
            "can_list_facility_patient_identifier_config",
            self.request.user,
            config.facility,
        ):
            raise PermissionDenied(
                "Cannot search for patient identifier configs in this facility"
            )
        identifiers = PatientIdentifier.objects.filter(config=config)
        retrieve_config = (config.config or {}).get("retrieve_config", {})
        if retrieve_config.get("retrieve_partial_search", False):
            # Every word of the value must appear in the identifier.
            for term in value.split():
                identifiers = identifiers.filter(value__icontains=term)
        else:
            identifiers = identifiers.filter(value=value)
        return links.filter(patient__in=identifiers.values("patient_id"))

    @staticmethod
    def filter_tags(links, tag_ids, behavior):
        # Care stores instance tags in an array and facility tags under the
        # facility's primary key.
        conditions = [
            Q(patient__instance_tags__contains=[tag_id])
            if facility_id is None
            else Q(patient__facility_tags__contains={str(facility_id): [tag_id]})
            for tag_id, facility_id in TagConfig.objects.filter(
                external_id__in=tag_ids
            ).values_list("id", "facility_id")
        ]
        if not conditions or (
            behavior == "all" and len(conditions) < len(set(tag_ids))
        ):
            return links.none()
        combine = operator.or_ if behavior == "any" else operator.and_
        return links.filter(reduce(combine, conditions))

    def get_object(self):
        link = super().get_object()
        if not AuthorizationController.call(
            "can_view_patient_obj", self.request.user, link.patient
        ):
            raise NotFound
        return link
