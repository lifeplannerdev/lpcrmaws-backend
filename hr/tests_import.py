import os
import tempfile
import unittest

import openpyxl
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from hr.asset_import import parse_floor_workbook, run_import
from hr.models import Asset, AssetCategory, AssetLog, Branch, Floor, Location

User = get_user_model()

REAL_FILE = os.environ.get('FLOOR_INVENTORY_XLSX')

HEADER = ('Area / Room', 'Item', 'Qty', 'Notes')

SHEETS = {
    'Ground Floor': [
        ('Main', 'Laptop', 3, None),
        ('Main', 'Chair', 5, 'LP, FLAG, FDS'),
        ('Main', 'Round Logo Board', 3, 'LP, FLAG, FDS'),
        ('Cabin', 'Table', 2, 'Could be 2 or 3 - verify'),
        ('Cabin', 'Cable (unclear)', 1, 'Handwriting unclear'),
        ('TOTAL ITEMS', None, 14, None),
    ],
    '1st Floor': [
        ('Class 1', 'Chair', 4, None),
        ('Class 1', 'Chair', 2, None),
        ('TOTAL ITEMS', None, 6, None),
    ],
    '2nd Floor': [('Lab', 'PC', 2, None), ('TOTAL ITEMS', None, 2, None)],
    'Top Floor': [('Common', 'Fridge', 1, None), ('TOTAL ITEMS', None, 1, None)],
}


def build_workbook(path):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    wb.create_sheet('Summary').append(('Floor', 'Total'))
    items = wb.create_sheet('Item Totals')
    items.append(('Item', 'Total'))
    items.append(('Chair', 999))
    for name, rows in SHEETS.items():
        ws = wb.create_sheet(name)
        ws.append(HEADER)
        for r in rows:
            ws.append(r)
    wb.save(path)


class ImportTestBase(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory()
        cls.path = os.path.join(cls._tmp.name, 'inv.xlsx')
        build_workbook(cls.path)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        super().tearDownClass()

    def setUp(self):
        self.actor = User.objects.create_user(
            username='imp_actor', password='Password123!', company='LP', permissions=[],
        )
        self.rows = parse_floor_workbook(self.path)

    def apply(self):
        return run_import(self.actor, self.rows, dry_run=False)


class ParseTests(ImportTestBase):
    def test_parse_ignores_item_totals_sheet(self):
        self.assertTrue(all(r['item'] != 'TOTAL ITEMS' and r['room'] != 'TOTAL ITEMS' for r in self.rows))
        self.assertEqual(sum(r['qty'] for r in self.rows), 3 + 5 + 3 + 2 + 1 + 4 + 2 + 2 + 1)
        self.assertEqual({r['floor'] for r in self.rows}, set(SHEETS))
        self.assertEqual(self.rows[0], {'floor': 'Ground Floor', 'room': 'Main', 'item': 'Laptop', 'qty': 3, 'note': ''})


class DryRunTests(ImportTestBase):
    def test_dry_run_touches_no_tables(self):
        result = run_import(self.actor, self.rows)
        self.assertEqual(result['total'], 23)
        self.assertEqual(result['rooms']['Main'], 11)
        # Laptop 3 + Chair 1 + Logo 1 + Table 1 + Cable 1 + Chair 1 + PC 2 + Fridge 1
        self.assertEqual(result['created'], 11)
        for model in (Branch, Floor, Location, AssetCategory, Asset, AssetLog):
            self.assertEqual(model.objects.count(), 0, model.__name__)

    @unittest.skipUnless(REAL_FILE, 'FLOOR_INVENTORY_XLSX not set')
    def test_dry_run_creates_nothing_and_totals_304_on_real_file(self):
        rows = parse_floor_workbook(REAL_FILE)
        result = run_import(self.actor, rows)
        self.assertEqual(result['total'], 304)
        self.assertEqual(len(result['rooms']), 16)
        self.assertEqual(result['floors'], {'Ground Floor': 127, '1st Floor': 80, '2nd Floor': 68, 'Top Floor': 29})
        self.assertEqual(Asset.objects.count(), 0)
        self.assertEqual(Branch.objects.count(), 0)


class ApplyTests(ImportTestBase):
    def test_apply_creates_16_rooms_4_floors(self):
        result = self.apply()
        ktm = Branch.objects.get(name='LP KTM1', company='LP')
        self.assertEqual(Floor.objects.filter(branch=ktm).count(), 4)
        self.assertEqual(
            list(Floor.objects.filter(branch=ktm).order_by('level').values_list('name', 'level')),
            [('Ground Floor', 0), ('1st Floor', 1), ('2nd Floor', 2), ('Top Floor', 3)],
        )
        self.assertEqual(Location.objects.filter(branch=ktm).count(), 5)  # 5 rooms in the small workbook
        self.assertEqual(Location.objects.get(name='Main').floor.name, 'Ground Floor')
        self.assertEqual(result['created'], Asset.objects.count())

    def test_ho_and_kochi_created_empty(self):
        self.apply()
        for name in ('LP HO', 'LP KOCHI'):
            b = Branch.objects.get(name=name, company='LP')
            self.assertEqual(b.floors.count(), 0)
            self.assertEqual(b.locations.count(), 0)
            self.assertEqual(b.assets.count(), 0)

    def test_unit_items_become_n_records_bulk_one_record(self):
        self.apply()
        laptops = Asset.objects.filter(name='Laptop', assigned_location__name='Main')
        self.assertEqual(laptops.count(), 3)
        self.assertEqual(set(laptops.values_list('quantity', flat=True)), {1})
        chairs = Asset.objects.filter(name='Chair', assigned_location__name='Main')
        self.assertEqual(chairs.count(), 1)
        self.assertEqual(chairs.get().quantity, 5)
        self.assertEqual(chairs.get().notes, 'LP, FLAG, FDS')
        self.assertEqual(chairs.get().status, 'IN_USE')
        a = laptops.first()
        self.assertEqual((a.company, a.branch.name, a.assigned_to), ('LP', 'LP KTM1', None))
        self.assertEqual(AssetLog.objects.filter(action='IMPORTED').count(), Asset.objects.count())

    def test_duplicate_room_item_rows_are_merged(self):
        self.apply()
        chair = Asset.objects.get(name='Chair', assigned_location__name='Class 1')
        self.assertEqual(chair.quantity, 6)

    def test_verify_rows_flagged(self):
        result = self.apply()
        table = Asset.objects.get(name='Table')
        self.assertEqual(table.status, 'NEEDS_VERIFICATION')
        self.assertEqual(table.verify_note, 'Could be 2 or 3 - verify')
        cable = Asset.objects.get(name='Cable')
        self.assertEqual(cable.status, 'NEEDS_VERIFICATION')
        self.assertEqual(cable.verify_note, 'Handwriting unclear')
        self.assertFalse(Asset.objects.filter(name__icontains='unclear').exists())
        self.assertEqual(result['flagged'], 2)
        self.assertEqual(Asset.objects.filter(status='NEEDS_VERIFICATION').count(), 2)

    def test_logo_boards_three_bulk(self):
        self.apply()
        boards = Asset.objects.filter(name='Round Logo Board')
        self.assertEqual(boards.count(), 1)
        self.assertEqual(boards.get().quantity, 3)
        self.assertEqual(boards.get().category.tracking, 'BULK')

    def test_rerun_is_idempotent_creates_zero(self):
        first = self.apply()
        counts = {m: m.objects.count() for m in (Branch, Floor, Location, AssetCategory, Asset, AssetLog)}
        second = self.apply()
        self.assertGreater(first['created'], 0)
        self.assertEqual(second['created'], 0)
        self.assertEqual(second['total'], first['total'])
        for m, n in counts.items():
            self.assertEqual(m.objects.count(), n, m.__name__)

    def test_rerun_creates_only_missing_units(self):
        self.apply()
        Asset.objects.filter(name='Laptop').first().delete()
        again = self.apply()
        self.assertEqual(again['created'], 1)
        self.assertEqual(Asset.objects.filter(name='Laptop').count(), 3)

    def test_apply_rolls_back_on_failure(self):
        from unittest import mock
        with mock.patch('hr.asset_import.create_asset', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                self.apply()
        for model in (Branch, Floor, Location, AssetCategory, Asset):
            self.assertEqual(model.objects.count(), 0, model.__name__)


class CommandTests(ImportTestBase):
    def call(self, *args):
        from io import StringIO
        out = StringIO()
        call_command('import_floor_inventory', self.path, *args, stdout=out)
        return out.getvalue()

    def test_command_dry_run_default(self):
        out = self.call()
        self.assertIn('DRY RUN', out)
        self.assertIn('Ground Floor', out)
        self.assertEqual(Asset.objects.count(), 0)

    def test_command_apply_requires_actor(self):
        # no superuser exists and no --actor given
        with self.assertRaises(CommandError):
            self.call('--apply')

    def test_command_apply_with_actor(self):
        out = self.call('--apply', '--actor', 'imp_actor')
        self.assertIn('APPLIED', out)
        self.assertGreater(Asset.objects.count(), 0)

    def test_command_apply_defaults_to_first_superuser(self):
        User.objects.create_superuser(username='root_imp', password='Password123!', company='LP')
        out = self.call('--apply')
        self.assertIn('APPLIED', out)
        self.assertEqual(AssetLog.objects.filter(actor__username='root_imp').count(), Asset.objects.count())
