from django.db import migrations

ASSET_PERMISSIONS = [
    ('assets:handover', 'Hand over assets between people and rooms'),
    ('assets:view_log', 'View the asset activity log'),
]


def seed_permissions(apps, schema_editor):
    AppPermission = apps.get_model('accounts', 'AppPermission')
    for name, desc in ASSET_PERMISSIONS:
        AppPermission.objects.get_or_create(name=name, defaults={'description': desc})


def remove_permissions(apps, schema_editor):
    AppPermission = apps.get_model('accounts', 'AppPermission')
    AppPermission.objects.filter(name__in=[n for n, _ in ASSET_PERMISSIONS]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0002_seed_admin_dashboard_permission'),
        ('hr', '0002_asset_spaces'),
    ]

    operations = [
        migrations.RunPython(seed_permissions, remove_permissions),
    ]
