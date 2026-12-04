from django.core.management.base import BaseCommand

from hr.asset_handover_services import expire_pending


class Command(BaseCommand):
    help = 'Expire pending asset handovers past their deadline and apply the fallback.'

    def handle(self, *args, **options):
        self.stdout.write(str(expire_pending()))
