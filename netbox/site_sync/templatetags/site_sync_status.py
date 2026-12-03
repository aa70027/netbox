from django import template
from django.conf import settings
from django.utils.translation import gettext as _

from site_sync.config import slave_configuration
from site_sync.scheduling import public_status

register = template.Library()


@register.inclusion_tag('site_sync/status.html')
def site_sync_status():
    status = public_status()
    if status is None:
        return {}
    summaries = {
        'complete': _('Master is reachable. All queued changes have been received.'),
        'uploading': _('Master synchronization is in progress.'),
        'unreachable': _('Master is unreachable. The batch will be retried.'),
        'error': _('Master is reachable, but the batch was not accepted.'),
        'unknown': _('Master connectivity has not been confirmed.'),
    }
    detail = summaries[status['health']]
    if status['error'] == 'authentication':
        detail += ' ' + _('Authentication failed.')
    status['connection_description'] = _('%(detail)s Upload progress: %(percent)s%%.') % {
        'detail': detail, 'percent': status['percent'],
    }
    status['connection_color'] = {
        'complete': 'success', 'uploading': 'success', 'unreachable': 'warning',
        'error': 'danger', 'unknown': 'warning',
    }[status['health']]
    periods = status['periods']
    status['warning_color'] = 'success' if periods == 0 else 'warning' if periods == 1 else 'danger'
    return {'sync_status': status}


@register.simple_tag
def site_sync_browser_enabled(user):
    return (
        user.is_superuser and settings.SITE_SYNC_MODE == 'slave'
        and slave_configuration().transport in ('browser', 'both')
    )
