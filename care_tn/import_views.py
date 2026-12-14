from django.db.models import Count, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.utils.cache import add_never_cache_headers
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ReadOnlyModelViewSet

from care_tn.household_import import (
    _uuid,
    HouseholdImporter,
    HouseholdImportRequestSerializer,
    HouseholdImportResultSerializer,
    ImportReferencesRequestSerializer,
    describe_references,
    has_import_access,
    summarize,
)
from care_tn.models import FacilityRationShop, Household, normalize_shop_code
from care_tn.serializers import (
    FacilityRationShopFilterSerializer,
    FacilityRationShopSerializer,
)
from care_tn.views import ListPagination


class ImportAccessMixin:
    def permissions_controller(self, request):
        # Each household is checked against its own organization as well.
        if not has_import_access(request.user):
            raise PermissionDenied("You do not have bulk household import access.")
        return True

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        add_never_cache_headers(response)
        return response


class HouseholdImportAccess(ImportAccessMixin, APIView):
    parser_classes = (JSONParser,)


@method_decorator(sensitive_post_parameters(), name="dispatch")
class HouseholdImportView(HouseholdImportAccess):
    @extend_schema(
        request=HouseholdImportRequestSerializer,
        responses=HouseholdImportResultSerializer,
    )
    def post(self, request):
        serializer = HouseholdImportRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        options = serializer.validated_data
        results = HouseholdImporter(
            request.user,
            dry_run=options["dry_run"],
            move=options["move"],
            update_address=options["update_address"],
        ).run(options["households"])
        return Response(
            {
                "dry_run": options["dry_run"],
                "summary": summarize(results),
                "results": results,
            }
        )


class ImportReferencesView(HouseholdImportAccess):
    @extend_schema(request=ImportReferencesRequestSerializer)
    def post(self, request):
        serializer = ImportReferencesRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(describe_references(serializer.validated_data))


@extend_schema_view(list=extend_schema(parameters=[FacilityRationShopFilterSerializer]))
class FacilityRationShopViewSet(ImportAccessMixin, ReadOnlyModelViewSet):
    """Which ration shops each facility serves, with imported household counts."""

    serializer_class = FacilityRationShopSerializer
    pagination_class = ListPagination
    lookup_field = "external_id"
    lookup_value_converter = "uuid"

    def get_queryset(self):
        households = Household.objects.filter(
            facility_id=OuterRef("facility_id"),
            ration_shop_code=OuterRef("ration_shop__code"),
        )
        links = (
            FacilityRationShop.objects.filter(facility__deleted=False)
            .select_related("facility", "ration_shop")
            .annotate(
                households=Coalesce(
                    Subquery(
                        households.order_by()
                        .values("facility_id")
                        .annotate(count=Count("pk"))
                        .values("count")[:1]
                    ),
                    0,
                ),
                last_household_update=Subquery(
                    households.order_by("-modified_date").values("modified_date")[:1]
                ),
            )
            .order_by("facility__name", "ration_shop__code")
        )
        if self.action != "list":
            return links
        filters = FacilityRationShopFilterSerializer(data=self.request.query_params)
        filters.is_valid(raise_exception=True)
        data = filters.validated_data
        if facility := data.get("facility"):
            links = (
                links.filter(facility__external_id=uuid)
                if (uuid := _uuid(facility))
                else links.filter(facility__extensions__core__slug=facility)
            )
        if code := data.get("ration_shop_code"):
            links = links.filter(ration_shop__code=normalize_shop_code(code))
        return links
