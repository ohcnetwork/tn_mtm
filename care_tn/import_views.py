from django.utils.cache import add_never_cache_headers
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from care_tn.household_import import (
    HouseholdImporter,
    HouseholdImportRequestSerializer,
    HouseholdImportResultSerializer,
    ImportReferencesRequestSerializer,
    describe_references,
    has_import_access,
    summarize,
)


class HouseholdImportAccess(APIView):
    parser_classes = (JSONParser,)

    def permissions_controller(self, request):
        # Each household is checked against its own organization as well.
        if not has_import_access(request.user):
            raise PermissionDenied("You do not have bulk household import access.")
        return True

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        add_never_cache_headers(response)
        return response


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
