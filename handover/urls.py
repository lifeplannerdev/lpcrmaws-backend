from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import HandoverCaseViewSet, HandoverItemViewSet

router = DefaultRouter()
router.register(r'items', HandoverItemViewSet, basename='handover-item')
router.register(r'cases', HandoverCaseViewSet, basename='handover-case')

urlpatterns = [
    path('', include(router.urls)),
]
