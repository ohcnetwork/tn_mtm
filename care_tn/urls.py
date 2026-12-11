from django.db import transaction
from django.urls import path
from rest_framework.routers import SimpleRouter

from care_tn.pds_views import PDSHouseholdImportView, PDSHouseholdLookupView
from care_tn.views import HouseholdStatsView, HouseholdViewSet, NHMHouseholdImportView

router = SimpleRouter(use_regex_path=False)
router.register(
    "organizations/<uuid:organization_id>/households",
    HouseholdViewSet,
    basename="tn-household",
)
urlpatterns = [
    path("households/stats/", HouseholdStatsView.as_view(), name="tn-household-stats"),
    path(
        "organizations/<uuid:organization_id>/households/lookup-aadhaar/",
        transaction.non_atomic_requests(PDSHouseholdLookupView.as_view()),
        name="tn-household-lookup-aadhaar",
    ),
    path(
        "organizations/<uuid:organization_id>/households/import-aadhaar/",
        transaction.non_atomic_requests(PDSHouseholdImportView.as_view()),
        name="tn-household-import-aadhaar",
    ),
    path(
        "organizations/<uuid:organization_id>/households/import-nhm/",
        transaction.non_atomic_requests(NHMHouseholdImportView.as_view()),
        name="tn-household-import-nhm",
    ),
    *router.urls,
]
