"""Handover case workflow. Every state change runs atomically with the case row locked."""
from django.db import IntegrityError, transaction
from django.utils import timezone

from hr.asset_handover_services import (
    _lock_rooms_and_asset, assign_to_holder, cancel_pending_for_asset, resolve_fallback,
)
from hr.asset_services import AssetError, _is_bulk, retire_asset
from hr.models import Asset

from .models import OPEN_CASE_STATUSES, HandoverAuditLog, HandoverCase, HandoverCaseItem, HandoverItem
from .permissions import all_companies, can_signoff

ROTATION_TYPES = ('LOGIN', 'MAILBOX')


class HandoverError(Exception):
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _audit(actor, action, case, item=None):
    HandoverAuditLog.objects.create(user=actor, action=action, case=case, item=item)


def _lock(case):
    return HandoverCase.objects.select_for_update().get(pk=case.pk)


def _require_status(case, *statuses):
    if case.status not in statuses:
        raise HandoverError(f'Case is {case.status}; this needs {" or ".join(statuses)}.', 409)


def _check_person(actor, leaver, person, label):
    """A successor or new holder must be active, not the leaver, and in the leaver's company."""
    if person.pk == leaver.pk:
        raise HandoverError(f'The leaver cannot be the {label}.')
    if not person.is_active:
        raise HandoverError(f'The {label} is not an active user.')
    if person.company != leaver.company and not all_companies(actor):
        raise HandoverError(f'The {label} must be in the same company as the leaver.')


def _add_row(case, item):
    return HandoverCaseItem.objects.create(
        case=case, item=item, title_snapshot=item.title, type_snapshot=item.item_type,
    )


def row_needs_rotation(row, action=None):
    """The one rotation rule: a REASSIGN row of a LOGIN/MAILBOX item, or of any item linked to a vault credential.

    These are exactly the rows whose vault ownership moves at close. Pass action='REASSIGN' to ask whether the
    row would need rotation if reassigned.
    """
    if (action or row.action) != 'REASSIGN':
        return False
    item = row.item
    return row.type_snapshot in ROTATION_TYPES or item.item_type in ROTATION_TYPES or item.credential_id is not None


def _rotation_missing(rows):
    return any(row_needs_rotation(row) and not row.rotation_confirmed for row in rows)


def open_case(actor, leaver, successor=None, last_working_day=None, reason='', notes='',
              deactivate_leaver_on_close=False):
    if not all_companies(actor) and leaver.company != actor.company:
        raise HandoverError('Not found.', 404)
    if successor is not None:
        _check_person(actor, leaver, successor, 'successor')
    try:
        with transaction.atomic():
            leaver = type(leaver).objects.select_for_update().get(pk=leaver.pk)
            if HandoverCase.objects.filter(leaver=leaver, status__in=OPEN_CASE_STATUSES).exists():
                raise HandoverError('This leaver already has an open handover case.', 409)
            case = HandoverCase.objects.create(
                company=leaver.company, leaver=leaver, successor=successor, last_working_day=last_working_day,
                reason=reason, notes=notes, deactivate_leaver_on_close=deactivate_leaver_on_close,
                status='IN_PROGRESS', opened_by=actor,
            )
            for item in HandoverItem.objects.filter(holder=leaver, status='ACTIVE').order_by('id'):
                _add_row(case, item)
            _audit(actor, 'OPEN', case)
    except IntegrityError:  # one_open_case_per_leaver lost a race
        raise HandoverError('This leaver already has an open handover case.', 409)
    return case


def set_successor(actor, case, successor):
    with transaction.atomic():
        case = _lock(case)
        _require_status(case, 'IN_PROGRESS')
        _check_person(actor, case.leaver, successor, 'successor')
        case.successor = successor
        case.save(update_fields=['successor'])
    return case


def add_item_to_case(actor, case, item_data):
    """Create a register item held by the leaver (item_data is validated serializer data) and its row."""
    with transaction.atomic():
        case = _lock(case)
        _require_status(case, 'IN_PROGRESS')
        item_data = {
            **item_data, 'holder': case.leaver, 'company': case.leaver.company, 'status': 'ACTIVE', 'created_by': actor,
        }
        item = HandoverItem.objects.create(**item_data)
        row = _add_row(case, item)
    return row


def resolve_row(actor, row, action, new_holder=None, note='', rotation_confirmed=None):
    if action not in ('REASSIGN', 'RETIRE'):
        raise HandoverError('Action must be REASSIGN or RETIRE.')
    with transaction.atomic():
        case = _lock(row.case)
        _require_status(case, 'IN_PROGRESS')
        row = case.rows.select_related('item').get(pk=row.pk)
        if action == 'REASSIGN':
            new_holder = new_holder or case.successor
            if new_holder is None:
                if row.item.asset_id is None:  # asset rows fall back to the Space Manager or pool at close
                    raise HandoverError('Choose a new holder or set the case successor first.')
            else:
                _check_person(actor, case.leaver, new_holder, 'new holder')
        else:
            new_holder = None
        row.action = action
        row.new_holder = new_holder
        row.note = note
        if rotation_confirmed is not None:
            row.rotation_confirmed = rotation_confirmed
        row.resolved_by = actor
        row.resolved_at = timezone.now()
        row.save()
        if action == 'REASSIGN':
            _audit(actor, 'REASSIGN', case, row.item)
    return row


def request_signoff(actor, case):
    with transaction.atomic():
        case = _lock(case)
        _require_status(case, 'IN_PROGRESS')
        if case.successor_id is None and case.rows.filter(action='REASSIGN', item__asset__isnull=True).exists():
            raise HandoverError('Choose a successor before requesting sign-off.')
        if case.rows.filter(action='PENDING').exists():
            raise HandoverError('Every checklist row must be reassigned or retired first.')
        if _rotation_missing(case.rows.select_related('item')):
            raise HandoverError(
                'Confirm the password rotation on every reassigned login, mailbox or vault-linked item first.',
            )
        case.status = 'AWAITING_SIGNOFF'
        case.save(update_fields=['status'])
    return case


def sign_off(actor, case):
    with transaction.atomic():
        case = _lock(case)
        # The leaver never signs off their own handover, whatever permissions they hold.
        if actor.pk == case.leaver_id or not (actor.pk == case.successor_id or can_signoff(actor)):
            raise HandoverError('Not allowed.', 403)
        _require_status(case, 'AWAITING_SIGNOFF')
        if case.signed_off_at is not None:
            raise HandoverError('Case is already signed off.', 409)
        case.signed_off_by = actor
        case.signed_off_at = timezone.now()
        case.save(update_fields=['signed_off_by', 'signed_off_at'])
        _audit(actor, 'SIGNOFF', case)
    return case


def _move_asset(actor, case, row):
    """Move the register item's linked asset through the asset services, inside the close transaction.

    Returns the person now holding the asset (None when retired or pooled). An AssetError rolls the
    whole close back as a 409.
    """
    asset_id = row.item.asset_id
    reason = f'Handover case #{case.pk}'
    try:
        asset = Asset.objects.select_related('category').filter(pk=asset_id).first()
        if asset is None:
            return None
        _rooms, locked = _lock_rooms_and_asset(asset)
        if locked.status == 'RETIRED':  # already done elsewhere: nothing to move, bookkeeping still applies
            return None
        if locked.assigned_to_id is not None and locked.assigned_to_id != case.leaver_id:
            raise HandoverError(
                f'Asset {locked.name} is now held by someone else; reload the case and re-resolve the row.', 409,
            )
        if row.action == 'RETIRE':
            retire_asset(actor, asset, reason, case=case)
            return None
        if row.new_holder is not None and not _is_bulk(asset):
            holder = assign_to_holder(actor, asset, row.new_holder, reason=reason, case=case).assigned_to
            cancel_pending_for_asset(asset_id, 'asset reassigned by exit handover')
            return holder
        locked, _outcome = resolve_fallback(actor, asset, reason, case=case, exclude_user=case.leaver)
        cancel_pending_for_asset(asset_id, 'asset reassigned by exit handover')
        return locked.assigned_to
    except AssetError as exc:
        raise HandoverError(exc.message, 409)


def close_case(actor, case, confirm_deactivate=False):
    """Apply the checklist to the register. Returns (case, leaver_deactivated)."""
    with transaction.atomic():
        case = _lock(case)
        _require_status(case, 'AWAITING_SIGNOFF')
        if case.signed_off_at is None:
            raise HandoverError('Case must be signed off before it can close.', 409)

        rows = list(case.rows.select_related('new_holder'))
        # Lock the register rows too and check them under the lock: the register may have changed meanwhile.
        items = HandoverItem.objects.select_for_update(of=('self',)).select_related('credential').in_bulk(
            [row.item_id for row in rows],
        )
        for row in rows:
            row.item = items[row.item_id]
        if any(row.action == 'PENDING' for row in rows) or _rotation_missing(rows):
            raise HandoverError('Case has unresolved rows or unconfirmed rotations.', 409)
        if any(row.item.holder_id != case.leaver_id or row.item.status != 'ACTIVE' for row in rows):
            raise HandoverError('An item changed during the handover; reload the case.', 409)
        if (case.successor is not None and not case.successor.is_active) or any(
            row.new_holder is not None and not row.new_holder.is_active for row in rows
        ):
            raise HandoverError('The successor or a new holder is no longer active.', 409)

        for row in rows:
            item = row.item
            moved_to = _move_asset(actor, case, row) if item.asset_id is not None else None
            if row.action == 'REASSIGN':
                new_holder = row.new_holder or moved_to
                if new_holder is not None:
                    item.holder = new_holder
                    item.company = new_holder.company
                item.status = 'TRANSFERRED'
                if item.credential is not None and new_holder is not None:
                    item.credential.shared_users.add(new_holder)
                    item.credential.created_by = new_holder
                    item.credential.save(update_fields=['created_by'])
            else:
                item.status = 'RETIRED'
            item.save(update_fields=['holder', 'company', 'status', 'updated_at'])

        leaver = case.leaver
        deactivate = (
            case.deactivate_leaver_on_close and confirm_deactivate
            and not leaver.is_superuser and leaver.pk != actor.pk
        )
        if deactivate:
            leaver.is_active = False
            leaver.save(update_fields=['is_active'])
        case.status = 'CLOSED'
        case.closed_at = timezone.now()
        case.save(update_fields=['status', 'closed_at'])
        _audit(actor, 'CLOSE', case)
    return case, deactivate


def cancel_case(actor, case):
    with transaction.atomic():
        case = _lock(case)
        _require_status(case, *OPEN_CASE_STATUSES)
        case.status = 'CANCELLED'
        case.save(update_fields=['status'])
        _audit(actor, 'CANCEL', case)
    return case
