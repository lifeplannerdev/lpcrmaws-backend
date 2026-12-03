from django.db import migrations

from handover.permission_defs import HANDOVER_PERMISSIONS


def seed_permissions(apps, schema_editor):
    AppPermission = apps.get_model('accounts', 'AppPermission')
    for name, desc in HANDOVER_PERMISSIONS:
        AppPermission.objects.get_or_create(name=name, defaults={'description': desc})


def remove_permissions(apps, schema_editor):
    AppPermission = apps.get_model('accounts', 'AppPermission')
    AppPermission.objects.filter(name__in=[n for n, _ in HANDOVER_PERMISSIONS]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0002_seed_admin_dashboard_permission'),
        ('handover', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(seed_permissions, remove_permissions),
    ]
