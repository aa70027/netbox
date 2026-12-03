import json
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, router, transaction
from django.db.backends.postgresql.psycopg_any import NumericRange
from django.db.models.deletion import Collector, ProtectedError, RestrictedError
from django.utils import timezone

from core.site_sync import RevisionDecision, evaluate_revision
from utilities.data import get_inclusive_integer_range_bounds

from .custom_fields import WIRE_FIELD, export_values, merge_values
from .exceptions import MissingDependency
from .models import ChangeOutcome, IncomingChange, Peer, SyncedRecord

Status = ChangeOutcome.Status

# Explicitly map mutable operational fields. Cross-site relations use record UUIDs, never local PKs.
RACK_DIMENSIONS = (
    'width', 'u_height', 'starting_unit', 'desc_units', 'outer_width', 'outer_height', 'outer_depth',
    'outer_unit', 'mounting_depth', 'weight', 'max_weight', 'weight_unit',
)
TEMPLATE_FIELDS = ('name', 'label', 'description')
TEMPLATE_OWNERS = {'device_type': 'dcim.devicetype', 'module_type': 'dcim.moduletype'}

MODELS = {
    'tenancy.tenantgroup': (
        ('name', 'slug', 'description'), {'parent': 'tenancy.tenantgroup'},
    ),
    'tenancy.tenant': (('name', 'slug', 'description'), {'group': 'tenancy.tenantgroup'}),
    'dcim.manufacturer': (('name', 'slug', 'description'), {}),
    'dcim.devicerole': (('name', 'slug', 'description', 'color', 'vm_role'), {}),
    'dcim.platform': (
        ('name', 'slug', 'description'), {'manufacturer': 'dcim.manufacturer'},
    ),
    'dcim.devicetype': (
        ('model', 'slug', 'description', 'part_number', 'u_height', 'is_full_depth', 'exclude_from_utilization', 'subdevice_role'),
        {'manufacturer': 'dcim.manufacturer', 'default_platform': 'dcim.platform'},
    ),
    'dcim.region': (('name', 'slug', 'description'), {'parent': 'dcim.region'}),
    'dcim.sitegroup': (('name', 'slug', 'description'), {'parent': 'dcim.sitegroup'}),
    'dcim.site': (
        ('name', 'slug', 'status', 'description', 'facility', 'physical_address', 'shipping_address'),
        {'region': 'dcim.region', 'group': 'dcim.sitegroup', 'tenant': 'tenancy.tenant'},
    ),
    'dcim.location': (
        ('name', 'slug', 'description', 'status'), {'site': 'dcim.site', 'parent': 'dcim.location'},
    ),
    'dcim.rackgroup': (('name', 'slug', 'description'), {}),
    'dcim.rackrole': (('name', 'slug', 'description', 'color'), {}),
    'dcim.racktype': (
        ('model', 'slug', 'description', 'form_factor', *RACK_DIMENSIONS), {'manufacturer': 'dcim.manufacturer'},
    ),
    'dcim.rack': (
        ('name', 'status', 'description', 'facility_id', 'serial', 'asset_tag', 'form_factor', *RACK_DIMENSIONS),
        {'site': 'dcim.site', 'location': 'dcim.location', 'group': 'dcim.rackgroup', 'role': 'dcim.rackrole',
         'rack_type': 'dcim.racktype', 'tenant': 'tenancy.tenant'},
    ),
    'dcim.rackreservation': (
        ('units', 'status', 'description'), {'rack': 'dcim.rack', 'tenant': 'tenancy.tenant'},
    ),
    'dcim.moduletype': (
        ('model', 'part_number', 'description', 'weight', 'weight_unit', 'airflow', 'cooling_method', 'end_of_life'),
        {'manufacturer': 'dcim.manufacturer'},
    ),
    'dcim.modulebaytype': (
        ('name', 'slug', 'description', 'color'), {'manufacturer': 'dcim.manufacturer'},
    ),
    'dcim.consoleporttemplate': ((*TEMPLATE_FIELDS, 'type'), TEMPLATE_OWNERS),
    'dcim.consoleserverporttemplate': ((*TEMPLATE_FIELDS, 'type'), TEMPLATE_OWNERS),
    'dcim.powerporttemplate': ((*TEMPLATE_FIELDS, 'type', 'maximum_draw', 'allocated_draw'), TEMPLATE_OWNERS),
    'dcim.poweroutlettemplate': (
        (*TEMPLATE_FIELDS, 'type', 'color', 'feed_leg'), TEMPLATE_OWNERS | {'power_port': 'dcim.powerporttemplate'},
    ),
    'dcim.coolingintaketemplate': (
        (*TEMPLATE_FIELDS, 'type', 'diameter', 'diameter_unit', 'max_flow', 'max_flow_unit'), TEMPLATE_OWNERS,
    ),
    'dcim.coolingoutflowtemplate': (
        (*TEMPLATE_FIELDS, 'type', 'diameter', 'diameter_unit'),
        TEMPLATE_OWNERS | {'cooling_intake': 'dcim.coolingintaketemplate'},
    ),
    'dcim.interfacetemplate': (
        (*TEMPLATE_FIELDS, 'type', 'channels', 'channel_id', 'enabled', 'mgmt_only', 'poe_mode', 'poe_type', 'rf_role'),
        TEMPLATE_OWNERS | {'parent': 'dcim.interfacetemplate', 'bridge': 'dcim.interfacetemplate'},
    ),
    'dcim.frontporttemplate': ((*TEMPLATE_FIELDS, 'type', 'color', 'positions'), TEMPLATE_OWNERS),
    'dcim.rearporttemplate': ((*TEMPLATE_FIELDS, 'type', 'color', 'positions'), TEMPLATE_OWNERS),
    'dcim.porttemplatemapping': (
        ('front_port_position', 'rear_port_position'),
        TEMPLATE_OWNERS | {'front_port': 'dcim.frontporttemplate', 'rear_port': 'dcim.rearporttemplate'},
    ),
    'dcim.modulebaytemplate': ((*TEMPLATE_FIELDS, 'position', 'enabled'), TEMPLATE_OWNERS),
    'dcim.devicebaytemplate': ((*TEMPLATE_FIELDS, 'enabled'), {'device_type': 'dcim.devicetype'}),
    'dcim.modulebaytemplate_module_bay_types': (
        (), {'modulebaytemplate': 'dcim.modulebaytemplate', 'modulebaytype': 'dcim.modulebaytype'},
    ),
    'dcim.moduletype_module_bay_types': (
        (), {'moduletype': 'dcim.moduletype', 'modulebaytype': 'dcim.modulebaytype'},
    ),
    'dcim.inventoryitemrole': (('name', 'slug', 'description', 'color'), {}),
    'dcim.inventoryitemtemplate': (
        (*TEMPLATE_FIELDS, 'part_id'),
        {'device_type': 'dcim.devicetype', 'parent': 'dcim.inventoryitemtemplate',
         'role': 'dcim.inventoryitemrole', 'manufacturer': 'dcim.manufacturer'},
    ),
    'virtualization.clustertype': (('name', 'slug', 'description'), {}),
    'virtualization.clustergroup': (('name', 'slug', 'description'), {}),
    'virtualization.cluster': (
        ('name', 'status', 'description'),
        {
            'type': 'virtualization.clustertype', 'group': 'virtualization.clustergroup', 'tenant': 'tenancy.tenant',
        },
    ),
    'dcim.device': (
        ('name', 'serial', 'asset_tag', 'description', 'status', 'position', 'face'),
        {
            'site': 'dcim.site', 'location': 'dcim.location', 'rack': 'dcim.rack', 'role': 'dcim.devicerole',
            'device_type': 'dcim.devicetype', 'platform': 'dcim.platform', 'tenant': 'tenancy.tenant',
            'primary_ip4': 'ipam.ipaddress', 'primary_ip6': 'ipam.ipaddress', 'oob_ip': 'ipam.ipaddress',
            'cluster': 'virtualization.cluster',
        },
    ),
    'dcim.modulebay': (
        ('name', 'label', 'description', 'position', 'enabled'), {'device': 'dcim.device', 'module': 'dcim.module'},
    ),
    'dcim.module': (
        ('status', 'serial', 'asset_tag', 'description'),
        {'device': 'dcim.device', 'module_bay': 'dcim.modulebay', 'module_type': 'dcim.moduletype'},
    ),
    'dcim.modulebay_module_bay_types': (
        (), {'modulebay': 'dcim.modulebay', 'modulebaytype': 'dcim.modulebaytype'},
    ),
    'dcim.coolingintake': (
        ('name', 'label', 'description', 'type', 'diameter', 'diameter_unit', 'max_flow', 'max_flow_unit'),
        {'device': 'dcim.device', 'module': 'dcim.module'},
    ),
    'dcim.coolingoutflow': (
        ('name', 'label', 'description', 'type', 'diameter', 'diameter_unit'),
        {'device': 'dcim.device', 'module': 'dcim.module', 'cooling_intake': 'dcim.coolingintake'},
    ),
    'dcim.devicebay': (
        ('name', 'label', 'description', 'enabled'), {'device': 'dcim.device', 'installed_device': 'dcim.device'},
    ),
    'ipam.role': (('name', 'slug', 'description', 'weight'), {}),
    'ipam.rir': (('name', 'slug', 'description', 'is_private'), {}),
    'ipam.aggregate': (
        ('prefix', 'description', 'date_added'), {'rir': 'ipam.rir', 'tenant': 'tenancy.tenant'},
    ),
    'ipam.asnrange': (
        ('name', 'slug', 'description', 'start', 'end'), {'rir': 'ipam.rir', 'tenant': 'tenancy.tenant'},
    ),
    'ipam.asn': (
        ('asn', 'description'), {'rir': 'ipam.rir', 'role': 'ipam.role', 'tenant': 'tenancy.tenant'},
    ),
    'ipam.vrf': (('name', 'rd', 'description', 'enforce_unique'), {'tenant': 'tenancy.tenant'}),
    'ipam.routetarget': (('name', 'description'), {'tenant': 'tenancy.tenant'}),
    'ipam.vrf_import_targets': ((), {'vrf': 'ipam.vrf', 'routetarget': 'ipam.routetarget'}),
    'ipam.vrf_export_targets': ((), {'vrf': 'ipam.vrf', 'routetarget': 'ipam.routetarget'}),
    'ipam.vlangroup': (('name', 'slug', 'description', 'vid_ranges'), {'tenant': 'tenancy.tenant'}),
    'ipam.vlan': (
        ('vid', 'name', 'status', 'description', 'qinq_role'),
        {'site': 'dcim.site', 'role': 'ipam.role', 'group': 'ipam.vlangroup',
         'qinq_svlan': 'ipam.vlan', 'tenant': 'tenancy.tenant'},
    ),
    'ipam.vlantranslationpolicy': (('name', 'description'), {}),
    'ipam.vlantranslationrule': (
        ('local_vid', 'remote_vid', 'description'), {'policy': 'ipam.vlantranslationpolicy'},
    ),
    'dcim.interface': (
        ('name', 'label', 'description', 'type', 'enabled', 'mgmt_only', 'speed', 'duplex', 'mtu', 'mark_connected', 'mode'),
        {'device': 'dcim.device', 'module': 'dcim.module', 'untagged_vlan': 'ipam.vlan', 'qinq_svlan': 'ipam.vlan',
         'vlan_translation_policy': 'ipam.vlantranslationpolicy'},
    ),
    'dcim.consoleport': (
        ('name', 'label', 'description', 'type', 'speed', 'mark_connected'), {'device': 'dcim.device', 'module': 'dcim.module'},
    ),
    'dcim.consoleserverport': (
        ('name', 'label', 'description', 'type', 'speed', 'mark_connected'), {'device': 'dcim.device', 'module': 'dcim.module'},
    ),
    'dcim.powerport': (
        ('name', 'label', 'description', 'type', 'maximum_draw', 'allocated_draw', 'mark_connected'),
        {'device': 'dcim.device', 'module': 'dcim.module'},
    ),
    'dcim.poweroutlet': (
        ('name', 'label', 'description', 'type', 'status', 'feed_leg', 'mark_connected'),
        {'device': 'dcim.device', 'module': 'dcim.module', 'power_port': 'dcim.powerport'},
    ),
    'dcim.frontport': (
        ('name', 'label', 'description', 'type', 'color', 'positions', 'mark_connected'), {'device': 'dcim.device', 'module': 'dcim.module'},
    ),
    'dcim.rearport': (
        ('name', 'label', 'description', 'type', 'color', 'positions', 'mark_connected'), {'device': 'dcim.device', 'module': 'dcim.module'},
    ),
    'dcim.portmapping': (
        ('front_port_position', 'rear_port_position'),
        {'device': 'dcim.device', 'front_port': 'dcim.frontport', 'rear_port': 'dcim.rearport'},
    ),
    'dcim.inventoryitem': (
        ('name', 'label', 'description', 'part_id', 'status', 'serial', 'asset_tag', 'discovered'),
        {'device': 'dcim.device', 'parent': 'dcim.inventoryitem', 'role': 'dcim.inventoryitemrole',
         'manufacturer': 'dcim.manufacturer'},
    ),
    'dcim.powerpanel': (
        ('name', 'description'), {'site': 'dcim.site', 'location': 'dcim.location'},
    ),
    'dcim.powerfeed': (
        ('name', 'status', 'type', 'supply', 'phase', 'voltage', 'amperage', 'max_utilization', 'description'),
        {'power_panel': 'dcim.powerpanel', 'rack': 'dcim.rack', 'tenant': 'tenancy.tenant'},
    ),
    'circuits.provider': (('name', 'slug', 'description'), {}),
    'circuits.provideraccount': (('name', 'account', 'description'), {'provider': 'circuits.provider'}),
    'circuits.providernetwork': (('name', 'service_id', 'description'), {'provider': 'circuits.provider'}),
    'circuits.circuittype': (('name', 'slug', 'description'), {}),
    'circuits.circuit': (
        ('cid', 'status', 'description', 'install_date', 'termination_date', 'commit_rate'),
        {'provider': 'circuits.provider', 'provider_account': 'circuits.provideraccount',
         'type': 'circuits.circuittype', 'tenant': 'tenancy.tenant'},
    ),
    'circuits.circuittermination': (
        ('term_side', 'port_speed', 'upstream_speed', 'xconnect_id', 'pp_info', 'description'),
        {'circuit': 'circuits.circuit'},
    ),
    'circuits.virtualcircuittype': (('name', 'slug', 'description'), {}),
    'circuits.virtualcircuit': (
        ('cid', 'status', 'description'),
        {'provider_network': 'circuits.providernetwork', 'provider_account': 'circuits.provideraccount',
         'type': 'circuits.virtualcircuittype', 'tenant': 'tenancy.tenant'},
    ),
    'circuits.virtualcircuittermination': (
        ('role', 'description'), {'virtual_circuit': 'circuits.virtualcircuit', 'interface': 'dcim.interface'},
    ),
    'dcim.cable': (('type', 'status', 'label', 'color', 'length', 'length_unit', 'profile'), {}),
    'virtualization.virtualmachine': (
        ('name', 'status', 'description', 'serial', 'vcpus', 'memory', 'disk', 'start_on_boot'),
        {
            'site': 'dcim.site', 'cluster': 'virtualization.cluster', 'device': 'dcim.device',
            'platform': 'dcim.platform', 'role': 'dcim.devicerole', 'tenant': 'tenancy.tenant',
            'primary_ip4': 'ipam.ipaddress', 'primary_ip6': 'ipam.ipaddress',
        },
    ),
    'virtualization.vminterface': (
        ('name', 'description', 'enabled', 'mtu', 'mode'),
        {'virtual_machine': 'virtualization.virtualmachine', 'untagged_vlan': 'ipam.vlan', 'qinq_svlan': 'ipam.vlan',
         'vlan_translation_policy': 'ipam.vlantranslationpolicy'},
    ),
    'virtualization.virtualdisk': (
        ('name', 'description', 'size'), {'virtual_machine': 'virtualization.virtualmachine'},
    ),
    'dcim.interface_tagged_vlans': (
        (), {'interface': 'dcim.interface', 'vlan': 'ipam.vlan'},
    ),
    'virtualization.vminterface_tagged_vlans': (
        (), {'vminterface': 'virtualization.vminterface', 'vlan': 'ipam.vlan'},
    ),
    'ipam.prefix': (
        ('prefix', 'status', 'description', 'is_pool', 'mark_utilized'),
        {'vrf': 'ipam.vrf', 'vlan': 'ipam.vlan', 'role': 'ipam.role', 'tenant': 'tenancy.tenant'},
    ),
    'ipam.iprange': (
        ('start_address', 'end_address', 'status', 'description', 'mark_populated', 'mark_utilized'),
        {'vrf': 'ipam.vrf', 'role': 'ipam.role', 'tenant': 'tenancy.tenant'},
    ),
    'ipam.fhrpgroup': (('group_id', 'name', 'protocol', 'description'), {}),
    'ipam.fhrpgroupassignment': (('priority',), {'group': 'ipam.fhrpgroup'}),
    'ipam.ipaddress': (
        ('address', 'status', 'role', 'dns_name', 'description'),
        {'vrf': 'ipam.vrf', 'nat_inside': 'ipam.ipaddress', 'tenant': 'tenancy.tenant'},
    ),
    'ipam.servicetemplate': (('name', 'description', 'port_mappings'), {}),
    'ipam.service': (('name', 'description', 'port_mappings'), {}),
    'ipam.service_ipaddresses': ((), {'service': 'ipam.service', 'ipaddress': 'ipam.ipaddress'}),
    'wireless.wirelesslangroup': (
        ('name', 'slug', 'description'), {'parent': 'wireless.wirelesslangroup'},
    ),
    'wireless.wirelesslan': (
        ('ssid', 'status', 'description'),
        {'group': 'wireless.wirelesslangroup', 'vlan': 'ipam.vlan', 'tenant': 'tenancy.tenant'},
    ),
    'wireless.wirelesslink': (
        ('ssid', 'status', 'description', 'distance', 'distance_unit'),
        {'interface_a': 'dcim.interface', 'interface_b': 'dcim.interface', 'tenant': 'tenancy.tenant'},
    ),
    'dcim.interface_wireless_lans': (
        (), {'interface': 'dcim.interface', 'wirelesslan': 'wireless.wirelesslan'},
    ),
    'extras.tag': (('name', 'slug', 'color', 'description', 'weight'), {}),
    'extras.taggeditem': ((), {'tag': 'extras.tag'}),
}

def is_template_owner(model, field):
    return field in TEMPLATE_OWNERS and (model.endswith('template') or model == 'dcim.porttemplatemapping')


DEFERRED_ADDRESS_FIELDS = {
    'dcim.device': frozenset({'primary_ip4', 'primary_ip6', 'oob_ip'}),
    'virtualization.virtualmachine': frozenset({'primary_ip4', 'primary_ip6'}),
}

CABLE_ENDS = ('a_terminations', 'b_terminations')
INTERFACE_MODELS = ('dcim.interface', 'virtualization.vminterface')
CABLE_TERMINALS = (
    'dcim.interface', 'dcim.consoleport', 'dcim.consoleserverport', 'dcim.powerport', 'dcim.poweroutlet',
    'dcim.frontport', 'dcim.rearport', 'dcim.powerfeed', 'circuits.circuittermination',
)
SCOPE_MODELS = ('dcim.region', 'dcim.sitegroup', 'dcim.site', 'dcim.location', 'virtualization.cluster')
SHARED_CATALOG_MODELS = frozenset({
    'dcim.manufacturer', 'dcim.devicerole', 'dcim.devicetype', 'dcim.platform',
    'dcim.moduletype', 'dcim.rackrole', 'dcim.racktype', 'dcim.inventoryitemrole',
    'extras.tag', 'ipam.role', 'ipam.rir', 'tenancy.tenant', 'tenancy.tenantgroup',
    'virtualization.clustertype', 'virtualization.clustergroup',
    'circuits.provider', 'circuits.provideraccount', 'circuits.circuittype', 'circuits.virtualcircuittype',
})
INVENTORY_COMPONENTS = (
    'dcim.consoleport', 'dcim.consoleserverport', 'dcim.coolingintake', 'dcim.coolingoutflow',
    'dcim.frontport', 'dcim.interface', 'dcim.poweroutlet', 'dcim.powerport', 'dcim.rearport',
)
GENERIC_RELATIONS = {
    'ipam.service': {'parent': ('parent', ('dcim.device', 'virtualization.virtualmachine', 'ipam.fhrpgroup'))},
    'ipam.fhrpgroupassignment': {'interface': ('interface', INTERFACE_MODELS)},
    'extras.taggeditem': {
        'object': ('content_object', tuple(label for label in MODELS if not label.startswith('extras.'))),
    },
    'dcim.inventoryitem': {'component': ('component', INVENTORY_COMPONENTS)},
    'dcim.inventoryitemtemplate': {
        'component': ('component', tuple(f'{model}template' for model in INVENTORY_COMPONENTS)),
    },
    'wireless.wirelesslan': {'scope': ('scope', SCOPE_MODELS[:-1])},
    'circuits.circuittermination': {'termination': ('termination', (*SCOPE_MODELS[:-1], 'circuits.providernetwork'))},
    'ipam.ipaddress': {'interface': ('assigned_object', (*INTERFACE_MODELS, 'ipam.fhrpgroup'))},
    'ipam.prefix': {'scope': ('scope', SCOPE_MODELS)},
    'ipam.vlangroup': {'scope': ('scope', (*SCOPE_MODELS, 'dcim.rackgroup', 'dcim.rack', 'virtualization.clustergroup'))},
    'virtualization.cluster': {'scope': ('scope', SCOPE_MODELS[:-1])},
}


def scalar(record, field):
    value = getattr(record, field)
    if field == 'port_mappings':
        return list(value)
    if field == 'units':
        return sorted(value)
    if field == 'vid_ranges':
        return [list(get_inclusive_integer_range_bounds(interval)) for interval in value]
    if isinstance(value, Decimal):
        return format(value.normalize(), 'f')
    if value is not None and type(value) not in (bool, int, str):
        return str(value)
    return value



def record_model(label):
    return apps.get_model(label)


def source_reference(label, local_id):
    if local_id is None:
        return None
    ref = SyncedRecord.objects.filter(model=label, local_id=local_id).first()
    return str(ref.identity) if ref else {'unmapped_local_id': local_id}


def serialize_inventory(record, fields, relations, reference, label=None):
    label = label or record._meta.label_lower
    values = {name: scalar(record, name) for name in fields}
    if custom_fields := export_values(record, reference, MODELS):
        values[WIRE_FIELD] = custom_fields
    if label == 'virtualization.virtualmachine' and record.virtualdisks.exists():
        # NetBox derives the aggregate from VirtualDisk records. Synchronize only legacy standalone values.
        values['disk'] = None
    for field, model in relations.items():
        values[field] = reference(model, getattr(record, f'{field}_id'))
    for field, (attribute, models) in GENERIC_RELATIONS.get(label, {}).items():
        related = getattr(record, attribute)
        if related and related._meta.label_lower not in models:
            raise ValidationError('Unsupported generic relationship.')
        values[field] = reference(related._meta.label_lower, related.pk) if related else None
    if label == 'dcim.cable':
        for end in CABLE_ENDS:
            terminals = getattr(record, end)
            if any(item._meta.label_lower not in CABLE_TERMINALS for item in terminals):
                raise ValidationError('Unsupported cable endpoint.')
            values[end] = [reference(item._meta.label_lower, item.pk) for item in terminals]
    return values


def snapshot(record, fields, relations):
    try:
        return serialize_inventory(record, fields, relations, source_reference)
    except ValidationError:
        return {'unsupported_relationship': {'model': record._meta.label_lower}}


def resolve_reference(identity, label, peer, *, allow_catalog=True):
    if not isinstance(identity, str):
        raise ValidationError('Expected a network-wide record ID.')
    try:
        identity = UUID(identity)
    except ValueError as exc:
        raise ValidationError('Invalid network-wide record ID.') from exc
    labels = (label,) if isinstance(label, str) else label
    target = SyncedRecord.objects.filter(identity=identity, model__in=labels).first()
    if not target:
        raise MissingDependency('Unresolved relationship.')
    if target.owner_id != peer.pk and not (
        peer.two_way and (
            peer.can_edit_other_sites or allow_catalog and peer.share_inventory and target.model in SHARED_CATALOG_MODELS
        )
    ):
        raise ValidationError('Relationship outside site scope.')
    record = record_model(target.model).objects.select_for_update(of=('self',)).filter(pk=target.local_id).first()
    if not record:
        raise MissingDependency('Referenced record no longer exists.')
    return record


def deserialize_scalar(model, field, value):
    if field == 'port_mappings':
        from ipam.validators import validate_port_mappings

        if (
            not isinstance(value, list) or not value
            or any(not isinstance(mapping, str) or len(mapping) > 63 for mapping in value)
        ):
            raise ValidationError('Invalid application service port mappings.')
        return validate_port_mappings(value)
    if field == 'units':
        if (
            not isinstance(value, list) or not 1 <= len(value) <= 32768
            or any(type(unit) is not int or not 0 <= unit <= 32767 for unit in value)
            or len(set(value)) != len(value)
        ):
            raise ValidationError('Invalid rack reservation units.')
        return sorted(value)
    if field == 'vid_ranges':
        if not isinstance(value, list) or not 1 <= len(value) <= 4094:
            raise ValidationError('Expected VLAN ID ranges.')
        ranges = []
        for bounds in value:
            if (
                not isinstance(bounds, list) or len(bounds) != 2 or any(type(bound) is not int for bound in bounds)
                or not 1 <= bounds[0] <= bounds[1] <= 4094
            ):
                raise ValidationError('Invalid VLAN ID range.')
            ranges.append(NumericRange(bounds[0], bounds[1] + 1))
        return ranges
    if value is not None and type(value) not in (str, bool, int):
        raise ValidationError('Expected a scalar value.')
    return model._meta.get_field(field).to_python(value)


def incoming_values(change, fields, relations, model, peer, *, omit=()):
    endpoints = CABLE_ENDS if change.model == 'dcim.cable' else ()
    generic = GENERIC_RELATIONS.get(change.model, {})
    if not set(change.values) <= set(fields) | relations.keys() | set(endpoints) | generic.keys() | {WIRE_FIELD}:
        raise ValidationError('Unsupported fields.')
    values = {}
    for field, value in change.values.items():
        if field in omit or field == WIRE_FIELD:
            continue
        if field in endpoints:
            if not isinstance(value, list) or not 1 <= len(value) <= 64:
                raise ValidationError('Expected a bounded list of interface IDs.')
            values[field] = [resolve_reference(identity, CABLE_TERMINALS, peer) for identity in value]
        elif field in generic:
            attr, label = generic[field]
            values[attr] = resolve_reference(value, label, peer) if value else None
        elif field in relations:
            if value is None and model._meta.get_field(field).null:
                values[f'{field}_id'] = None
            else:
                values[f'{field}_id'] = resolve_reference(
                    value, relations[field], peer, allow_catalog=not is_template_owner(change.model, field),
                ).pk
        else:
            values[field] = deserialize_scalar(model, field, value)
    return values


def save_inventory_record(obj):
    if obj._meta.label_lower == 'ipam.service_ipaddresses' and obj.ipaddress_id and obj.service_id:
        assigned = obj.ipaddress.assigned_object
        parent = getattr(assigned, 'parent_object', assigned)
        if parent is None or parent != obj.service.parent:
            raise ValidationError('The address must belong to the service parent.')
    if obj._meta.label_lower == 'dcim.rackreservation':
        if obj._state.adding:
            username = getattr(settings, 'SITE_SYNC_RESERVATION_USER', '')
            user = get_user_model().objects.filter(username=username).first() if username else None
            if user is None:
                raise MissingDependency('Configure an existing local user for incoming rack reservations.')
            obj.user = user
        # Serialize overlap checks for incoming reservations in the same rack.
        if obj.rack_id:
            obj.rack = record_model('dcim.rack').objects.select_for_update(of=('self',)).get(pk=obj.rack_id)
    if obj._meta.label_lower == 'extras.taggeditem':
        target = obj.content_object
        if not target or not hasattr(target, 'tags') or not obj.tag_id:
            raise ValidationError('Tags require a supported operational object.')
        restrictions = obj.tag.object_types.all()
        if restrictions.exists() and not restrictions.filter(pk=obj.content_type_id).exists():
            raise ValidationError('The destination tag is restricted to other object types.')
        if type(obj).objects.filter(
            tag_id=obj.tag_id, object_id=obj.object_id, content_type_id=obj.content_type_id,
        ).exclude(pk=obj.pk).exists():
            raise ValidationError('This tag is already assigned to the destination object.')
    if obj._state.adding and obj._meta.label_lower in ('dcim.device', 'dcim.module'):
        # The source sends actual components separately, including changes made after instantiation.
        obj._disable_replication = True
    obj.full_clean()
    obj.save()


def delete_record(obj):
    """Apply a leaf deletion without implicitly deleting or detaching another operational record."""
    collector = Collector(using=router.db_for_write(type(obj), instance=obj))
    try:
        collector.collect([obj])
    except (ProtectedError, RestrictedError) as exc:
        raise MissingDependency('Dependent records still refer to this object.') from exc
    label = obj._meta.label_lower
    derived = {
        'dcim.cable': {'dcim.cabletermination', 'dcim.cablepath'},
        'wireless.wirelesslink': {'dcim.cablepath'},
    }.get(label, set())
    derived_fields = {'dcim.cable': {'cable'}, 'wireless.wirelesslink': {'wireless_link'}}.get(label, set())
    if (
        any(item != obj for model, instances in collector.data.items() if model._meta.label_lower not in derived
            for item in instances)
        or any(queryset.exists() for queryset in collector.fast_deletes if queryset.model._meta.label_lower not in derived)
        or any(
            rows.exists() if hasattr(rows, 'exists') else bool(rows)
            for (field, _), groups in collector.field_updates.items()
            if field.name not in derived_fields
            for rows in groups
        )
    ):
        raise MissingDependency('This deletion would change related records.')
    obj.delete()


@transaction.atomic
def apply_change(change, *, resolve=False):
    # Serialize attempts for one batch peer, and lock synced records when present.
    peer = Peer.objects.select_for_update().get(pk=change.receipt.peer_id)
    if not peer.enabled:
        return ChangeOutcome.objects.update_or_create(
            change=change, defaults={'status': Status.REJECTED, 'reason': 'disabled_peer'},
        )[0]
    if change.model not in MODELS:
        return ChangeOutcome.objects.update_or_create(
            change=change, defaults={'status': Status.PENDING, 'reason': 'unsupported_operation'},
        )[0]

    outcome = ChangeOutcome.objects.filter(change=change).first()
    if not resolve:
        if outcome and outcome.status != Status.PENDING:
            return outcome
    fields, relations = MODELS[change.model]
    model = record_model(change.model)
    mapping = SyncedRecord.objects.select_for_update().filter(identity=change.record_id).first()
    obj = None
    current_values = {}
    if mapping:
        if mapping.model != change.model or (
            mapping.owner_id != peer.pk and not (peer.two_way and peer.can_edit_other_sites)
        ):
            return ChangeOutcome.objects.update_or_create(
                change=change, defaults={'status': Status.REJECTED, 'reason': 'record_scope'},
            )[0]
        obj = model.objects.select_for_update(of=('self',)).filter(pk=mapping.local_id).first()
        current_values = snapshot(obj, fields, relations) if obj else {}
    current = mapping.revision if mapping else None
    decision = evaluate_revision(current, change.base_revision, change.revision)
    deferred_retry = outcome and outcome.status == Status.PENDING and outcome.reason in ('deferred_address', 'deferred_reference')
    if decision == RevisionDecision.ALREADY_APPLIED and not deferred_retry:
        return ChangeOutcome.objects.update_or_create(
            change=change, defaults={'status': Status.APPLIED, 'reason': ''},
        )[0]

    if not resolve and (decision == RevisionDecision.CONFLICT or (
        mapping and mapping.local_id is not None and (
            obj is None or any(current_values.get(field) != value for field, value in mapping.snapshot.items())
        )
    )):
        return ChangeOutcome.objects.update_or_create(change=change, defaults={
            'status': Status.CONFLICT, 'reason': 'revision_conflict',
            'current_revision': current, 'current_values': current_values,
        })[0]

    staged = False
    try:
        with transaction.atomic():
            if mapping is None:
                mapping = SyncedRecord(identity=change.record_id, owner=peer, model=change.model)
            if change.deleted:
                if obj:
                    delete_record(obj)
                mapping.local_id = None
                mapping.snapshot = {}
            else:
                new = obj is None
                obj = obj or model()
                try:
                    values = incoming_values(change, fields, relations, model, peer)
                except MissingDependency:
                    deferred = DEFERRED_ADDRESS_FIELDS.get(change.model)
                    if not new or not deferred:
                        raise
                    values = incoming_values(change, fields, relations, model, peer, omit=deferred)
                    staged = True
                for field, value in values.items():
                    setattr(obj, field, value)
                if WIRE_FIELD in change.values:
                    obj.custom_field_data, custom_deferred = merge_values(
                        obj, change.values[WIRE_FIELD], lambda identity, label: resolve_reference(identity, label, peer), MODELS,
                        defer_optional=new,
                    )
                    staged |= custom_deferred
                save_inventory_record(obj)
                mapping.local_id = obj.pk
                mapping.snapshot = snapshot(obj, fields, relations)
            mapping.revision = change.revision
            if not mapping._state.adding:
                mapping.generation += 1
            mapping.save()
    except MissingDependency:
        return ChangeOutcome.objects.update_or_create(change=change, defaults={
            'status': Status.PENDING, 'reason': outcome.reason if deferred_retry else 'missing_dependency',
        })[0]
    except (IntegrityError, ValidationError):
        return ChangeOutcome.objects.update_or_create(change=change, defaults={
            'status': Status.CONFLICT, 'reason': 'invalid_or_conflicting_record',
            'current_revision': current, 'current_values': current_values,
        })[0]

    return ChangeOutcome.objects.update_or_create(change=change, defaults={
        'status': Status.PENDING if staged else Status.APPLIED, 'reason': 'deferred_reference' if staged else '',
        'resolved_at': timezone.now() if resolve and not staged else None,
    })[0]


class ConflictResolutionError(ValueError):
    pass


def review_digest(outcome):
    content = json.dumps([str(outcome.current_revision), outcome.current_values], sort_keys=True)
    return sha256(content.encode()).hexdigest()


@transaction.atomic
def resolve_conflict(revision, choice, review=None):
    if choice not in ('current', 'incoming'):
        raise ConflictResolutionError('Unknown conflict resolution choice.')
    change = IncomingChange.objects.select_related('receipt__peer').filter(revision=revision).first()
    if change is None:
        raise ConflictResolutionError('Unknown synchronization revision.')
    Peer.objects.select_for_update().get(pk=change.receipt.peer_id)
    outcome = ChangeOutcome.objects.select_for_update().filter(change=change).first()
    if outcome is None or outcome.status != ChangeOutcome.Status.CONFLICT:
        raise ConflictResolutionError('This revision has no unresolved conflict.')
    if review is not None and review != review_digest(outcome):
        return None
    mapping = SyncedRecord.objects.select_for_update().filter(identity=change.record_id, model=change.model).first()
    current_revision = mapping.revision if mapping else None
    current_values = {}
    if mapping:
        obj = record_model(mapping.model).objects.select_for_update(of=('self',)).filter(pk=mapping.local_id).first()
        if obj:
            current_values = snapshot(obj, *MODELS[change.model])
    if current_revision != outcome.current_revision or current_values != outcome.current_values:
        outcome.current_revision = current_revision
        outcome.current_values = current_values
        outcome.reason = 'changed_since_review'
        outcome.save(update_fields=('current_revision', 'current_values', 'reason'))
        return None
    if choice == 'current':
        outcome.status = ChangeOutcome.Status.DISCARDED
        outcome.resolved_at = timezone.now()
        outcome.save(update_fields=('status', 'resolved_at'))
        return outcome
    return apply_change(change, resolve=True)
