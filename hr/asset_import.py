"""Floor inventory Excel import (LP KTM1).

parse_floor_workbook() reads only the four source floor sheets; the Summary, Room
Totals and Item Totals sheets are derived and are ignored. run_import() is a dry run
by default and, when applied, runs in a single transaction.
"""
import re
from collections import OrderedDict

import openpyxl
from django.db import transaction

from hr.asset_services import create_asset
from hr.models import Asset, AssetCategory, Branch, Floor, Location

FLOOR_LEVELS = OrderedDict([
    ('Ground Floor', 0),
    ('1st Floor', 1),
    ('2nd Floor', 2),
    ('Top Floor', 3),
])
EXTRA_BRANCHES = ('LP HO', 'LP KOCHI')
TOTAL_LABEL = 'total items'
_UNCLEAR_SUFFIX = re.compile(r'\s*\(unclear\)\s*$', re.IGNORECASE)


def _text(value):
    return '' if value is None else str(value).strip()


def parse_floor_workbook(path):
    """Return rows {floor, room, item, qty, note} from the four floor sheets."""
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        missing = [n for n in FLOOR_LEVELS if n not in wb.sheetnames]
        if missing:
            raise ValueError(f'Workbook is missing sheet(s): {", ".join(missing)}')
        rows = []
        for floor in FLOOR_LEVELS:
            for idx, (room, item, qty, note, *_rest) in enumerate(
                wb[floor].iter_rows(values_only=True, max_col=4), start=1
            ):
                room, item = _text(room), _text(item)
                if idx == 1 and room.lower().startswith('area'):
                    continue
                if not room and not item:
                    continue
                if room.lower() == TOTAL_LABEL or not item:
                    continue
                try:
                    qty_int = int(qty)
                except (TypeError, ValueError):
                    raise ValueError(f'{floor} row {idx}: invalid quantity {qty!r} for {item!r}')
                if qty_int < 1 or qty_int != float(qty):
                    raise ValueError(f'{floor} row {idx}: invalid quantity {qty!r} for {item!r}')
                rows.append({'floor': floor, 'room': room, 'item': item, 'qty': qty_int, 'note': _text(note)})
        return rows
    finally:
        wb.close()


def _normalise(rows):
    """Clean names, flag rows and merge duplicate (floor, room, item) lines."""
    merged = OrderedDict()
    for r in rows:
        if r['floor'] not in FLOOR_LEVELS:
            raise ValueError(f'Unknown floor {r["floor"]!r}')
        name = r['item'].strip()
        unclear_name = bool(_UNCLEAR_SUFFIX.search(name))
        name = _UNCLEAR_SUFFIX.sub('', name).strip()
        note = (r.get('note') or '').strip()
        flagged = unclear_name or any(w in note.lower() for w in ('verify', 'unclear'))
        key = (r['floor'], r['room'], name)
        entry = merged.setdefault(key, {'qty': 0, 'notes': [], 'flagged': False})
        entry['qty'] += int(r['qty'])
        entry['flagged'] = entry['flagged'] or flagged
        if note and note not in entry['notes']:
            entry['notes'].append(note)
    return [
        {'floor': f, 'room': room, 'name': name, 'qty': e['qty'],
         'note': '; '.join(e['notes']), 'flagged': e['flagged']}
        for (f, room, name), e in merged.items()
    ]


def _tracking(name, categories):
    if name in categories:
        return categories[name].tracking
    return AssetCategory(name=name).get_tracking()


def run_import(actor, rows, branch_name='LP KTM1', company='LP', dry_run=True):
    lines = _normalise(rows)
    result = {
        'rooms': OrderedDict(), 'floors': OrderedDict(), 'total': 0,
        'created': 0, 'flagged': 0, 'skipped': 0,
    }
    for ln in lines:
        result['rooms'][ln['room']] = result['rooms'].get(ln['room'], 0) + ln['qty']
        result['floors'][ln['floor']] = result['floors'].get(ln['floor'], 0) + ln['qty']
        result['total'] += ln['qty']
        result['flagged'] += int(ln['flagged'])

    with transaction.atomic():
        branch = Branch.objects.filter(name=branch_name, company=company).first()
        categories = {c.name: c for c in AssetCategory.objects.filter(name__in={ln['name'] for ln in lines})}
        if not dry_run:
            for extra in EXTRA_BRANCHES:
                Branch.objects.get_or_create(name=extra, company=company)
            branch, _ = Branch.objects.get_or_create(name=branch_name, company=company)
            floors = {
                name: Floor.objects.get_or_create(branch=branch, name=name, defaults={'level': level})[0]
                for name, level in FLOOR_LEVELS.items()
            }
        rooms = {}
        for ln in lines:
            room = rooms.get(ln['room'])
            if room is None and branch is not None:
                room = Location.objects.filter(name=ln['room'], company=company, branch=branch).first()
            if room is None and not dry_run:
                room = Location.objects.create(
                    name=ln['room'], company=company, branch=branch, floor=floors[ln['floor']],
                )
            if room is not None:
                rooms[ln['room']] = room

            tracking = _tracking(ln['name'], categories)
            existing = 0
            if room is not None:
                existing = Asset.objects.filter(
                    assigned_location=room, name=ln['name'], company=company, branch=branch,
                ).count()
            if tracking == 'UNIT':
                to_create = max(ln['qty'] - existing, 0)
                records = [1] * to_create
            else:
                records = [] if existing else [ln['qty']]
            if not records:
                result['skipped'] += 1
                continue
            result['created'] += len(records)
            if dry_run:
                continue

            category = categories.get(ln['name'])
            if category is None:
                category = categories[ln['name']] = AssetCategory.objects.get_or_create(name=ln['name'])[0]
            data = {
                'name': ln['name'], 'company': company, 'branch': branch, 'category': category,
                'assigned_location': room,
                'status': 'NEEDS_VERIFICATION' if ln['flagged'] else 'IN_USE',
            }
            if ln['flagged']:
                data['verify_note'] = ln['note']
            elif ln['note']:
                data['notes'] = ln['note']
            for quantity in records:
                create_asset(actor, log_action='IMPORTED', quantity=quantity, **data)
    return result
