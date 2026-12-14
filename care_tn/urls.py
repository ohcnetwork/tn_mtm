from django.db import transaction
from django.urls import path
from rest_framework.routers import SimpleRouter

from care_tn.pds_views import (
    PDSHouseholdImportView,
    PDSHouseholdLookupView,
    PDSRationCardLookupView,
)
from care_tn.views import (
    FacilityHouseholdListView,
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
urlpatterns = [
    path("households/stats/", HouseholdStatsView.as_view(), name="tn-household-stats"),
    path(
        "facilities/<uuid:facility_id>/households/",
        FacilityHouseholdListView.as_view(),
        name="tn-facility-households",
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
