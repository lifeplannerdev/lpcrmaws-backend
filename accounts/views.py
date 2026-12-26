# accounts/views.py
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import SAFE_METHODS, AllowAny, IsAuthenticated
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework import generics, filters, status
from rest_framework.pagination import PageNumberPagination
from .permissions import IsManagement, IsSuperAdmin, has_dynamic_permission, HasPermission
from leads.models import Lead
from trainers.models import Student
from hr.models import Candidate
from .models import User, ActivityLog
from rest_framework.exceptions import PermissionDenied
from django_filters.rest_framework import DjangoFilterBackend
from django.db.models import Q

from .services import PermissionService
from hr.asset_handover_services import release_assets_of_user

from .serializers import (
    StaffListSerializer,
    StaffDetailSerializer,
    StaffCreateSerializer,
    StaffUpdateSerializer,
    LoginSerializer,
    ActivityLogSerializer
)
from .filters import CompanyFilterBackend

# Pagination 
class StaffPagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = 'page_size'
    max_page_size = 100


from .dashboard_service import DashboardAggregationService


# Dashboard Stats & Aggregation Views
class DashboardStatsAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        has_admin_dash = has_dynamic_permission(user, 'admin:dashboard') or user.is_superuser
        is_admin = user.db_roles.filter(name="ADMIN").exists() or has_admin_dash
        has_leads = is_admin or has_dynamic_permission(user, 'leads:read_tenant') or has_dynamic_permission(user, 'leads:read_all')
        has_staff = is_admin or has_dynamic_permission(user, 'staff:read_tenant')
        has_students = is_admin or has_dynamic_permission(user, 'students:read_tenant')

        data = {}

        if has_leads:
            data["total_leads"] = Lead.objects.count()

        if has_staff:
            data["active_staff"] = User.objects.filter(is_active=True).count()
            data["staff_on_leave"] = User.objects.filter(is_on_leave=True).count()
            data["pending_candidates"] = Candidate.objects.filter(status='applied').count()

        if has_students:
            data["total_students"] = Student.objects.count()

        if not data and not has_admin_dash:
            raise PermissionDenied("You are not allowed to view dashboard stats")

        company = request.query_params.get('company', getattr(user, 'company', None))

        # Operational CRM aggregations via DashboardAggregationService
        agg_data = DashboardAggregationService.get_dashboard_data(user, company=company)

        # Attach aggregated metrics while preserving legacy top-level keys
        data["user_role"] = agg_data["user_role"]
        data["has_admin_dashboard"] = agg_data["has_admin_dashboard"]
        data["user"] = agg_data["user"]
        data["metrics"] = agg_data["metrics"]
        data["lead_pipeline"] = agg_data["lead_pipeline"]
        data["followup_stats"] = agg_data["followup_stats"]
        data["task_stats"] = agg_data["task_stats"]
        data["recent_activities"] = agg_data["recent_activities"]
        data["role_sections"] = agg_data["role_sections"]
        data["leads_change"] = 0
        data["staff_change"] = 0
        data["students_change"] = 0

        return Response(data)


class DashboardAggregationAPIView(APIView):
    """
    Dedicated endpoint for operational CRM dashboard aggregations (/api/dashboard/stats/)
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        has_admin_dash = has_dynamic_permission(user, 'admin:dashboard') or user.is_superuser
        is_admin = user.db_roles.filter(name="ADMIN").exists() or has_admin_dash
        has_leads = is_admin or has_dynamic_permission(user, 'leads:read_tenant') or has_dynamic_permission(user, 'leads:read_all')
        has_staff = is_admin or has_dynamic_permission(user, 'staff:read_tenant')
        has_students = is_admin or has_dynamic_permission(user, 'students:read_tenant')

        if not (is_admin or has_leads or has_staff or has_students):
            raise PermissionDenied("You are not allowed to view dashboard stats")

        company = request.query_params.get('company', getattr(user, 'company', None))
        agg_data = DashboardAggregationService.get_dashboard_data(user, company=company)
        return Response(agg_data)



# Recent Activities View
class ActivityLogListView(generics.ListAPIView):
    serializer_class   = ActivityLogSerializer
    permission_classes = [IsAuthenticated]
    filter_backends    = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields   = ['action', 'entity_type', 'user']
    search_fields      = ['entity_name', 'description']
    ordering_fields    = ['created_at']
    ordering           = ['-created_at']
 
    def get_queryset(self):
        qs = ActivityLog.objects.select_related('user').all()

        user = self.request.user
        if not user.db_roles.filter(name__in=['ADMIN', 'BUSINESS_HEAD', 'CEO']).exists():
            qs = qs.filter(
                Q(user=user) |
                Q(user__isnull=True, entity_type='Staff', entity_id=user.pk)
            )
        else:
            qs = qs.exclude(
                user__db_roles__name__in=['ADMIN', 'CEO']
            ).exclude(
                action__in=['USER_LOGIN', 'USER_LOGOUT'] 
            ).distinct()

        # Date range filters
        date_from = self.request.query_params.get('date_from')
        date_to   = self.request.query_params.get('date_to')
        if date_from:
            qs = qs.filter(created_at__date__gte=date_from)
        if date_to:
            qs = qs.filter(created_at__date__lte=date_to)
 
        return qs


class CurrentUserAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        return Response({
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "role_names": list(user.db_roles.values_list('name', flat=True)),
            "company": user.company,
            "is_superuser": user.is_superuser,
            "is_staff": user.is_staff,
            "permissions": PermissionService.get_user_permissions(user),
            "phone": user.phone if hasattr(user, 'phone') else None,
            "location": user.location if hasattr(user, 'location') else None,
            "profile_picture": request.build_absolute_uri(user.profile_picture.url) if user.profile_picture else None
        })


#Login View 
class LoginAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user"]
        refresh = RefreshToken.for_user(user)
        
        # Return refresh token in response body instead of cookie
        return Response({
            "message": "Login successful",
            "access": str(refresh.access_token),
            "refresh": str(refresh),
            "user": {
                "id": user.id,
                "username": user.username,
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "role_names": list(user.db_roles.values_list('name', flat=True)),
                "company": user.company,
                "is_superuser": user.is_superuser,
                "is_staff": user.is_staff,
                "permissions": PermissionService.get_user_permissions(user),
                "profile_picture": request.build_absolute_uri(user.profile_picture.url) if user.profile_picture else None
            }
        }, status=status.HTTP_200_OK)


# Token Refresh View - Updated
class RefreshTokenAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        refresh_token = request.data.get("refresh_token")

        if not refresh_token:
            return Response(
                {"detail": "Refresh token not found"},
                status=status.HTTP_401_UNAUTHORIZED
            )

        try:
            refresh = RefreshToken(refresh_token)
            access_token = str(refresh.access_token)

            return Response({
                "access": access_token,
                "refresh": str(refresh) 
            }, status=status.HTTP_200_OK)

        except Exception as e:
            return Response(
                {"detail": "Invalid or expired refresh token"},
                status=status.HTTP_401_UNAUTHORIZED
            )


#Logout View
class LogoutAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        response = Response(
            {"message": "Logged out successfully"},
            status=status.HTTP_200_OK
        )
        response.delete_cookie(
            key="refresh_token",
            path="/",
            samesite="None"
        )
        
        return response


# Staff List View

class StaffListView(generics.ListAPIView):
    serializer_class = StaffListSerializer
    permission_classes = [IsManagement]
    pagination_class = StaffPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter, CompanyFilterBackend]
    search_fields = [
        'username', 'first_name', 'last_name',
        'email', 'db_roles__name', 'phone', 'location', 'team'
    ]
    ordering_fields = ['date_joined', 'username']
    ordering = ['-date_joined']

    def get_queryset(self):
        queryset = User.objects.all()

        status_param = self.request.query_params.get('status')
        if status_param == 'inactive':
            queryset = queryset.filter(is_active=False)
        elif status_param == 'active':
            queryset = queryset.filter(is_active=True, is_on_leave=False)
        elif status_param == 'on_leave':
            queryset = queryset.filter(is_on_leave=True)
        # default or 'all' might not filter by is_active at all, but for now we default to active if not specified
        elif not status_param:
            queryset = queryset.filter(is_active=True, is_on_leave=False)

        team = self.request.query_params.get('team')
        if team and team != "all":
            queryset = queryset.filter(team__iexact=team)

        return queryset

# Staff Detail View
class CanViewOrEditStaff(IsManagement):
    """Allow staff:read_tenant OR staff:edit_any OR staff:edit_tenant."""
    def has_permission(self, request, view):
        return (
            has_dynamic_permission(request.user, 'staff:read_tenant') or
            has_dynamic_permission(request.user, 'staff:edit_any') or
            has_dynamic_permission(request.user, 'staff:edit_tenant')
        )

class CanEditStaff(IsManagement):
    """Staff writes: staff:edit_any OR staff:edit_tenant. Viewing rights are not enough."""
    def has_permission(self, request, view):
        return (
            has_dynamic_permission(request.user, 'staff:edit_any') or
            has_dynamic_permission(request.user, 'staff:edit_tenant')
        )

class CanWriteRoles(IsManagement):
    """Roles are shared by every company, so changing them needs staff:edit_any. Reading is not limited here."""
    def has_permission(self, request, view):
        return request.method in SAFE_METHODS or has_dynamic_permission(request.user, 'staff:edit_any')

class StaffDetailView(generics.RetrieveAPIView):
    queryset = User.objects.all()
    serializer_class = StaffDetailSerializer
    permission_classes = [CanViewOrEditStaff]
    filter_backends = [CompanyFilterBackend]


# Staff Create View 
class StaffCreateView(generics.CreateAPIView):
    queryset = User.objects.all()
    serializer_class = StaffCreateSerializer
    permission_classes = [CanEditStaff]

    def create(self, request, *args, **kwargs):
        requested_company = request.data.get('company')
        if requested_company and requested_company != request.user.company:
            if not has_dynamic_permission(request.user, 'staff:access_flag'):
                raise PermissionDenied(f"You do not have permission to create staff for {requested_company}.")
                
        response = super().create(request, *args, **kwargs)
        
        # If user is a trainer and a branch_id is in request, update the trainer profile
        if 'branch_id' in request.data:
            branch_id = request.data.get('branch_id')
            username = request.data.get('username')
            if username:
                try:
                    # The user was created in super().create(), let's fetch it by username
                    user = User.objects.get(username=username)
                    
                    # Signal has already created trainer_profile
                    if user.db_roles.filter(name='TRAINER').exists() and hasattr(user, 'trainer_profile'):
                        user.trainer_profile.branch_id = branch_id if branch_id else None
                        user.trainer_profile.save()
                except Exception as e:
                    print(f"Error setting branch for trainer: {e}")

        response.data = {"message": "Staff created successfully"}
        return response


# Staff Update View
class StaffUpdateView(generics.UpdateAPIView):
    queryset = User.objects.all()
    serializer_class = StaffUpdateSerializer
    permission_classes = [CanEditStaff]
    filter_backends = [CompanyFilterBackend]

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', True)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)

        serializer.is_valid(raise_exception=True)
        was_active = instance.is_active
        self.perform_update(serializer)
        instance.refresh_from_db(fields=['is_active'])
        if was_active and not instance.is_active:
            # Employee left outside an exit handover case: their assets go to the Space Manager or the pool.
            release_assets_of_user(request.user, instance, 'Employee left')

        # Handle branch update for trainers
        if 'branch_id' in request.data:
            branch_id = request.data.get('branch_id')
            if instance.db_roles.filter(name='TRAINER').exists():
                try:
                    if hasattr(instance, 'trainer_profile'):
                        instance.trainer_profile.branch_id = branch_id if branch_id else None
                        instance.trainer_profile.save()
                except Exception as e:
                    print(f"Error setting branch for trainer: {e}")

        return Response(
            {"message": "Staff updated successfully"},
            status=status.HTTP_200_OK
        )





# Staff Asset Timeline View
class StaffAssetTimelineView(generics.ListAPIView):
    serializer_class = ActivityLogSerializer
    permission_classes = [IsManagement]
    pagination_class = StaffPagination
    filter_backends = [CompanyFilterBackend]

    def get_queryset(self):
        staff_id = self.kwargs.get('pk')
        # We find activity logs related to assets where metadata contains staff_id=staff_id
        # In Django, JSONField can be queried directly: metadata__staff_id=staff_id
        return ActivityLog.objects.filter(
            entity_type='Asset',
            metadata__staff_id=int(staff_id)
        ).order_by('-created_at')


class EmployeeListAPI(APIView):
    def get(self, request):
        source_filter = request.query_params.get('source_filter') == 'true'
        md_role_q = (
            Q(db_roles__name__iexact='managing_director') |
            Q(db_roles__name__iexact='managing director') |
            Q(db_roles__name__iexact='md')
        )
        if source_filter:
            qs = User.objects.filter(
                md_role_q |
                Q(db_roles__name__in=['DOCUMENTATION', 'OPERATION']) |
                Q(team__iexact='Sales'),
                is_active=True
            ).distinct()
        else:
            roles = request.query_params.get('roles')
            if roles:
                role_list = [r.strip() for r in roles.split(',')]
                qs = User.objects.filter(db_roles__name__in=role_list, is_active=True).distinct()
            else:
                qs = User.objects.filter(
                    db_roles__name__in=[
                        "ADM_MANAGER",
                        "ADM_COUNSELLOR",  
                        "ADM_EXEC",
                        "FOE",
                        "CM"
                    ],
                    is_active=True
                ).distinct()

        # Apply multi-tenant company filter manually since it's not a ListAPIView
        requested_company = request.query_params.get('company')
        if requested_company:
            if requested_company.lower() == 'all':
                if has_dynamic_permission(request.user, 'staff:access_flag'):
                    employees = qs
                else:
                    employees = qs.filter(company=request.user.company)
            else:
                if requested_company != request.user.company and not has_dynamic_permission(request.user, 'staff:access_flag'):
                    raise PermissionDenied(f"You do not have permission to access {requested_company} data.")
                employees = qs.filter(company=requested_company)
        else:
            if source_filter:
                employees = qs.filter(Q(company=request.user.company) | md_role_q).distinct()
            else:
                employees = qs.filter(company=request.user.company)

        data = []
        for emp in employees:
            role_names = list(emp.db_roles.values_list('name', flat=True))
            role_str = ", ".join(role_names)
            full_name = (emp.get_full_name() or emp.username or '').strip()

            if source_filter:
                is_md = any(
                    r.strip().lower() in {'managing_director', 'managing director', 'md'}
                    for r in role_names
                )
                is_sujin = 'sujin' in full_name.lower() or 'sujin' in (emp.username or '').lower()
                if is_md and is_sujin:
                    data.append({
                        "id": emp.id,
                        "name": "Sujin C. Cherian Referral",
                        "role": role_str,
                        "source_type": "referral",
                        "option_key": f"{emp.id}:referral",
                    })
                    data.append({
                        "id": emp.id,
                        "name": "Sujin C. Cherian Admission",
                        "role": role_str,
                        "source_type": "admission",
                        "option_key": f"{emp.id}:admission",
                    })
                    continue

                data.append({
                    "id": emp.id,
                    "name": full_name,
                    "role": role_str,
                    "source_type": None,
                    "option_key": str(emp.id),
                })
            else:
                data.append({
                    "id": emp.id,
                    "name": full_name,
                    "role": role_str,
                })

        return Response(data)

from .models import Role, AppPermission
from .serializers import RoleSerializer, AppPermissionSerializer, RoleDetailSerializer, UserProfileUpdateSerializer, ChangePasswordSerializer

class AppPermissionListView(generics.ListAPIView):
    queryset = AppPermission.objects.all().order_by('name')
    serializer_class = AppPermissionSerializer
    permission_classes = [IsManagement]
    pagination_class = None

class RoleListCreateView(generics.ListCreateAPIView):
    queryset = Role.objects.all().order_by('name')
    serializer_class = RoleSerializer
    permission_classes = [IsManagement, CanWriteRoles]

class RoleDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = Role.objects.all()
    serializer_class = RoleDetailSerializer
    permission_classes = [IsSuperAdmin, CanWriteRoles]

class UserProfileUpdateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request):
        serializer = UserProfileUpdateSerializer(request.user, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            user = request.user
            return Response({
                "message": "Profile updated successfully",
                "user": {
                    "id": user.id,
                    "username": user.username,
                    "email": user.email,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "role_names": list(user.db_roles.values_list('name', flat=True)),
                    "company": user.company,
                    "is_superuser": user.is_superuser,
                    "is_staff": user.is_staff,
                    "permissions": PermissionService.get_user_permissions(user),
                    "profile_picture": request.build_absolute_uri(user.profile_picture.url) if user.profile_picture else None,
                    "phone": user.phone
                }
            }, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class ChangePasswordAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data)
        if serializer.is_valid():
            user = request.user
            if not user.check_password(serializer.validated_data['old_password']):
                return Response({"old_password": ["Wrong password."]}, status=status.HTTP_400_BAD_REQUEST)
            
            user.set_password(serializer.validated_data['new_password'])
            user.save()
            return Response({"message": "Password updated successfully"}, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)