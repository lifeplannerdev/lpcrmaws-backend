from rest_framework import status, generics, filters
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.pagination import PageNumberPagination
from django.db.models import Count, Q, Case, When, IntegerField
from django.shortcuts import get_object_or_404
from rest_framework.views import APIView
from rest_framework.exceptions import PermissionDenied, ValidationError
from django.utils import timezone
from django.utils.timezone import now
import logging

from .models import Task, TaskUpdate
from .serializers import (
    TaskSerializer,
    TaskUpdateSerializer,
    EmployeeSerializer,
    UpcomingTaskSerializer,
)
from django.contrib.auth import get_user_model
from accounts.filters import CompanyFilterBackend
from accounts.permissions import has_dynamic_permission
from .permissions import (
    can_manage_all_tasks, can_manage_own_assigned_tasks,
    is_managing_director,
    IsTaskAssigner,
    get_user_task_locations,
    can_approve_task,
    TASK_ASSIGNERS,
    TASK_ASSIGNEES,
    TOP_MANAGEMENT,
    OPERATIONS,
)

# removed duplicate local pusher definitions — import from utils (single source of truth)
from utils import (
    notify_task_assigned,
    notify_task_status_updated,
    notify_task_submitted_for_approval,
    notify_task_approval_decision,
)

User = get_user_model()
logger = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _task_queryset_for_user(user, base_qs=None):
    if base_qs is None:
        base_qs = Task.objects.select_related("assigned_to", "assigned_by")

    if can_manage_all_tasks(user):
        return base_qs

    task_locations = get_user_task_locations(user)
    has_doc_perm = has_dynamic_permission(user, 'tasks:documentation')

    if task_locations or has_doc_perm:
        scoped_q = Q()
        for loc in task_locations:
            scoped_q |= Q(assigned_to__location__iexact=loc)
        if has_doc_perm:
            scoped_q |= Q(assigned_to__db_roles__name='DOCUMENTATION')
        return base_qs.filter(
            scoped_q | Q(assigned_to=user) | Q(assigned_by=user)
        ).distinct()

    if can_manage_own_assigned_tasks(user):
        return base_qs.filter(
            Q(assigned_to=user) | Q(assigned_by=user)
        ).distinct()

    if has_dynamic_permission(user, 'tasks:read_own'):
        return base_qs.filter(assigned_to=user)

    return base_qs.filter(
        Q(assigned_to=user) | Q(assigned_by=user)
    ).distinct()



def _apply_status_ordering(qs):
    """Order tasks: OVERDUE → QUERIED → PENDING_APPROVAL → PENDING → IN_PROGRESS → COMPLETED → CANCELLED."""
    return qs.annotate(
        status_priority=Case(
            When(status='OVERDUE', then=1),
            When(requires_attention_from__isnull=False, then=2),
            When(status='PENDING_APPROVAL', then=3),
            When(status='PENDING', then=4),
            When(status='IN_PROGRESS', then=5),
            When(status='COMPLETED', then=6),
            When(status='CANCELLED', then=7),
            default=8,
            output_field=IntegerField(),
        )
    ).order_by('status_priority', '-updated_at')


def _apply_priority_ordering(qs):
    """Order tasks: URGENT → HIGH → MEDIUM → LOW."""
    return qs.annotate(
        priority_order=Case(
            When(priority='URGENT', then=1),
            When(priority='HIGH',   then=2),
            When(priority='MEDIUM', then=3),
            When(priority='LOW',    then=4),
            default=5,
            output_field=IntegerField(),
        )
    )


# ── Pagination ────────────────────────────────────────────────────────────────

class TaskPagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = 'page_size'
    max_page_size = 50


class TaskUpdatePagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


# ── Task Stats ────────────────────────────────────────────────────────────────

class TaskStatsAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        qs = _task_queryset_for_user(user)
        qs = CompanyFilterBackend().filter_queryset(request, qs, self)

        # Apply month/year filters if provided
        month = request.query_params.get('month')
        year = request.query_params.get('year')
        
        if year and year != 'all':
            qs = qs.filter(created_at__year=year)
        if month and month != 'all':
            qs = qs.filter(created_at__month=month)

        user_filter = request.query_params.get('user')
        if user_filter:
            qs = qs.filter(assigned_to_id=user_filter)

        now_dt = timezone.now()
        overdue_count = qs.filter(
            Q(deadline__lt=now_dt) &
            ~Q(status='COMPLETED') &
            ~Q(status='CANCELLED') &
            ~Q(status='PENDING_APPROVAL')
        ).count()

        stats = qs.aggregate(
            total=Count('id'),
            pending=Count('id',          filter=Q(status='PENDING')),
            in_progress=Count('id',      filter=Q(status='IN_PROGRESS')),
            pending_approval=Count('id', filter=Q(status='PENDING_APPROVAL')),
            completed=Count('id',        filter=Q(status='COMPLETED')),
        )
        stats['overdue'] = overdue_count

        return Response(stats)


# ── Employee List ─────────────────────────────────────────────────────────────

class EmployeeListAPIView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = EmployeeSerializer
    filter_backends = [CompanyFilterBackend]

    def get_queryset(self):
        user = self.request.user
        for_tasks = self.request.query_params.get('for_tasks') == 'true'
        include_inactive = self.request.query_params.get('include_inactive') == 'true'
        exclude_self = self.request.query_params.get('exclude_self') == 'true'
        team = self.request.query_params.get('team')
        
        if for_tasks and not (can_manage_all_tasks(user) or has_dynamic_permission(user, 'tasks:edit_any')):
            qs = User.objects.filter(db_roles__name__in=TASK_ASSIGNEES).exclude(id=user.id)
        elif exclude_self:
            qs = User.objects.exclude(id=user.id)
        else:
            qs = User.objects.all()
            
        if not include_inactive:
            qs = qs.filter(is_active=True)

        if team and team.lower() != 'all':
            qs = qs.filter(team__iexact=team)

        task_locations = get_user_task_locations(user)
        has_doc_perm = has_dynamic_permission(user, 'tasks:documentation')
        is_global_manager = can_manage_all_tasks(user) or has_dynamic_permission(user, 'tasks:edit_any')

        if not is_global_manager and (task_locations or has_doc_perm):
            scoped_q = Q()
            for loc in task_locations:
                scoped_q |= Q(location__iexact=loc)
            if has_doc_perm:
                scoped_q |= Q(db_roles__name='DOCUMENTATION')
            qs = qs.filter(scoped_q).distinct()
            
        return qs.prefetch_related('db_roles').order_by('first_name', 'last_name', 'username')


# ── Task List / Create ────────────────────────────────────────────────────────

class TaskListCreateAPIView(generics.ListCreateAPIView):
    serializer_class = TaskSerializer
    pagination_class = TaskPagination
    filter_backends = [filters.SearchFilter, CompanyFilterBackend]
    search_fields = ['title', 'description']

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsTaskAssigner()]
        return [IsAuthenticated()]

    def get_queryset(self):
        qs = _apply_status_ordering(
            _task_queryset_for_user(self.request.user)
        )

        status_filter = self.request.query_params.get('status')
        if status_filter and status_filter != 'all':
            qs = qs.filter(status=status_filter)

        priority_filter = self.request.query_params.get('priority')
        if priority_filter and priority_filter != 'all':
            qs = qs.filter(priority=priority_filter)

        date_filter = self.request.query_params.get('date_filter')
        if date_filter and date_filter != 'all':
            if date_filter == 'today':
                qs = qs.filter(created_at__date=timezone.now().date())
            elif date_filter == 'yesterday':
                qs = qs.filter(created_at__date=timezone.now().date() - timezone.timedelta(days=1))
            else:
                # Assuming specific date format YYYY-MM-DD
                try:
                    qs = qs.filter(created_at__date=date_filter)
                except ValueError:
                    pass

        month_filter = self.request.query_params.get('month')
        if month_filter and month_filter != 'all':
            qs = qs.filter(created_at__month=month_filter)
            
        year_filter = self.request.query_params.get('year')
        if year_filter and year_filter != 'all':
            qs = qs.filter(created_at__year=year_filter)

        user_filter = self.request.query_params.get('user')
        if user_filter:
            qs = qs.filter(assigned_to_id=user_filter)

        return qs.select_related('requires_attention_from').prefetch_related('assigned_to__db_roles')

    def perform_create(self, serializer):
        user = self.request.user
        assigned_to = serializer.validated_data.get('assigned_to')

        # Location & Role permission validation for scoped assigners
        task_locations = get_user_task_locations(user)
        has_doc_perm = has_dynamic_permission(user, 'tasks:documentation')
        is_global_manager = can_manage_all_tasks(user) or has_dynamic_permission(user, 'tasks:edit_any')

        if not is_global_manager and (task_locations or has_doc_perm):
            target_loc = (assigned_to.location or "").strip().lower() if assigned_to else ""
            is_valid_target = False
            if task_locations and target_loc in task_locations:
                is_valid_target = True
            if has_doc_perm and assigned_to and assigned_to.db_roles.filter(name='DOCUMENTATION').exists():
                is_valid_target = True

            if not is_valid_target:
                allowed_desc = []
                if task_locations:
                    allowed_desc.append(f"location ({', '.join(task_locations).title()})")
                if has_doc_perm:
                    allowed_desc.append("DOCUMENTATION role")
                raise ValidationError(
                    f"You can only assign tasks to staff in your designated {' or '.join(allowed_desc)}."
                )

        # OPS / CM cannot assign tasks to ADMIN or CEO
        if user.db_roles.filter(name__in=OPERATIONS).exists() and assigned_to:
            if assigned_to.db_roles.filter(name__in=TOP_MANAGEMENT).exists():
                raise ValidationError(
                    "OPS and CM can only assign tasks to execution-level employees."
                )

        task = serializer.save(assigned_by=user, company=user.company)

        # 🔔 Notify the assignee about the new task
        notify_task_assigned(task=task, assigned_by=user)


# ── Task Detail / Update / Delete ─────────────────────────────────────────────

class TaskDetailAPIView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = TaskSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return _task_queryset_for_user(self.request.user)

    def _check_edit_permission(self, task):
        user = self.request.user
        
        if can_manage_all_tasks(user) or has_dynamic_permission(user, 'tasks:edit_any'):
            return
            
        if task.assigned_by == user:
            return

        task_locations = get_user_task_locations(user)
        if task_locations and (task.assigned_to.location or "").strip().lower() in task_locations:
            return

        if has_dynamic_permission(user, 'tasks:documentation') and task.assigned_to and task.assigned_to.db_roles.filter(name='DOCUMENTATION').exists():
            return
            
        raise PermissionDenied(
            "Only the creator of this task or an authorized assigner can edit or delete it."
        )

    def update(self, request, *args, **kwargs):
        self._check_edit_permission(self.get_object())
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._check_edit_permission(self.get_object())
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._check_edit_permission(self.get_object())
        return super().destroy(request, *args, **kwargs)

    def perform_update(self, serializer):
        task = self.get_object()
        old_status = task.status
        new_status = serializer.validated_data.get('status', old_status)

        instance = serializer.save()

        if old_status != new_status:
            TaskUpdate.objects.create(
                task=instance,
                updated_by=self.request.user,
                previous_status=old_status,
                new_status=new_status,
                notes=f"Status changed by {self.request.user.username}"
            )

        
            notify_task_status_updated(
                task=instance,
                updated_by=self.request.user,
                old_status=old_status,
                new_status=new_status,
                notes=f"Status changed by {self.request.user.username}",
            )


# ── Task Updates ─────────────────────────────────────

class TaskUpdateListCreateAPIView(generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = TaskUpdateSerializer
    pagination_class = TaskUpdatePagination

    def _get_task(self):
        return get_object_or_404(Task, pk=self.kwargs["task_id"])

    def get_queryset(self):
        task = self._get_task()
        user = self.request.user

        # 1. Superusers, Top management, or users with task read/edit permissions
        if can_manage_all_tasks(user) or has_dynamic_permission(user, 'tasks:edit_any'):
            return TaskUpdate.objects.filter(task=task).select_related('updated_by').order_by("-created_at")

        # 2. Assigner or Assignee of the task
        if task.assigned_by == user or task.assigned_to == user:
            return TaskUpdate.objects.filter(task=task).select_related('updated_by').order_by("-created_at")

        # 3. Operations team or task assigners
        if can_manage_own_assigned_tasks(user):
            return TaskUpdate.objects.filter(task=task).select_related('updated_by').order_by("-created_at")

        # 4. Check if task is accessible via user task queryset
        if _task_queryset_for_user(user).filter(id=task.id).exists():
            return TaskUpdate.objects.filter(task=task).select_related('updated_by').order_by("-created_at")

        raise PermissionDenied("You do not have access to this task.")

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['task'] = self._get_task()
        return context

    def perform_create(self, serializer):
        task = self._get_task()

        user = self.request.user
        
        # Check permission to post update
        can_post = False
        if task.assigned_to == user or task.assigned_by == user:
            can_post = True
        elif can_manage_all_tasks(user) or can_manage_own_assigned_tasks(user):
            can_post = True
            
        if not can_post:
            raise PermissionDenied("You do not have permission to post updates on this task.")

        old_status = task.status

        # Notes-only update — status changes go through /tasks/<id>/status/
        update = serializer.save(
            task=task,
            updated_by=user,
            previous_status=old_status,
            new_status=old_status,  # status unchanged here
        )
        
        # Determine who needs to reply based on who posted the remark
        if user == task.assigned_to:
            task.requires_attention_from = task.assigned_by
        else:
            task.requires_attention_from = task.assigned_to
            
        task.save(update_fields=['requires_attention_from', 'updated_at'])
        
        # Notify the other party
        try:
            from utils import notify_task_remark
            notify_task_remark(task, update)
        except Exception as e:
            logger.error(f"Failed to send remark notification: {e}")


# ── Tasks Assigned By Me ──────────────────────────────────────────────────────

class TasksAssignedByMeAPIView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = TaskSerializer
    pagination_class = TaskPagination

    def get_queryset(self):
        user = self.request.user
        if not (user.is_superuser or can_manage_own_assigned_tasks(user)):
            return Task.objects.none()
        qs = Task.objects.filter(assigned_by=user).select_related('assigned_to', 'assigned_by')
        qs = CompanyFilterBackend().filter_queryset(self.request, qs, self)
        return _apply_status_ordering(qs)


# ── Task Status Update ────────────────────────────────────────────────────────
# Single endpoint for all status changes by the assignee.

class TaskStatusUpdateAPIView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = TaskUpdateSerializer

    def post(self, request, pk):
        task = get_object_or_404(Task, pk=pk)

        if request.user != task.assigned_to and not is_managing_director(request.user):
            return Response(
                {"detail": "Only the assigned employee or Managing Director can change the task status."},
                status=status.HTTP_403_FORBIDDEN
            )

        new_status = request.data.get("status")
        notes = request.data.get("notes", "").strip()

        if not new_status or new_status not in dict(Task.STATUS_CHOICES):
            return Response(
                {"detail": "Invalid or missing status."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Determine target status: If non-MD marks as COMPLETED, it goes to PENDING_APPROVAL
        is_submitting_for_approval = (new_status == 'COMPLETED' and not is_managing_director(request.user))
        target_status = 'PENDING_APPROVAL' if is_submitting_for_approval else new_status

        if target_status == task.status:
            return Response(
                {"detail": "New status must differ from the current status."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if new_status in ['COMPLETED', 'CANCELLED'] and not notes:
            return Response(
                {"detail": "Notes are required when completing or cancelling a task."},
                status=status.HTTP_400_BAD_REQUEST
            )

        old_status = task.status

        try:
            update = TaskUpdate.objects.create(
                task=task,
                updated_by=request.user,
                previous_status=old_status,
                new_status=target_status,
                notes=notes
            )
        except Exception as e:
            logger.error(f"Error creating TaskUpdate: {str(e)}", exc_info=True)
            return Response(
                {"detail": f"Failed to create update: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        try:
            task.status = target_status
            task.requires_attention_from = None # Clear attention flag on status change
            task.save(update_fields=['status', 'requires_attention_from', 'updated_at'])
        except Exception as e:
            logger.error(f"Error updating task status: {str(e)}", exc_info=True)
            return Response(
                {"detail": f"Failed to update task: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        if is_submitting_for_approval:
            # 🔔 Notify Managing Director and task assigner
            notify_task_submitted_for_approval(
                task=task,
                submitted_by=request.user,
                notes=notes,
            )
            return Response({
                "detail": "Task marked as complete and submitted for Managing Director approval.",
                "update_id": update.id,
                "status": "PENDING_APPROVAL",
                "pending_approval": True,
            })
        else:
            # 🔔 Notify the task creator that status was updated
            notify_task_status_updated(
                task=task,
                updated_by=request.user,
                old_status=old_status,
                new_status=target_status,
                notes=notes,
            )
            return Response({
                "detail": "Status updated successfully",
                "update_id": update.id,
                "status": target_status,
            })


# ── Task Approval & Rejection ─────────────────────────────────────────────────

class TaskApproveAPIView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        task = get_object_or_404(Task, pk=pk)

        # "see approving own task is not possible for them"
        if task.assigned_to == request.user and not request.user.is_superuser:
            return Response(
                {"detail": "You cannot approve your own task."},
                status=status.HTTP_403_FORBIDDEN
            )

        if not can_approve_task(request.user, task):
            return Response(
                {"detail": "You do not have permission to approve this task."},
                status=status.HTTP_403_FORBIDDEN
            )

        if task.status != 'PENDING_APPROVAL':
            return Response(
                {"detail": f"Task cannot be approved because its current status is '{task.status}' (expected 'PENDING_APPROVAL')."},
                status=status.HTTP_400_BAD_REQUEST
            )

        notes = request.data.get("notes", "").strip() or f"Task completion approved by {request.user.get_full_name() or request.user.username}."
        old_status = task.status

        try:
            update = TaskUpdate.objects.create(
                task=task,
                updated_by=request.user,
                previous_status=old_status,
                new_status='COMPLETED',
                notes=notes
            )
        except Exception as e:
            logger.error(f"Error creating TaskUpdate on approval: {str(e)}", exc_info=True)
            return Response(
                {"detail": f"Failed to record approval: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        try:
            task.status = 'COMPLETED'
            task.completed_at = timezone.now()
            task.requires_attention_from = None
            task.save(update_fields=['status', 'completed_at', 'requires_attention_from', 'updated_at'])
        except Exception as e:
            logger.error(f"Error updating task status on approval: {str(e)}", exc_info=True)
            return Response(
                {"detail": f"Failed to update task: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        # 🔔 Notify the assignee that task was approved
        notify_task_approval_decision(
            task=task,
            decided_by=request.user,
            approved=True,
            notes=notes
        )

        return Response({
            "detail": "Task approved successfully and marked as completed.",
            "update_id": update.id,
            "status": "COMPLETED",
        })


class TaskRejectAPIView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        task = get_object_or_404(Task, pk=pk)

        # "see approving own task is not possible for them"
        if task.assigned_to == request.user and not request.user.is_superuser:
            return Response(
                {"detail": "You cannot reject your own task."},
                status=status.HTTP_403_FORBIDDEN
            )

        if not can_approve_task(request.user, task):
            return Response(
                {"detail": "You do not have permission to reject this task."},
                status=status.HTTP_403_FORBIDDEN
            )

        if task.status != 'PENDING_APPROVAL':
            return Response(
                {"detail": f"Task cannot be rejected because its current status is '{task.status}' (expected 'PENDING_APPROVAL')."},
                status=status.HTTP_400_BAD_REQUEST
            )

        notes = request.data.get("notes", "").strip()
        new_deadline_str = request.data.get("new_deadline")

        parsed_deadline = None
        if new_deadline_str:
            try:
                from datetime import datetime
                parsed_deadline = datetime.strptime(str(new_deadline_str).strip(), "%Y-%m-%d").date()
            except ValueError:
                return Response(
                    {"detail": "Invalid deadline format. Expected YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST
                )

        update_notes = notes or "Task completion rejected by Managing Director. Task remains in progress."
        if parsed_deadline:
            update_notes += f" [Deadline updated to {parsed_deadline}]"

        old_status = task.status

        try:
            update = TaskUpdate.objects.create(
                task=task,
                updated_by=request.user,
                previous_status=old_status,
                new_status='IN_PROGRESS',
                notes=update_notes
            )
        except Exception as e:
            logger.error(f"Error creating TaskUpdate on rejection: {str(e)}", exc_info=True)
            return Response(
                {"detail": f"Failed to record rejection: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        try:
            # "if he rejects the task prevails ,while rejecting give an opttion to chnage deadline (optional)"
            task.status = 'IN_PROGRESS'
            task.completed_at = None
            task.requires_attention_from = task.assigned_to
            update_fields = ['status', 'completed_at', 'requires_attention_from', 'updated_at']

            if parsed_deadline:
                task.deadline = parsed_deadline
                update_fields.append('deadline')

            task.save(update_fields=update_fields)
        except Exception as e:
            logger.error(f"Error updating task status on rejection: {str(e)}", exc_info=True)
            return Response(
                {"detail": f"Failed to update task: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        # 🔔 Notify the assignee that task completion was rejected
        notify_task_approval_decision(
            task=task,
            decided_by=request.user,
            approved=False,
            notes=notes,
            new_deadline=parsed_deadline
        )

        return Response({
            "detail": "Task completion rejected. Task remains in progress.",
            "update_id": update.id,
            "status": "IN_PROGRESS",
            "deadline": str(task.deadline),
        })


# ── Pending Tasks ─────────────────────────────────────────────────────────────

class PendingTasksAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        base_qs = Task.objects.filter(
            status__in=['PENDING', 'IN_PROGRESS']
        ).select_related('assigned_to', 'assigned_by')
        qs = _task_queryset_for_user(user, base_qs=base_qs)
        qs = CompanyFilterBackend().filter_queryset(request, qs, self)
        qs = _apply_priority_ordering(qs).order_by('priority_order', 'deadline')
        qs = qs.select_related('requires_attention_from').prefetch_related('assigned_to__db_roles')
        return Response(TaskSerializer(qs, many=True).data)


# ── Upcoming Tasks ────────────────────────────────────────────────────────────

class UpcomingTasksAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        base_qs = Task.objects.filter(deadline__gte=now()).exclude(status__in=['COMPLETED', 'CANCELLED']).select_related('assigned_to', 'assigned_by')
        qs = _task_queryset_for_user(user, base_qs=base_qs)
        qs = CompanyFilterBackend().filter_queryset(request, qs, self)
        qs = qs.order_by("deadline")[:5]
        return Response(UpcomingTaskSerializer(qs, many=True).data)
