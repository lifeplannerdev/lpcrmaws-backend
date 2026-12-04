from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from hr.asset_import import parse_floor_workbook, run_import

EXPECTED_TOTAL = 304


class Command(BaseCommand):
    help = (
        'Import the Floor Inventory workbook into LP KTM1. Dry run by default; '
        'pass --apply to write.'
    )

    def add_arguments(self, parser):
        parser.add_argument('path', help='Path to the Floor Inventory .xlsx file')
        parser.add_argument('--apply', action='store_true', help='Write to the database')
        parser.add_argument('--actor', help='Username to log as actor (default: first superuser)')

    def _actor(self, username):
        User = get_user_model()
        if username:
            try:
                return User.objects.get(**{User.USERNAME_FIELD: username})
            except User.DoesNotExist:
                raise CommandError(f'Actor "{username}" does not exist.')
        actor = User.objects.filter(is_superuser=True).order_by('pk').first()
        if actor is None:
            raise CommandError('No superuser found; pass --actor <username>.')
        return actor

    def handle(self, *args, **options):
        apply = options['apply']
        actor = self._actor(options['actor']) if apply else None
        try:
            rows = parse_floor_workbook(options['path'])
        except (OSError, ValueError) as exc:
            raise CommandError(str(exc))
        result = run_import(actor, rows, dry_run=not apply)

        out = self.stdout.write
        out('APPLIED' if apply else 'DRY RUN (nothing written; use --apply to write)')
        out('')
        out('Per floor:')
        for floor, qty in result['floors'].items():
            out(f'  {floor}: {qty}')
        out('Per room:')
        for room, qty in result['rooms'].items():
            out(f'  {room}: {qty}')
        out('')
        out(f'Total items: {result["total"]} in {len(result["rooms"])} rooms '
            f'(equals {EXPECTED_TOTAL}: {"yes" if result["total"] == EXPECTED_TOTAL else "NO"})')
        out(f'Flagged rows (NEEDS_VERIFICATION): {result["flagged"]}')
        for r in rows:
            note = r['note'].lower()
            if 'verify' in note or 'unclear' in note or 'unclear)' in r['item'].lower():
                out(f'  - {r["floor"]} / {r["room"]} / {r["item"]} x{r["qty"]}: {r["note"]}')
        verb = 'Created' if apply else 'Would create'
        out(f'{verb} {result["created"]} asset records; skipped {result["skipped"]} already-present lines.')
