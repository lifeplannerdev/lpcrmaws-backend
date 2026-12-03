from django.conf import settings
from django.db import models
from django.db.models import Q
from storages.backends.s3boto3 import S3Boto3Storage

COMPANY_CHOICES = [('LP', 'LP'), ('FLAG', 'FLAG'), ('FDS', 'FILMAATIC')]
OPEN_CASE_STATUSES = ['DRAFT', 'IN_PROGRESS', 'AWAITING_SIGNOFF']


class HandoverItem(models.Model):
    TYPE_CHOICES = [
        ('LOGIN', 'Login'), ('MAILBOX', 'Mailbox'), ('PHONE', 'Phone'), ('DEVICE', 'Device'),
        ('DUTY', 'Duty'), ('FILE', 'File'), ('LINK', 'Link'), ('NOTE', 'Note'),
    ]
    STATUS_CHOICES = [('ACTIVE', 'Active'), ('TRANSFERRED', 'Transferred'), ('RETIRED', 'Retired')]
    PHONE_KIND_CHOICES = [
        ('SIM', 'SIM'), ('MOBILE', 'Mobile'), ('LANDLINE', 'Landline'), ('EXTENSION', 'Extension'),
    ]

    company = models.CharField(max_length=10, choices=COMPANY_CHOICES, default='LP', db_index=True)
    holder = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='handover_items')
    item_type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    title = models.CharField(max_length=255)
    details = models.TextField(blank=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='ACTIVE')
    credential = models.ForeignKey(
        'credentials.Credential', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    asset = models.ForeignKey('hr.Asset', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    phone_number = models.CharField(max_length=30, blank=True)
    phone_kind = models.CharField(max_length=10, choices=PHONE_KIND_CHOICES, blank=True)
    voxbay_ref = models.CharField(max_length=100, blank=True)
    url = models.URLField(blank=True)
    file = models.FileField(storage=S3Boto3Storage(), upload_to='handover/%Y/%m/', blank=True, null=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='handover_items_created',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['item_type', 'title']

    def __str__(self):
        return f'{self.item_type}: {self.title}'


class HandoverCase(models.Model):
    STATUS_CHOICES = [
        ('DRAFT', 'Draft'), ('IN_PROGRESS', 'In progress'), ('AWAITING_SIGNOFF', 'Awaiting sign-off'),
        ('CLOSED', 'Closed'), ('CANCELLED', 'Cancelled'),
    ]

    company = models.CharField(max_length=10, choices=COMPANY_CHOICES, default='LP', db_index=True)
    leaver = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='handover_cases_as_leaver')
    successor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
        related_name='handover_cases_as_successor',
    )
    last_working_day = models.DateField(null=True, blank=True)
    reason = models.CharField(max_length=255, blank=True)
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='DRAFT', db_index=True)
    opened_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='handover_cases_opened')
    opened_at = models.DateTimeField(auto_now_add=True)
    signed_off_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
        related_name='handover_cases_signed_off',
    )
    signed_off_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    deactivate_leaver_on_close = models.BooleanField(default=False)

    class Meta:
        ordering = ['-opened_at']
        constraints = [
            models.UniqueConstraint(
                fields=['leaver'],
                condition=Q(status__in=OPEN_CASE_STATUSES),
                name='one_open_case_per_leaver',
            ),
        ]

    def __str__(self):
        return f'Handover case {self.pk} ({self.status})'


class HandoverCaseItem(models.Model):
    ACTION_CHOICES = [('PENDING', 'Pending'), ('REASSIGN', 'Reassign'), ('RETIRE', 'Retire')]

    case = models.ForeignKey(HandoverCase, on_delete=models.CASCADE, related_name='rows')
    item = models.ForeignKey(HandoverItem, on_delete=models.PROTECT, related_name='case_rows')
    action = models.CharField(max_length=10, choices=ACTION_CHOICES, default='PENDING')
    new_holder = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+',
    )
    title_snapshot = models.CharField(max_length=255, blank=True)
    type_snapshot = models.CharField(max_length=10, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+',
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    note = models.TextField(blank=True)
    rotation_confirmed = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['case', 'item'], name='unique_item_per_case'),
        ]


class HandoverAuditLog(models.Model):
    ACTION_CHOICES = [
        ('VIEW_CASE', 'View case'), ('REVEAL_SECRET', 'Reveal secret'), ('REASSIGN', 'Reassign'),
        ('SIGNOFF', 'Sign off'), ('CLOSE', 'Close'), ('CANCEL', 'Cancel'), ('OPEN', 'Open'),
    ]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    case = models.ForeignKey(HandoverCase, null=True, blank=True, on_delete=models.SET_NULL, related_name='audit_logs')
    item = models.ForeignKey(HandoverItem, null=True, blank=True, on_delete=models.SET_NULL, related_name='audit_logs')
    ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
