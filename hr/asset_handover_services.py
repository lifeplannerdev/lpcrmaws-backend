"""Asset handover workflow: named handovers, Space Manager / pool fallback, expiry.

Locking convention (same as asset_services): Location rows first (pk order), then the
asset. Every public function is atomic and writes one AssetLog row per asset change.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone

from accounts.permissions import has_dynamic_permission
from hr.asset_services import AssetError, _is_bulk, _log, move_asset
from hr.models import Asset, AssetHandover, Location

HANDOVER_PERMISSION = 'assets:handover'
logger = logging.getLogger(__name__)
_REASON_CODES = {code for code, _ in AssetHandover.REASON_CHOICES}


def _lock_asset(asset):
    locked = (
        Asset.objects.select_for_update(of=('self',)).select_related('category')
        .filter(pk=asset.pk).first()
    )
    if locked is None:
        raise AssetError('Asset not found.', 404)
    return locked


def _lock_rooms_and_asset(asset, extra_room_ids=()):
    """Global lock order: Location rows (ascending pk) -> Asset. (Handover rows come last.)

    The unlocked read only tells us which room rows to lock. Returns (rooms_by_pk, asset).
    """
    seen = Asset.objects.filter(pk=asset.pk).values_list('assigned_location_id', flat=True).first()
    ids = {i for i in (seen, *extra_room_ids) if i}
    rooms = {r.pk: r for r in list(
        Location.objects.select_for_update().filter(pk__in=ids).order_by('pk'))}
    locked = _lock_asset(asset)
    if locked.assigned_location_id != seen:
        raise AssetError('Asset was moved by someone else; reload and retry.', 409)
    return rooms, locked


def _lock_room_and_asset(asset):
    rooms, locked = _lock_rooms_and_asset(asset)
    return rooms.get(locked.assigned_location_id), locked


def _lock_handover_chain(handover):
    """Room -> Asset -> Handover. Returns (asset, handover); handover must still be PENDING."""
    asset_id = AssetHandover.objects.filter(pk=handover.pk).values_list('asset_id', flat=True).first()
    if asset_id is None:
        raise AssetError('Handover not found.', 404)
    _room, asset = _lock_room_and_asset(Asset(pk=asset_id))
    locked = AssetHandover.objects.select_for_update().filter(pk=handover.pk).first()
    if locked is None:
        raise AssetError('Handover not found.', 404)
    if locked.status != 'PENDING':
        raise AssetError('Handover is no longer pending.', 409)
    return asset, locked


def _is_stale(asset, ho):
    return (asset.assigned_to_id != ho.from_holder_id
            or asset.assigned_location_id != ho.from_location_id)


def _check_recipient(user, asset):
    if user is None or not user.is_active:
        raise AssetError('Recipient must be an active user.', 400)
    if getattr(user, 'company', None) != asset.company:
        raise AssetError('Recipient belongs to a different company.', 400)


def assign_to_holder(actor, asset, holder, reason='', case=None, handover=None, note=''):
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
             from_location=locked.assigned_location, reason=reason, case=case,
             handover=handover, note=note)
    return locked


def return_to_pool(actor, asset, reason, case=None, handover=None, note=''):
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
             reason=reason, case=case, handover=handover, note=note)
    return locked


def resolve_fallback(actor, asset, reason, case=None, handover=None, note='', exclude_user=None):
    """Named person is handled by callers; here: room's Space Manager, else pool.

    A Space Manager equal to exclude_user (e.g. the leaver) counts as unavailable.
    """
    with transaction.atomic():
        room, locked = _lock_room_and_asset(asset)
        manager = room.assigned_to if room is not None else None
        if (manager is not None and manager.is_active and manager.company == locked.company
                and (exclude_user is None or manager.pk != exclude_user.pk)):
            if _is_bulk(locked):
                if locked.status == 'RETIRED':
                    raise AssetError('Retired assets cannot be reassigned.', 400)
                _log(actor, locked, 'ASSIGNED', from_location=room, reason=reason, case=case,
                     handover=handover,
                     note=note or f'Stays in {room.name} under Space Manager {manager}')
                return locked, 'SPACE_MANAGER'
            return assign_to_holder(actor, locked, manager, reason=reason, case=case,
                                    handover=handover, note=note), 'SPACE_MANAGER'
        return return_to_pool(actor, locked, reason, case=case, handover=handover,
                              note=note), 'POOL'


def _can_act_on(actor, handover):
    return actor is not None and (
        actor.pk == handover.to_holder_id or has_dynamic_permission(actor, HANDOVER_PERMISSION)
    )


def start_handover(actor, asset, quantity, to_holder=None, to_location=None, reason='',
                   no_recipient_reason='', case=None):
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise AssetError('Quantity must be a whole number, 1 or more.', 400)
    if to_holder is not None and to_location is not None:
        raise AssetError('Give either a recipient or a room, not both.', 400)
    if to_holder is None and to_location is None:
        if no_recipient_reason not in _REASON_CODES:
            raise AssetError('A reason is required when there is no recipient.', 400)
    with transaction.atomic():
        extra = (to_location.pk,) if to_location is not None else ()
        rooms, locked = _lock_rooms_and_asset(asset, extra)
        bulk = _is_bulk(locked)
        if quantity > locked.quantity or (not bulk and quantity != 1):
            raise AssetError(f'Quantity must be between 1 and {locked.quantity}.', 400)
        if to_holder is None and to_location is None and bulk and quantity != locked.quantity:
            raise AssetError(
                'Bulk items go to the pool or Space Manager as a whole line; '
                'use a room move for part of a line.', 400)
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
                to_holder=to_holder, status='PENDING',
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


def accept_handover(actor, handover):
    """Do not wrap in an outer atomic: a stale accept commits CANCELLED, then raises 409."""
    stale = False
    with transaction.atomic():
        asset, locked = _lock_handover_chain(handover)
        if not _can_act_on(actor, locked):
            raise AssetError('Only the recipient can accept this handover.', 403)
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
    """Do not wrap in an outer atomic: a stale reject commits CANCELLED, then raises 409.

    The rejection note goes only to the AssetLog row; the initiator's text is kept.
    """
    stale = False
    with transaction.atomic():
        asset, locked = _lock_handover_chain(handover)
        if not _can_act_on(actor, locked):
            raise AssetError('Only the recipient can reject this handover.', 403)
        if _is_stale(asset, locked):
            locked.status = 'CANCELLED'
            locked.save()
            stale = True
        else:
            locked.status = 'REJECTED'
            _asset, outcome = resolve_fallback(
                actor, asset, 'Handover rejected', case=locked.case, handover=locked,
                note=(f'Rejected: {note}' if note else ''),
            )
            locked.fallback = outcome
            locked.save()
    if stale:
        raise AssetError('Asset has changed since the handover started; handover cancelled.', 409)
    return locked


def cancel_handover(actor, handover):
    with transaction.atomic():
        asset, locked = _lock_handover_chain(handover)
        if actor is None or not (
            actor.pk == locked.initiated_by_id or has_dynamic_permission(actor, HANDOVER_PERMISSION)
        ):
            raise AssetError('Only the initiator can cancel this handover.', 403)
        locked.status = 'CANCELLED'
        locked.save()
    return locked


def _cancel_with_note(pk, why):
    with transaction.atomic():
        ho = AssetHandover.objects.select_for_update().filter(pk=pk, status='PENDING').first()
        if ho is not None:
            ho.status = 'CANCELLED'
            ho.no_recipient_note = f'{ho.no_recipient_note} [cancelled: {why}]'.strip()
            ho.save()


def expire_pending(now=None):
    """Expire overdue handovers; one bad item never blocks the rest. Returns EXPIRED count."""
    now = now or timezone.now()
    ids = list(
        AssetHandover.objects.filter(status='PENDING', expires_at__lte=now).values_list('pk', flat=True)
    )
    expired = 0
    for pk in ids:
        try:
            with transaction.atomic():
                if _expire_one(pk):
                    expired += 1
        except AssetError as exc:
            logger.warning('Handover %s not expired: %s', pk, exc.message)
            if exc.status_code == 400:
                _safe_cancel(pk, exc.message)
        except DatabaseError:
            logger.warning('Handover %s not expired: database error', pk, exc_info=True)
    return expired


def _safe_cancel(pk, why):
    try:
        _cancel_with_note(pk, why)
    except DatabaseError:
        logger.warning('Handover %s could not be cancelled', pk, exc_info=True)


def _expire_one(pk):
    ho0 = AssetHandover.objects.filter(pk=pk, status='PENDING').first()
    if ho0 is None:
        return False
    if ho0.asset_id is None:
        ho0.status = 'CANCELLED'
        ho0.no_recipient_note = f'{ho0.no_recipient_note} [cancelled: asset deleted]'.strip()
        ho0.save()
        return False
    asset, ho = _lock_handover_chain(ho0)
    if asset.status == 'RETIRED':
        ho.status = 'CANCELLED'
        ho.no_recipient_note = f'{ho.no_recipient_note} [cancelled: asset retired]'.strip()
        ho.save()
        return False
    if _is_stale(asset, ho):
        ho.status = 'CANCELLED'
        ho.save()
        return False
    ho.status = 'EXPIRED'
    _asset, outcome = resolve_fallback(None, asset, 'Handover expired', case=ho.case, handover=ho)
    ho.fallback = outcome
    ho.save()
    return True


def cancel_pending_for_asset(asset_id, why):
    """Cancel every PENDING handover of an asset. Call after the room and asset rows are locked."""
    count = 0
    for ho in AssetHandover.objects.select_for_update().filter(asset_id=asset_id, status='PENDING'):
        ho.status = 'CANCELLED'
        ho.no_recipient_note = f'{ho.no_recipient_note} [cancelled: {why}]'.strip()
        ho.save()
        count += 1
    return count


def release_assets_of_user(actor, user, reason, case=None):
    """A person left: every asset they hold goes to its room's Space Manager, else the pool.

    Pending handovers to or from the user are cancelled first. Each asset is isolated: one that
    fails is logged and skipped. Returns the number of assets released. Not atomic as a whole on
    purpose, so each per-asset commit (including stale-guard cancellations) stands on its own.
    """
    pending = AssetHandover.objects.filter(status='PENDING').filter(
        Q(to_holder=user) | Q(from_holder=user)).values_list('pk', flat=True)
    for pk in list(pending):
        try:
            _cancel_with_note(pk, f'{user} left')
        except DatabaseError:
            logger.warning('Handover %s could not be cancelled', pk, exc_info=True)
    released = 0
    for asset in list(Asset.objects.filter(assigned_to=user).order_by('pk')):
        try:
            resolve_fallback(actor, asset, reason, case=case, exclude_user=user)
            released += 1
        except AssetError as exc:
            logger.warning('Asset %s not released from user %s: %s', asset.pk, user.pk, exc.message)
        except DatabaseError:
            logger.warning('Asset %s not released from user %s: database error', asset.pk, user.pk,
                           exc_info=True)
    return released
