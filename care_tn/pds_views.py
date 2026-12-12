from django.utils.cache import add_never_cache_headers
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from care.security.authorization import AuthorizationHandler
from care_tn.pds_households import (
    PDSHouseholdNotFound,
    PDSLookupError,
    PDSLookupUnavailable,
)
from care_tn.pds_import import (
    create_pds_preview,
    load_pds_preview,
    save_pds_preview,
)
from care_tn.permissions import HouseholdPermissions
from care_tn.provider_errors import HouseholdProviderUnavailable, ProviderFailure
from care_tn.serializers import (
    HouseholdSerializer,
    PDSHouseholdImportRequestSerializer,
    PDSHouseholdLookupRequestSerializer,
    PDSHouseholdPreviewSerializer,
    PDSRationCardLookupRequestSerializer,
)
from care_tn.views import HouseholdOrganizationAccess


class PDSProviderFailure(APIException):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = "PDS could not return usable household details. Try again later."


class PDSHouseholdView(HouseholdOrganizationAccess, APIView):
    parser_classes = (JSONParser,)

    def permissions_controller(self, request):
        super().permissions_controller(request)
        if self.organization.org_type != "govt":
            raise PermissionDenied(
                "PDS household lookup is unavailable for this organization."
            )
        organization_ids = [self.organization.pk, *self.organization.parent_cache]
        handler = AuthorizationHandler()
        required = (
            HouseholdPermissions.can_lookup_tn_households_by_aadhaar.name,
            "can_list_patients",
            "can_create_patient",
        )
        if not all(
            handler.check_permission_in_organization(
                [permission], request.user, organization_ids
            )
            for permission in required
        ):
            raise PermissionDenied(
                "You do not have PDS household import access in this organization."
            )
        return True

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        add_never_cache_headers(response)
        return response


class PDSLookupThrottle(UserRateThrottle):
    scope = "tn_pds_aadhaar_lookup"
    rate = "12/min"


@method_decorator(sensitive_post_parameters(), name="dispatch")
class PDSHouseholdLookupView(PDSHouseholdView):
    throttle_classes = (PDSLookupThrottle,)
    serializer_class = PDSHouseholdLookupRequestSerializer
    not_found_detail = "No PDS household was found for this Aadhaar."
    settings_prefix = None

    @extend_schema(
        request=PDSHouseholdLookupRequestSerializer,
        responses=PDSHouseholdPreviewSerializer,
    )
    @sensitive_variables("serializer")
    def post(self, request, organization_id):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            preview = create_pds_preview(
                self.organization, request.user, **serializer.validated_data
            )
        except PDSHouseholdNotFound:
            raise NotFound(self.not_found_detail) from None
        except PDSLookupUnavailable:
            raise HouseholdProviderUnavailable(
                "PDS",
                ProviderFailure.CONFIGURATION,
                settings_prefix=self.settings_prefix,
            ) from None
        except PDSLookupError as error:
            if error.failure is not None:
                raise HouseholdProviderUnavailable(
                    "PDS",
                    error.failure,
                    upstream_status=error.upstream_status,
                    settings_prefix=self.settings_prefix,
                ) from None
            raise PDSProviderFailure from None
        return Response(PDSHouseholdPreviewSerializer(preview).data)


@extend_schema_view(
    post=extend_schema(
        request=PDSRationCardLookupRequestSerializer,
        responses=PDSHouseholdPreviewSerializer,
    )
)
class PDSRationCardLookupView(PDSHouseholdLookupView):
    serializer_class = PDSRationCardLookupRequestSerializer
    not_found_detail = "No PDS household was found for this ration card."
    settings_prefix = "PDS_RATION_CARD"


@method_decorator(sensitive_post_parameters(), name="dispatch")
class PDSHouseholdImportView(PDSHouseholdView):
    @extend_schema(
        request=PDSHouseholdImportRequestSerializer, responses=HouseholdSerializer
    )
    @sensitive_variables("serializer", "preview")
    def post(self, request, organization_id):
        serializer = PDSHouseholdImportRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        preview = load_pds_preview(
            serializer.validated_data["token"], self.organization, request.user
        )
        household = save_pds_preview(
            self.organization, request.user, preview, serializer.validated_data
        )
        return Response(HouseholdSerializer(household).data)
