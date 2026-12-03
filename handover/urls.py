from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import HandoverItemViewSet

router = DefaultRouter()
router.register(r'items', HandoverItemViewSet, basename='handover-item')

urlpatterns = [
    path('', include(router.urls)),
]
