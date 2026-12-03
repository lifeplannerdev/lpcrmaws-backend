from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase

from accounts.models import AppPermission, Role
from handover.models import HandoverCase, HandoverCaseItem, HandoverItem
from handover.permission_defs import HANDOVER_PERMISSIONS

User = get_user_model()

EXPECTED_NAMES = {
    'handover:view_own',
    'handover:view_all',
    'handover:manage',
    'handover:reveal_secrets',
    'handover:signoff',
    'handover:all_companies',
}


class HandoverModelTests(TestCase):
    def setUp(self):
        self.leaver = User.objects.create_user(username='leaver', password='x')
        self.hr = User.objects.create_user(username='hr', password='x')

    def _case(self, status):
        return HandoverCase.objects.create(
            company='LP', leaver=self.leaver, opened_by=self.hr, status=status,
        )

    def test_one_open_case_per_leaver(self):
        self._case('DRAFT')
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self._case('IN_PROGRESS')

    def test_closed_case_does_not_block_new_case(self):
        self._case('CLOSED')
        self._case('CANCELLED')
        self._case('DRAFT')
        self.assertEqual(HandoverCase.objects.filter(leaver=self.leaver).count(), 3)

    def test_case_item_unique_per_case(self):
        case = self._case('DRAFT')
        item = HandoverItem.objects.create(
            company='LP', holder=self.leaver, item_type='NOTE',
            title='Duty', created_by=self.hr,
        )
        HandoverCaseItem.objects.create(case=case, item=item)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                HandoverCaseItem.objects.create(case=case, item=item)


class SeedHandoverPermissionsTests(TestCase):
    def test_seed_command_is_idempotent_and_creates_six_permissions(self):
        # Migration 0002 already seeds them; clear so the command itself must create them.
        AppPermission.objects.filter(name__startswith='handover:').delete()
        call_command('seed_handover_permissions', stdout=StringIO())
        call_command('seed_handover_permissions', stdout=StringIO())
        names = set(
            AppPermission.objects.filter(name__startswith='handover:')
            .values_list('name', flat=True)
        )
        self.assertEqual(names, EXPECTED_NAMES)
        self.assertEqual({n for n, _ in HANDOVER_PERMISSIONS}, EXPECTED_NAMES)
        self.assertEqual(AppPermission.objects.filter(name__startswith='handover:').count(), 6)
        self.assertFalse(Role.objects.filter(permissions__name__startswith='handover:').exists())
