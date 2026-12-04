"""Stock and move services for assets.

Every public function runs in its own transaction, locks the asset rows it
changes with select_for_update(), and writes exactly one AssetLog row via _log().
"""
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q

from hr.models import Asset, AssetLog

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


def update_asset(actor, asset, **changes):
    with transaction.atomic():
        locked = Asset.objects.select_for_update().get(pk=asset.pk)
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
    if quantity is not None and (isinstance(quantity, bool) or not isinstance(quantity, int)):
        raise AssetError('Quantity must be a whole number.', 400)

    with transaction.atomic():
        probe = Asset.objects.get(pk=asset.pk)
        merge_q = Q(
            name=probe.name, category_id=probe.category_id, company=probe.company,
            assigned_location=to_location, assigned_to__isnull=True, status='IN_USE',
        )
        # Lock the source and any merge-target line together, in pk order.
        rows = list(
            Asset.objects.select_for_update()
            .filter(Q(pk=probe.pk) | (merge_q if _is_bulk(probe) else Q(pk__in=[])))
            .order_by('pk')
        )
        src = next(r for r in rows if r.pk == probe.pk)
        target = next((r for r in rows if r.pk != src.pk), None)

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


def delete_location_guard(location):
    if Asset.objects.filter(assigned_location=location).exists():
        raise AssetError('This space still holds assets; move or remove them first.', 409)
