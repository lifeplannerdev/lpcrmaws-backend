from django.core.management.base import BaseCommand

from accounts.models import AppPermission
from handover.permission_defs import HANDOVER_PERMISSIONS


class Command(BaseCommand):
    help = 'Loads handover:* permissions into the AppPermission table without attaching them to any role.'

    def handle(self, *args, **options):
        created_count = 0
        existing_count = 0
        for name, desc in HANDOVER_PERMISSIONS:
            perm_obj, created = AppPermission.objects.get_or_create(
                name=name, defaults={'description': desc},
            )
            if created:
                created_count += 1
                self.stdout.write(self.style.SUCCESS(f"  [+] Created permission: {name}"))
            else:
                existing_count += 1
                if perm_obj.description != desc:
                    perm_obj.description = desc
                    perm_obj.save(update_fields=['description'])
                self.stdout.write(f"  [=] Permission exists: {name}")
        self.stdout.write(self.style.SUCCESS(
            f"Handover permissions loaded ({created_count} created, {existing_count} existing). No roles modified."
        ))
