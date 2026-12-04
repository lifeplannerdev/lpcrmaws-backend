import importlib

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from hr.models import Asset, AssetCategory, AssetLog, Branch, Floor, Location


class AssetSpaceModelTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name='Kochi', company='LP')
        self.unit_cat = AssetCategory.objects.create(name='Laptop')
        self.bulk_cat = AssetCategory.objects.create(name='Chair')

    def test_floor_unique_per_branch(self):
        Floor.objects.create(branch=self.branch, name='Ground', level=0)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Floor.objects.create(branch=self.branch, name='Ground', level=1)
        other = Branch.objects.create(name='Calicut', company='LP')
        Floor.objects.create(branch=other, name='Ground', level=0)

    def test_tracking_mapping(self):
        self.assertEqual(self.unit_cat.tracking, 'UNIT')
        self.assertEqual(self.bulk_cat.tracking, 'BULK')
        for name in ['Laptops', 'ac', 'IP Phone', 'Wifi Router', 'Webcam', 'SIM']:
            self.assertEqual(AssetCategory(name=name).get_tracking(), 'UNIT', name)
        for name in ['Table', 'Whiteboard', 'Waste Bin']:
            self.assertEqual(AssetCategory(name=name).get_tracking(), 'BULK', name)

    def test_asset_tag_unique_and_auto(self):
        a = Asset.objects.create(name='Laptop A', company='LP', category=self.unit_cat, branch=self.branch)
        b = Asset.objects.create(name='Laptop B', company='LP', category=self.unit_cat, branch=self.branch)
        self.assertTrue(a.asset_tag)
        self.assertTrue(b.asset_tag)
        self.assertNotEqual(a.asset_tag, b.asset_tag)
        self.assertEqual(Asset.objects.get(pk=a.pk).asset_tag, a.asset_tag)
        a.name = 'Renamed'
        a.save()
        self.assertEqual(Asset.objects.get(pk=a.pk).asset_tag, a.asset_tag)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Asset.objects.filter(pk=b.pk).update(asset_tag=a.asset_tag)

    def test_unit_category_forces_quantity_one(self):
        with self.assertRaises(ValidationError):
            Asset.objects.create(name='Laptop', company='LP', category=self.unit_cat, quantity=5)
        Asset.objects.create(name='Chairs', company='LP', category=self.bulk_cat, quantity=5)

    def test_asset_defaults(self):
        a = Asset.objects.create(name='Chairs', company='LP', category=self.bulk_cat)
        self.assertEqual(a.quantity, 1)
        self.assertEqual(a.status, 'IN_USE')

    def test_asset_log_append_only(self):
        a = Asset.objects.create(name='Laptop', company='LP', category=self.unit_cat)
        log = AssetLog.objects.create(asset=a, company='LP', asset_label='Laptop', action='CREATED', quantity=1)
        self.assertIsNotNone(log.created_at)
        log.note = 'changed'
        with self.assertRaises(Exception):
            log.save()
        with self.assertRaises(Exception):
            log.delete()
        self.assertEqual(AssetLog.objects.count(), 1)

    def test_location_floor_nullable(self):
        loc = Location.objects.create(name='Room 1', company='LP', branch=self.branch)
        self.assertIsNone(loc.floor)
        fl = Floor.objects.create(branch=self.branch, name='First', level=1)
        loc.floor = fl
        loc.save()


class SeedAssetPermissionsTests(TestCase):
    def test_seed_permissions_idempotent(self):
        mod = importlib.import_module('hr.migrations.0003_seed_asset_permissions')
        AppPermission = apps.get_model('accounts', 'AppPermission')
        mod.seed_permissions(apps, None)
        mod.seed_permissions(apps, None)
        for name in ('assets:handover', 'assets:view_log'):
            self.assertEqual(AppPermission.objects.filter(name=name).count(), 1)
