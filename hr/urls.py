from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .asset_api_views import (
    AssetAdjustQuantityAPI,
    AssetDetailAPI,
    AssetHandoverAcceptAPI,
    AssetHandoverCancelAPI,
    AssetHandoverListCreateAPI,
    AssetHandoverRejectAPI,
    AssetListCreateAPI,
    AssetLogListAPI,
    AssetMoveAPI,
    FloorViewSet,
    LocationViewSet,
)
from .views import (
    AssetCategoryViewSet,
    BranchViewSet,
    PenaltyListCreateAPI, 
    PenaltyDetailAPI, 
    AttendanceDocumentAPI, 
    AttendanceDocumentDeleteAPI,
    StaffListAPI,
    StaffDetailAPI,
    CandidateListCreateAPI,
    CandidateDetailAPI,
    DocumentDetailViewSet,
    PenaltyTypeViewSet,
)

router = DefaultRouter()
router.register(r'locations', LocationViewSet, basename='location')
router.register(r'cabins', LocationViewSet, basename='cabin')
router.register(r'floors', FloorViewSet, basename='floor')
router.register(r'asset-categories', AssetCategoryViewSet, basename='asset-category')
router.register(r'hr-branches', BranchViewSet, basename='hr-branch')
router.register(r'documents', DocumentDetailViewSet, basename='document')
router.register(r'penalty-types', PenaltyTypeViewSet, basename='penalty-type')

urlpatterns = [
    path("", include(router.urls)),
    path("penalties/", PenaltyListCreateAPI.as_view(), name="penalty-list-create"),
    path("penalties/<int:pk>/", PenaltyDetailAPI.as_view(), name="penalty-detail"),
    path("attendance/", AttendanceDocumentAPI.as_view(), name="attendance-list-create"),
    path("attendance/<int:pk>/", AttendanceDocumentDeleteAPI.as_view(), name="attendance-detail"),
    path("staffs/", StaffListAPI.as_view(), name="staff-list"),
    path("staffs/<int:pk>/", StaffDetailAPI.as_view(), name="staff-detail"),
    path('candidates/', CandidateListCreateAPI.as_view(), name='candidate-list-create'),
    path('candidates/<int:pk>/', CandidateDetailAPI.as_view(), name='candidate-detail'),
    path('assets/', AssetListCreateAPI.as_view(), name='asset-list-create'),
    path('assets/<int:pk>/', AssetDetailAPI.as_view(), name='asset-detail'),
    path('assets/<int:pk>/move/', AssetMoveAPI.as_view(), name='asset-move'),
    path('assets/<int:pk>/adjust-quantity/', AssetAdjustQuantityAPI.as_view(), name='asset-adjust-quantity'),
    path('asset-handovers/', AssetHandoverListCreateAPI.as_view(), name='asset-handover-list-create'),
    path('asset-handovers/<int:pk>/accept/', AssetHandoverAcceptAPI.as_view(), name='asset-handover-accept'),
    path('asset-handovers/<int:pk>/reject/', AssetHandoverRejectAPI.as_view(), name='asset-handover-reject'),
    path('asset-handovers/<int:pk>/cancel/', AssetHandoverCancelAPI.as_view(), name='asset-handover-cancel'),
    path('asset-log/', AssetLogListAPI.as_view(), name='asset-log'),
]