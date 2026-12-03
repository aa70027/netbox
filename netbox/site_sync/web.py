import csv
import json

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from .config import slave_configuration
from .credentials import encrypt, master_key, peer_key
from .models import ChangeOutcome, IncomingChange, OutgoingState, Peer, Receipt, ReceiveError, SlaveSettings
from .reconcile import ConflictResolutionError, resolve_conflict, review_digest
from .templatetags.site_sync_status import site_sync_status
from .transport import is_master_url


def check_master(request):
    if getattr(settings, 'SITE_SYNC_MODE', 'standalone') != 'master':
        raise Http404
    if not request.user.is_superuser:
        raise PermissionDenied


class ReportFilters(forms.Form):
    peer = forms.UUIDField(label=_('Site identifier'), required=False)
    start = forms.DateField(label=_('From date'), required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    end = forms.DateField(label=_('To date'), required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    flow = forms.ChoiceField(label=_('Direction'), required=False, choices=(
        ('', _('All')), ('push', _('One-way')), ('two-way', _('Two-way')),
    ))


class CSVBuffer:
    def write(self, value):
        return value


def export_receipts(qs):
    writer = csv.writer(CSVBuffer())

    def rows():
        yield writer.writerow(('received', 'site', 'site_id', 'message_id', 'direction', 'records'))
        for timestamp, site, peer, identifier, two_way, count in qs.values_list(
            'received', 'peer__name', 'peer_id', 'message_id', 'two_way', 'record_count',
        ).iterator(chunk_size=1000):
            if site.lstrip().startswith(('=', '+', '-', '@')) or site.startswith(('\t', '\r')):
                site = "'" + site
            yield writer.writerow((timestamp, site, peer, identifier, 'two-way' if two_way else 'push', count))

    response = StreamingHttpResponse(rows(), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="site-sync-receipts.csv"'
    return response


@login_required
@require_safe
def report(request):
    check_master(request)
    tab = request.GET.get('tab', 'receipts')
    if tab == 'receipts':
        qs = Receipt.objects.select_related('peer').order_by('-received', '-pk')
        date_field, peer_field = 'received', 'peer_id'
    elif tab == 'errors':
        qs = ReceiveError.objects.order_by('-occurred', '-pk')
        date_field, peer_field = 'occurred', 'sender'
    elif tab == 'conflicts':
        qs = ChangeOutcome.objects.filter(status=ChangeOutcome.Status.CONFLICT).select_related(
            'change__receipt__peer',
        ).order_by('-change__receipt__received', '-pk')
        date_field, peer_field = 'change__receipt__received', 'change__receipt__peer_id'
    elif tab == 'peers':
        qs = Peer.objects.order_by('name', 'identity')
        date_field, peer_field = 'created', 'identity'
    else:
        raise Http404

    filters = ReportFilters(request.GET)
    if filters.is_valid():
        for key, field in (('peer', peer_field), ('start', f'{date_field}__date__gte'), ('end', f'{date_field}__date__lte')):
            if filters.cleaned_data[key]:
                qs = qs.filter(**{field: filters.cleaned_data[key]})
        if tab == 'receipts' and filters.cleaned_data['flow']:
            qs = qs.filter(two_way=filters.cleaned_data['flow'] == 'two-way')
        if tab == 'receipts' and request.GET.get('format') == 'csv':
            return export_receipts(qs)
    else:
        qs = qs.none()
    query = request.GET.copy()
    query.pop('page', None)
    query.pop('format', None)
    return render(request, 'site_sync/report.html', {
        'tab': tab, 'filters': filters, 'page_obj': Paginator(qs, 50).get_page(request.GET.get('page')),
        'query': query.urlencode(),
    })


class PeerForm(forms.ModelForm):
    token = forms.CharField(label=_('Authentication token'), min_length=24, max_length=256, required=False,
                            widget=forms.PasswordInput)
    class Meta:
        model = Peer
        fields = ('identity', 'name', 'description', 'enabled', 'two_way', 'share_inventory', 'can_edit_other_sites')
        labels = {
            'identity': _('Site identifier'), 'name': _('Name'), 'description': _('Description'),
            'enabled': _('Enabled'), 'two_way': _('Two-way'),
            'can_edit_other_sites': _('Can edit records owned by other sites'),
            'share_inventory': _('Publish shared inventory to this Slave'),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance._state.adding:
            self.fields['identity'].disabled = True

    def clean(self):
        data = super().clean()
        if data.get('share_inventory') and not data.get('two_way'):
            self.add_error('share_inventory', _('Shared inventory requires two-way synchronization.'))
        if data.get('can_edit_other_sites') and not data.get('two_way'):
            self.add_error('can_edit_other_sites', _('Cross-site editing requires two-way synchronization.'))
        return data


@login_required
@require_http_methods(['GET', 'POST'])
def edit_peer(request, identity=None):
    check_master(request)
    peer = get_object_or_404(Peer, identity=identity) if identity else None
    form = PeerForm(request.POST if request.method == 'POST' else None, instance=peer)
    if request.method == 'POST' and form.is_valid():
        row = form.save(commit=False)
        if token := form.cleaned_data['token']:
            row.encrypted_key = encrypt(token)
        row.save()
        messages.success(request, _('Synchronization site saved.'))
        return redirect(reverse('site-sync-report') + '?tab=peers')
    return render(request, 'site_sync/peer.html', {
        'form': form, 'has_key': peer is not None and bool(peer_key(peer.identity)),
    })


@login_required
@require_http_methods(['GET', 'POST'])
def conflict(request, revision):
    check_master(request)
    change = get_object_or_404(IncomingChange.objects.select_related('receipt__peer'), revision=revision)
    outcome = get_object_or_404(ChangeOutcome, change=change, status=ChangeOutcome.Status.CONFLICT)
    if request.method == 'POST':
        choice = request.POST.get('choice')
        if choice not in ('incoming', 'current'):
            raise PermissionDenied
        try:
            result = resolve_conflict(revision, choice, request.POST.get('review', ''))
        except ConflictResolutionError:
            messages.error(request, _('The conflict is no longer available.'))
            return redirect(reverse('site-sync-report') + '?tab=conflicts')
        if result and result.status != ChangeOutcome.Status.CONFLICT:
            messages.success(request, _('Conflict decision saved.'))
            return redirect(reverse('site-sync-report') + '?tab=conflicts')
        messages.warning(request, _('Review the current record again before applying the incoming change.'))
        outcome.refresh_from_db()
    return render(request, 'site_sync/conflict.html', {
        'change': change, 'review': review_digest(outcome),
        'current': json.dumps(outcome.current_values, ensure_ascii=False, indent=2),
        'incoming': json.dumps(change.values, ensure_ascii=False, indent=2),
    })


class SlaveSettingsForm(forms.ModelForm):
    token = forms.CharField(label=_('Authentication token'), min_length=24, max_length=256, required=False,
                            widget=forms.PasswordInput)
    master_urls = forms.CharField(label=_('Master HTTPS inbox URLs'), widget=forms.Textarea(attrs={'rows': 3}))
    hour = forms.IntegerField(label=_('Hour'), min_value=0, max_value=23)
    minute = forms.IntegerField(label=_('Minute'), min_value=0, max_value=59)
    weekday = forms.TypedChoiceField(
        label=_('Day of week'), coerce=int,
        choices=enumerate((_('Monday'), _('Tuesday'), _('Wednesday'), _('Thursday'), _('Friday'),
                           _('Saturday'), _('Sunday'))),
    )
    day = forms.IntegerField(label=_('Day of month'), min_value=1, max_value=31)
    warning_amount = forms.IntegerField(label=_('Warning interval'), min_value=1, max_value=10_000)

    class Meta:
        model = SlaveSettings
        fields = (
            'identity', 'master_identity', 'master_urls', 'transport', 'frequency', 'hour', 'minute',
            'weekday', 'day', 'warning_amount', 'warning_unit', 'enable_pull',
        )
        labels = {
            'identity': _('Slave identifier'), 'master_identity': _('Master identifier'),
            'transport': _('Connection route'), 'frequency': _('Send frequency'),
            'warning_unit': _('Warning interval unit'), 'enable_pull': _('Receive changes from Master'),
        }

    def __init__(self, *args, identity_locked=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial['master_urls'] = '\n'.join(self.initial.get('master_urls', self.instance.master_urls))
        self.fields['identity'].disabled = identity_locked
        self.fields['transport'].choices = (('server', _('Server')), ('browser', _('Browser')), ('both', _('Both')))
        self.fields['frequency'].choices = (
            ('continuous', _('Continuous')), ('weekly', _('Weekly')), ('monthly', _('Monthly')),
        )
        self.fields['warning_unit'].choices = (
            ('hours', _('Hours')), ('days', _('Days')), ('weeks', _('Weeks')), ('months', _('Months')),
        )

    def clean_master_urls(self):
        urls = list(dict.fromkeys(line.strip() for line in self.cleaned_data['master_urls'].splitlines() if line.strip()))
        if not urls or len(urls) > 16 or any(not is_master_url(url) for url in urls):
            raise forms.ValidationError(_('Enter between 1 and 16 HTTPS inbox URLs, one per line.'))
        return urls

    def clean(self):
        data = super().clean()
        if data.get('identity') and data.get('identity') == data.get('master_identity'):
            self.add_error('master_identity', _('Master and Slave identities must be different.'))
        return data


@login_required
@require_http_methods(['GET', 'POST'])
def configure_slave(request):
    if settings.SITE_SYNC_MODE != 'slave':
        raise Http404
    if not request.user.is_superuser:
        raise PermissionDenied
    instance = SlaveSettings.objects.filter(pk=1).first()
    config = slave_configuration()
    initial = {} if instance else {
        'identity': config.identity, 'master_identity': config.master_identity, 'master_urls': config.urls,
        'transport': config.transport, 'enable_pull': config.enable_pull, **config.schedule,
        'warning_amount': config.warning_interval['amount'], 'warning_unit': config.warning_interval['unit'],
    }
    form = SlaveSettingsForm(
        request.POST if request.method == 'POST' else None,
        instance=instance, initial=initial, identity_locked=bool(instance) or bool(config.identity and OutgoingState.objects.exists()),
    )
    if request.method == 'POST' and form.is_valid():
        row = form.save(commit=False)
        row.pk = 1
        if token := form.cleaned_data['token']:
            row.encrypted_key = encrypt(token)
        row.save()
        messages.success(request, _('Slave settings saved.'))
        return redirect('site-sync-slave-settings')
    return render(request, 'site_sync/slave.html', {
        'form': form, 'has_key': bool(master_key()),
    })


@require_safe
@never_cache
def status_fragment(request):
    if settings.SITE_SYNC_MODE != 'slave':
        raise Http404
    return render(request, 'site_sync/status.html', site_sync_status())
