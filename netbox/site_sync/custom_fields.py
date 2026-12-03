from math import isfinite

from django.conf import settings
from django.core.exceptions import ValidationError

WIRE_FIELD = 'custom_fields'
SUPPORTED_TYPES = frozenset({
    'text', 'longtext', 'integer', 'decimal', 'boolean', 'date', 'datetime', 'url', 'select', 'multiselect',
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


def export_values(record):
    return {
        name: [field.type, record.custom_field_data.get(name)]
        for name, field in definitions(record).items()
    }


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
        if kind == 'multiselect' and isinstance(value, list) and all(isinstance(item, str) for item in value):
            continue
        if value is not None and (
            type(value) not in (str, bool, int, float) or type(value) is float and not isfinite(value)
        ):
            raise ValidationError('Invalid synchronized custom field value.')


def merge_values(record, values):
    validate_payload(values)
    available = definitions(record)
    merged = dict(record.custom_field_data) if hasattr(record, 'custom_field_data') else {}
    for name, (kind, value) in values.items():
        field = available.get(name)
        if not field or field.type != kind:
            raise ValidationError('Custom field is not enabled with a matching definition on this installation.')
        field.validate(value)
        merged[name] = value
    return merged
