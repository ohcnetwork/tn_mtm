from django.db import transaction
from django.urls import path
from rest_framework.routers import SimpleRouter

from care_tn.import_views import (
    FacilityRationShopViewSet,
    HouseholdImportView,
    ImportReferencesView,
)
from care_tn.pds_views import (
    PDSHouseholdImportView,
    PDSHouseholdLookupView,
    PDSRationCardLookupView,
)
from care_tn.views import (
    FacilityAreaListView,
    FacilityHouseholdListView,
    FacilityHouseholdStatsView,
    HouseholdStatsView,
    HouseholdViewSet,
    NHMHouseholdImportView,
    PatientPrimaryFacilityViewSet,
)

router = SimpleRouter(use_regex_path=False)
router.register(
    "organizations/<uuid:organization_id>/households",
    HouseholdViewSet,
    basename="tn-household",
)
router.register("people", PatientPrimaryFacilityViewSet, basename="tn-people")
router.register("ration-shops", FacilityRationShopViewSet, basename="tn-ration-shop")
urlpatterns = [
    path("households/stats/", HouseholdStatsView.as_view(), name="tn-household-stats"),
    path(
        "imports/households/",
        # Each household commits on its own, so a failure affects only that one.
        transaction.non_atomic_requests(HouseholdImportView.as_view()),
        name="tn-household-import",
    ),
    path(
        "imports/references/",
        ImportReferencesView.as_view(),
        name="tn-import-references",
    ),
    path(
        "facilities/<uuid:facility_id>/households/",
        FacilityHouseholdListView.as_view(),
        name="tn-facility-households",
    ),
    path(
        "facilities/<uuid:facility_id>/areas/",
        FacilityAreaListView.as_view(),
        name="tn-facility-areas",
    ),
    path(
        "facilities/<uuid:facility_id>/households/stats/",
        FacilityHouseholdStatsView.as_view(),
        name="tn-facility-household-stats",
    ),
    path(
        "organizations/<uuid:organization_id>/households/lookup-aadhaar/",
        transaction.non_atomic_requests(PDSHouseholdLookupView.as_view()),
        name="tn-household-lookup-aadhaar",
    ),
    path(
        "organizations/<uuid:organization_id>/households/lookup-ration-card/",
        transaction.non_atomic_requests(PDSRationCardLookupView.as_view()),
        name="tn-household-lookup-ration-card",
    ),
    path(
        "organizations/<uuid:organization_id>/households/import-aadhaar/",
        transaction.non_atomic_requests(PDSHouseholdImportView.as_view()),
        name="tn-household-import-aadhaar",
    ),
    path(
        "organizations/<uuid:organization_id>/households/import-pds/",
        transaction.non_atomic_requests(PDSHouseholdImportView.as_view()),
        name="tn-household-import-pds",
    ),
    path(
        "organizations/<uuid:organization_id>/households/import-nhm/",
        transaction.non_atomic_requests(NHMHouseholdImportView.as_view()),
        name="tn-household-import-nhm",
    ),
    *router.urls,
]
