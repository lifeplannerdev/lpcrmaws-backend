"""Asset handover workflow: named handovers, Space Manager / pool fallback, expiry.

Locking convention (same as asset_services): Location rows first (pk order), then the
asset. Every public function is atomic and writes one AssetLog row per asset change.
"""
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.permissions import has_dynamic_permission
from hr.asset_services import AssetError, _is_bulk, _log, move_asset
from hr.models import Asset, AssetHandover, Location

HANDOVER_PERMISSION = 'assets:handover'
_REASON_CODES = {code for code, _ in AssetHandover.REASON_CHOICES}


def _lock_asset(asset):
    locked = (
        Asset.objects.select_for_update(of=('self',)).select_related('category')
        .filter(pk=asset.pk).first()
    )
    if locked is None:
        raise AssetError('Asset not found.', 404)
    return locked


def _lock_room_and_asset(asset):
    """Lock the asset's current room (if any) then the asset. Returns (room, asset)."""
    seen = Asset.objects.filter(pk=asset.pk).values_list('assigned_location_id', flat=True).first()
    room = Location.objects.select_for_update().filter(pk=seen).first() if seen else None
    locked = _lock_asset(asset)
    if locked.assigned_location_id != seen:
        raise AssetError('Asset was moved by someone else; reload and retry.', 409)
    return room, locked


def _check_recipient(user, asset):
    if user is None or not user.is_active:
        raise AssetError('Recipient must be an active user.', 400)
    if getattr(user, 'company', None) != asset.company:
        raise AssetError('Recipient belongs to a different company.', 400)


def assign_to_holder(actor, asset, holder, reason='', case=None, handover=None):
    """Hand a UNIT asset to a person. BULK lines can never be held by a person."""
    with transaction.atomic():
        locked = _lock_asset(asset)
        if _is_bulk(locked):
            raise AssetError('Bulk-tracked assets cannot be held by a person.', 400)
        if locked.status == 'RETIRED':
            raise AssetError('Retired assets cannot be assigned.', 400)
        _check_recipient(holder, locked)
        previous = locked.assigned_to
        locked.assigned_to = holder
        locked.status = 'IN_USE'
        locked.save()
        _log(actor, locked, 'ASSIGNED', from_holder=previous, to_holder=holder,
             from_location=locked.assigned_location, reason=reason, case=case, handover=handover)
    return locked


def return_to_pool(actor, asset, reason, case=None, handover=None):
    """Clear holder and room; the asset becomes IN_POOL (branch is kept)."""
    with transaction.atomic():
        _room, locked = _lock_room_and_asset(asset)
        if locked.status == 'RETIRED':
            raise AssetError('Retired assets cannot be pooled.', 400)
        previous_holder = locked.assigned_to
        previous_room = locked.assigned_location
        locked.assigned_to = None
        locked.assigned_location = None
        locked.status = 'IN_POOL'
        locked.save()
        _log(actor, locked, 'POOLED', from_holder=previous_holder, from_location=previous_room,
             reason=reason, case=case, handover=handover)
    return locked


def resolve_fallback(actor, asset, reason, case=None, handover=None):
    """Named person is handled by callers; here: room's Space Manager, else pool."""
    with transaction.atomic():
        room, locked = _lock_room_and_asset(asset)
        manager = room.assigned_to if room is not None else None
        if manager is not None and manager.is_active and manager.company == locked.company:
            if _is_bulk(locked):
                _log(actor, locked, 'ASSIGNED', to_holder=manager, from_location=room,
                     reason=reason, case=case, handover=handover,
                     note=f'Left in {room.name} under Space Manager {manager}')
                return locked, 'SPACE_MANAGER'
            return assign_to_holder(actor, locked, manager, reason=reason, case=case,
                                    handover=handover), 'SPACE_MANAGER'
        return return_to_pool(actor, locked, reason, case=case, handover=handover), 'POOL'


def _can_act_on(actor, handover):
    return actor is not None and (
        actor.pk == handover.to_holder_id or has_dynamic_permission(actor, HANDOVER_PERMISSION)
    )


def start_handover(actor, asset, quantity, to_holder=None, to_location=None, reason='',
                   no_recipient_reason='', case=None):
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise AssetError('Quantity must be a whole number, 1 or more.', 400)
    if to_holder is None and to_location is None:
        if no_recipient_reason not in _REASON_CODES:
            raise AssetError('A reason is required when there is no recipient.', 400)
    with transaction.atomic():
        room, locked = _lock_room_and_asset(asset)
        bulk = _is_bulk(locked)
        if quantity > locked.quantity or (not bulk and quantity != 1):
            raise AssetError(f'Quantity must be between 1 and {locked.quantity}.', 400)
        if AssetHandover.objects.select_for_update().filter(asset=locked, status='PENDING').exists():
            raise AssetError('This asset already has a pending handover.', 409)
        common = dict(
            asset=locked, company=locked.company, quantity=quantity,
            from_holder=locked.assigned_to, from_location=locked.assigned_location,
            initiated_by=actor, case=case,
        )
        if to_holder is not None:
            if bulk:
                raise AssetError('Bulk assets cannot be handed to a person; use a room.', 400)
            _check_recipient(to_holder, locked)
            if locked.assigned_to_id == to_holder.pk:
                raise AssetError('Recipient already holds this asset.', 400)
            days = getattr(settings, 'ASSET_HANDOVER_EXPIRY_DAYS', 3)
            return AssetHandover.objects.create(
                to_holder=to_holder, to_location=to_location, status='PENDING',
                expires_at=timezone.now() + timedelta(days=days),
                no_recipient_note=reason or '', **common,
            )
        if to_location is not None:
            handover = AssetHandover.objects.create(
                to_location=to_location, status='COMPLETED', fallback='NONE',
                no_recipient_note=reason or '', **common,
            )
            move_asset(actor, locked, to_location, quantity=quantity, reason=reason)
            return handover
        handover = AssetHandover.objects.create(
            status='COMPLETED', no_recipient_reason=no_recipient_reason,
            no_recipient_note=reason or '', **common,
        )
        _asset, outcome = resolve_fallback(
            actor, locked, reason or handover.get_no_recipient_reason_display(),
            case=case, handover=handover,
        )
        handover.fallback = outcome
        handover.save()
        return handover


def _lock_handover(handover):
    locked = AssetHandover.objects.select_for_update().filter(pk=handover.pk).first()
    if locked is None:
        raise AssetError('Handover not found.', 404)
    if locked.status != 'PENDING':
        raise AssetError('Handover is no longer pending.', 409)
    return locked


def accept_handover(actor, handover):
    stale = False
    with transaction.atomic():
        locked = _lock_handover(handover)
        if not _can_act_on(actor, locked):
            raise AssetError('Only the recipient can accept this handover.', 403)
        asset = _lock_asset(locked.asset)
        if asset.assigned_to_id != locked.from_holder_id:
            locked.status = 'CANCELLED'
            locked.save()
            stale = True
        else:
            assign_to_holder(actor, asset, locked.to_holder, reason='Handover accepted',
                             case=locked.case, handover=locked)
            locked.status = 'COMPLETED'
            locked.accepted_by = actor
            locked.save()
    if stale:
        raise AssetError('Asset is no longer held by the original holder; handover cancelled.', 409)
    return locked


def reject_handover(actor, handover, note=''):
    with transaction.atomic():
        locked = _lock_handover(handover)
        if not _can_act_on(actor, locked):
            raise AssetError('Only the recipient can reject this handover.', 403)
        locked.status = 'REJECTED'
        if note:
            locked.no_recipient_note = note
        _asset, outcome = resolve_fallback(
            actor, locked.asset, 'Handover rejected', case=locked.case, handover=locked,
        )
        locked.fallback = outcome
        locked.save()
    return locked


def cancel_handover(actor, handover):
    with transaction.atomic():
        locked = _lock_handover(handover)
        if actor is None or not (
            actor.pk == locked.initiated_by_id or has_dynamic_permission(actor, HANDOVER_PERMISSION)
        ):
            raise AssetError('Only the initiator can cancel this handover.', 403)
        locked.status = 'CANCELLED'
        locked.save()
    return locked


def expire_pending(now=None):
    now = now or timezone.now()
    ids = list(
        AssetHandover.objects.filter(status='PENDING', expires_at__lte=now).values_list('pk', flat=True)
    )
    expired = 0
    for pk in ids:
        with transaction.atomic():
            ho = AssetHandover.objects.select_for_update().filter(pk=pk, status='PENDING').first()
            if ho is None:
                continue
            asset = _lock_asset(ho.asset)
            if (asset.assigned_to_id != ho.from_holder_id
                    or asset.assigned_location_id != ho.from_location_id):
                ho.status = 'CANCELLED'
                ho.save()
                continue
            ho.status = 'EXPIRED'
            _asset, outcome = resolve_fallback(None, asset, 'Handover expired', case=ho.case, handover=ho)
            ho.fallback = outcome
            ho.save()
            expired += 1
    return expired
