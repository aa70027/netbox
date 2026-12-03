import csv
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import RequestFactory, TestCase, override_settings

from .models import Peer, Receipt
from .web import PeerForm, report


@override_settings(SITE_SYNC_MODE='master')
class SiteSyncReportTest(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def request(self, query, *, superuser=True):
        request = self.factory.get('/site-sync/', query)
        request.user = SimpleNamespace(is_authenticated=True, is_superuser=superuser)
        return request

    def test_filtered_csv_escapes_spreadsheet_formulas(self):
        peer = Peer.objects.create(identity=uuid4(), name='=HYPERLINK("example")')
        other = Peer.objects.create(identity=uuid4(), name='Other')
        for owner, two_way in ((peer, False), (peer, True), (other, False)):
            Receipt.objects.create(
                peer=owner, message_id=uuid4(), digest='0' * 64, record_count=2, two_way=two_way,
            )
        response = report(self.request({'tab': 'receipts', 'peer': peer.pk, 'flow': 'push', 'format': 'csv'}))
        rows = list(csv.reader(b''.join(response.streaming_content).decode().splitlines()))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][1], "'=HYPERLINK(\"example\")")
        self.assertEqual(rows[1][2], str(peer.pk))
        self.assertEqual(rows[1][4], 'push')

    def test_non_admin_and_standalone_cannot_read_the_report(self):
        with self.assertRaises(PermissionDenied):
            report(self.request({}, superuser=False))
        with override_settings(SITE_SYNC_MODE='standalone'):
            with self.assertRaises(Http404):
                report(self.request({}))

    def test_bad_filters_do_not_return_unfiltered_records(self):
        with patch('site_sync.web.render') as rendered:
            report(self.request({'peer': 'not-a-uuid'}))
        context = rendered.call_args.args[2]
        self.assertFalse(context['filters'].is_valid())
        self.assertEqual(len(context['page_obj']), 0)

    def test_cross_site_edit_rejected_without_two_way_mode(self):
        form = PeerForm({'identity': uuid4(), 'name': 'Site', 'can_edit_other_sites': True})
        self.assertFalse(form.is_valid())
        self.assertIn('can_edit_other_sites', form.errors)
