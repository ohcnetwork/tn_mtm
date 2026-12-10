from django.db import transaction
from django.urls import path
from rest_framework.routers import SimpleRouter

from care_tn.views import HouseholdViewSet, NHMHouseholdImportView

router = SimpleRouter(use_regex_path=False)
router.register(
    "organizations/<uuid:organization_id>/households",
    HouseholdViewSet,
    basename="tn-household",
)
urlpatterns = [
    path(
        "organizations/<uuid:organization_id>/households/import-nhm/",
        transaction.non_atomic_requests(NHMHouseholdImportView.as_view()),
        name="tn-household-import-nhm",
    ),
    *router.urls,
]
