from math import isfinite
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError

from .exceptions import MissingDependency

WIRE_FIELD = 'custom_fields'
SUPPORTED_TYPES = frozenset({
    'text', 'longtext', 'integer', 'decimal', 'boolean', 'date', 'datetime', 'url', 'select', 'multiselect',
    'json', 'object', 'multiobject',
})


def definitions(record):
    names = getattr(settings, 'SITE_SYNC_CUSTOM_FIELDS', {}).get(record._meta.label_lower, ())
    if not names or not hasattr(record, 'custom_field_data'):
        return {}
    from extras.models import CustomField

    return {
        field.name: field for field in CustomField.objects.get_for_model(record)
        if field.name in names and field.type in SUPPORTED_TYPES
    }


REFERENCE_TYPES = {'object', 'multiobject'}


def related_label(field):
    model = field.related_object_type.model_class() if field.related_object_type_id else None
    return model._meta.label_lower if model else None


def export_values(record, reference, supported_models):
    values = {}
    for name, field in definitions(record).items():
        value = record.custom_field_data.get(name)
        if field.type in REFERENCE_TYPES:
            label = related_label(field)
            if label not in supported_models:
                continue
            if value is not None:
                value = (
                    [reference(label, pk) for pk in value] if field.type == 'multiobject'
                    else reference(label, value)
                )
            value = [label, value]
        values[name] = [field.type, value]
    return values


def validate_json(value):
    stack = [(value, 0)]
    count = 0
    while stack:
        item, depth = stack.pop()
        count += 1
        if depth > 16 or count > 4096:
            raise ValidationError('Synchronized JSON custom field is too deeply nested or contains too many values.')
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
        elif item is not None and (
            type(item) not in (str, bool, int, float) or type(item) is float and not isfinite(item)
        ):
            raise ValidationError('Invalid synchronized JSON custom field value.')


def validate_reference(kind, value):
    if not isinstance(value, list) or len(value) != 2 or not isinstance(value[0], str):
        raise ValidationError('Invalid synchronized custom field reference.')
    if value[1] is None:
        return
    refs = value[1] if kind == 'multiobject' else [value[1]]
    if not isinstance(refs, list) or len(refs) > 1024:
        raise ValidationError('Invalid synchronized custom field references.')
    try:
        for reference in refs:
            if not isinstance(reference, str):
                raise ValueError
            UUID(reference)
    except ValueError as exc:
        raise ValidationError('Invalid synchronized custom field reference identity.') from exc


def validate_payload(values):
    if not isinstance(values, dict) or len(values) > 256:
        raise ValidationError('Invalid synchronized custom fields.')
    for name, entry in values.items():
        if (
            not isinstance(name, str) or not isinstance(entry, list) or len(entry) != 2
            or not isinstance(entry[0], str) or entry[0] not in SUPPORTED_TYPES
        ):
            raise ValidationError('Invalid synchronized custom field.')
        kind, value = entry
        if kind == 'json':
            validate_json(value)
            continue
        if kind in REFERENCE_TYPES:
            validate_reference(kind, value)
            continue
        if kind == 'multiselect' and isinstance(value, list) and all(isinstance(item, str) for item in value):
            continue
        if value is not None and (
            type(value) not in (str, bool, int, float) or type(value) is float and not isfinite(value)
        ):
            raise ValidationError('Invalid synchronized custom field value.')


def merge_values(record, values, resolve, supported_models, *, defer_optional=False):
    validate_payload(values)
    available = definitions(record)
    merged = dict(record.custom_field_data) if hasattr(record, 'custom_field_data') else {}
    deferred = False
    for name, (kind, value) in values.items():
        field = available.get(name)
        if not field or field.type != kind:
            raise ValidationError('Custom field is not enabled with a matching definition on this installation.')
        if kind in REFERENCE_TYPES:
            label, value = value
            if label not in supported_models or related_label(field) != label:
                raise ValidationError('Custom field target model does not match the local definition.')
            if value is not None:
                try:
                    value = (
                        [resolve(identity, label).pk for identity in value]
                        if kind == 'multiobject' else resolve(value, label).pk
                    )
                except MissingDependency:
                    if not defer_optional or field.required:
                        raise
                    deferred = True
                    continue
        field.validate(value)
        merged[name] = value
    return merged, deferred
