"""Stock and move services for assets.

Every public function runs in its own transaction, locks the asset rows it
changes with select_for_update(), and writes exactly one AssetLog row via _log().
"""
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from hr.models import Asset, AssetHandover, AssetLog, Location

TAG_RETRIES = 3
_LOG_FIELDS = {
    'quantity', 'from_location', 'to_location', 'from_holder', 'to_holder',
    'reason', 'note', 'handover', 'case',
}


class AssetError(Exception):
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _label(asset):
    return f'{asset.name} [{asset.asset_tag}]' if asset.asset_tag else asset.name


def _log(actor, asset, action, **fields):
    unknown = set(fields) - _LOG_FIELDS
    if unknown:
        raise TypeError(f'Unknown AssetLog fields: {sorted(unknown)}')
    fields.setdefault('quantity', asset.quantity)
    if 'reason' in fields:
        fields['reason'] = (fields['reason'] or '')[:200]
    return AssetLog.objects.create(
        asset=asset,
        company=asset.company,
        asset_label=_label(asset)[:300],
        action=action,
        actor=actor,
        **fields,
    )


def _is_bulk(asset):
    return bool(asset.category_id and asset.category.tracking == 'BULK')


def _validation_message(exc):
    if hasattr(exc, 'message_dict'):
        return '; '.join(f'{k}: {" ".join(v)}' for k, v in exc.message_dict.items())
    return '; '.join(exc.messages)


def _is_tag_conflict(exc):
    text = str(exc)
    return 'asset_tag' in text or 'unique_asset_tag_per_company' in text


def _save_new_with_tag_retry(**data):
    """Create an Asset, retrying when the generated tag collides (not race-safe upstream)."""
    for _ in range(TAG_RETRIES):
        try:
            with transaction.atomic():
                asset = Asset(**data)
                asset.save()
            return asset
        except IntegrityError as exc:
            if not _is_tag_conflict(exc):
                raise
        except ValidationError as exc:
            raise AssetError(_validation_message(exc), 400)
    raise AssetError('Could not allocate a unique asset tag, please retry.', 409)


def create_asset(actor, log_action='CREATED', **data):
    with transaction.atomic():
        asset = _save_new_with_tag_retry(**data)
        _log(actor, asset, log_action)
    return asset


EDITABLE_FIELDS = (
    'name', 'serial_number', 'category', 'provider', 'primary_sim', 'secondary_sim',
    'purchase_date', 'notes', 'attachment', 'verify_note',
)


def _tracking(category):
    return category.tracking if category else 'UNIT'


def update_asset(actor, asset, **changes):
    """Edit descriptive fields only. Location, holder, quantity, status and company
    changes must go through move/adjust/handover services."""
    for field in changes:
        if field not in EDITABLE_FIELDS:
            raise AssetError(f'Field "{field}" cannot be edited here.', 400)
    with transaction.atomic():
        locked = Asset.objects.select_for_update(of=('self',)).select_related('category').filter(pk=asset.pk).first()
        if locked is None:
            raise AssetError('Asset not found.', 404)
        if 'category' in changes and changes['category'] != locked.category:
            new_cat = changes['category']
            if _tracking(new_cat) != _tracking(locked.category):
                raise AssetError('Category change would switch UNIT/BULK tracking.', 400)
            if _tracking(new_cat) == 'UNIT' and locked.quantity != 1:
                raise AssetError('A unit-tracked asset must have quantity 1.', 400)
        changed = []
        for field, value in changes.items():
            if getattr(locked, field) != value:
                setattr(locked, field, value)
                changed.append(field)
        try:
            locked.save()
        except ValidationError as exc:
            raise AssetError(_validation_message(exc), 400)
        _log(actor, locked, 'EDITED', note=('Changed: ' + ', '.join(changed)) if changed else 'No field changes')
    return locked


def delete_asset(actor, asset):
    with transaction.atomic():
        locked = Asset.objects.select_for_update().get(pk=asset.pk)
        _log(actor, locked, 'DELETED')
        locked.delete()


def adjust_quantity(actor, asset, new_quantity, reason):
    if isinstance(new_quantity, bool) or not isinstance(new_quantity, int) or new_quantity < 0:
        raise AssetError('Quantity must be a whole number, 0 or more.', 400)
    if not (reason or '').strip():
        raise AssetError('A reason is required to change the quantity.', 400)
    with transaction.atomic():
        locked = Asset.objects.select_for_update().get(pk=asset.pk)
        if not _is_bulk(locked):
            raise AssetError('Only bulk-tracked assets have an adjustable quantity.', 400)
        old = locked.quantity
        locked.quantity = new_quantity
        locked.save()
        _log(
            actor, locked, 'QTY_CHANGED',
            quantity=new_quantity, reason=reason.strip(),
            note=f'Quantity {old} -> {new_quantity} (delta {new_quantity - old:+d})',
        )
    return locked


def move_asset(actor, asset, to_location, quantity=None, reason=''):
    """Move an asset (or part of a BULK line) into a room.

    BULK lines merge into an existing line with the same name, category, company and
    target room, but only if that line is IN_USE and not held by a person; a
    NEEDS_VERIFICATION source never merges (merging would silently clear its
    verification flag or a holder). Otherwise it splits or relocates the line.
    """
    if quantity is not None and (isinstance(quantity, bool) or not isinstance(quantity, int)):
        raise AssetError('Quantity must be a whole number.', 400)

    with transaction.atomic():
        # Lock source room and target room in pk order so opposite moves cannot
        # cross-deadlock. The unlocked read only tells us which room row to lock.
        seen_room_id = (
            Asset.objects.filter(pk=asset.pk).values_list('assigned_location_id', flat=True).first()
        )
        room_ids = {to_location.pk}
        if seen_room_id:
            room_ids.add(seen_room_id)
        rooms = {r.pk: r for r in Location.objects.select_for_update().filter(pk__in=room_ids).order_by('pk')}
        if to_location.pk not in rooms:
            raise AssetError('Target room not found.', 404)
        to_location = rooms[to_location.pk]
        src = (
            Asset.objects.select_for_update(of=('self',)).select_related('category')
            .filter(pk=asset.pk).first()
        )
        if src is None:
            raise AssetError('Asset not found.', 404)
        if src.assigned_location_id != seen_room_id:
            raise AssetError('Asset was moved by someone else; reload and retry.', 409)
        target = None
        if _is_bulk(src):
            target = (
                Asset.objects.select_for_update()
                .filter(
                    name=src.name, category_id=src.category_id, company=src.company,
                    assigned_location=to_location, assigned_to__isnull=True, status='IN_USE',
                )
                .exclude(pk=src.pk)
                .order_by('pk')
                .first()
            )

        if src.status == 'RETIRED':
            raise AssetError('Retired assets cannot be moved.', 400)
        if to_location.company != src.company:
            raise AssetError('Target room belongs to a different company.', 400)
        if src.assigned_location_id == to_location.pk:
            raise AssetError('Asset is already in that room.', 400)

        bulk = _is_bulk(src)
        if bulk:
            qty = src.quantity if quantity is None else quantity
            if qty < 1 or qty > src.quantity:
                raise AssetError(f'Quantity must be between 1 and {src.quantity}.', 400)
        else:
            if quantity not in (None, 1):
                raise AssetError('Unit-tracked assets move whole.', 400)
            qty = src.quantity
            target = None

        new_status = 'NEEDS_VERIFICATION' if src.status == 'NEEDS_VERIFICATION' else 'IN_USE'
        if new_status != 'IN_USE':
            target = None  # a flagged line is never merged into a clean one
        from_location = src.assigned_location
        branch = to_location.branch

        if qty == src.quantity:
            if target is not None:
                target.quantity += qty
                target.save()
                result = target
                _log(actor, result, 'MOVED', quantity=qty, from_location=from_location,
                     to_location=to_location, reason=reason)
                src.delete()
            else:
                src.assigned_location = to_location
                src.branch = branch
                src.status = new_status
                src.save()
                result = src
                _log(actor, result, 'MOVED', quantity=qty, from_location=from_location,
                     to_location=to_location, reason=reason)
        else:
            src.quantity -= qty
            src.save()
            if target is not None:
                target.quantity += qty
                target.save()
                result = target
            else:
                result = _save_new_with_tag_retry(
                    name=src.name, serial_number=None, company=src.company,
                    category=src.category, assigned_location=to_location, branch=branch,
                    provider=src.provider, purchase_date=src.purchase_date, notes=src.notes,
                    quantity=qty, status=new_status, verify_note=src.verify_note,
                )
            _log(actor, result, 'MOVED', quantity=qty, from_location=from_location,
                 to_location=to_location, reason=reason)
    return result


def release_holder(actor, asset, reason=''):
    """Clear the person holding an asset while it stays in its room (logged as RETURNED)."""
    with transaction.atomic():
        seen_room_id = (
            Asset.objects.filter(pk=asset.pk).values_list('assigned_location_id', flat=True).first()
        )
        if seen_room_id:
            list(Location.objects.select_for_update().filter(pk=seen_room_id))
        locked = Asset.objects.select_for_update(of=('self',)).select_related('category').filter(pk=asset.pk).first()
        if locked is None:
            raise AssetError('Asset not found.', 404)
        if locked.assigned_location_id != seen_room_id:
            raise AssetError('Asset was moved by someone else; reload and retry.', 409)
        if locked.assigned_to_id is None:
            raise AssetError('Asset has no holder to clear.', 400)
        previous = locked.assigned_to
        locked.assigned_to = None
        locked.save()
        _log(actor, locked, 'RETURNED', from_holder=previous, from_location=locked.assigned_location,
             reason=reason)
    return locked


def retire_asset(actor, asset, reason, case=None):
    """Retire an asset: clear the holder, keep the room, cancel pending handovers, log RETIRED once.

    Lock order: Location row -> Asset -> pending handovers.
    """
    with transaction.atomic():
        seen_room_id = (
            Asset.objects.filter(pk=asset.pk).values_list('assigned_location_id', flat=True).first()
        )
        if seen_room_id:
            list(Location.objects.select_for_update().filter(pk=seen_room_id))
        locked = Asset.objects.select_for_update(of=('self',)).select_related('category').filter(pk=asset.pk).first()
        if locked is None:
            raise AssetError('Asset not found.', 404)
        if locked.assigned_location_id != seen_room_id:
            raise AssetError('Asset was moved by someone else; reload and retry.', 409)
        if locked.status == 'RETIRED':
            raise AssetError('Asset is already retired.', 400)
        for handover in AssetHandover.objects.select_for_update().filter(asset=locked, status='PENDING'):
            handover.status = 'CANCELLED'
            handover.no_recipient_note = f'{handover.no_recipient_note} [cancelled: asset retired]'.strip()
            handover.save()
        previous = locked.assigned_to
        locked.assigned_to = None
        locked.status = 'RETIRED'
        locked.save()
        _log(actor, locked, 'RETIRED', from_holder=previous, from_location=locked.assigned_location,
             reason=reason, case=case)
    return locked


def delete_location_guard(location):
    if Asset.objects.filter(assigned_location=location).exists():
        raise AssetError('This space still holds assets; move or remove them first.', 409)
