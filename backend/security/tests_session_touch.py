"""Regression tests for the per-request ``last_seen_at`` write.

``SecurityCookieAuthentication.authenticate`` used to call
``session.save(update_fields=['last_seen_at'])`` on every authenticated
request, turning each API call into an UPDATE against
``security_securitysession`` purely to refresh an observability column -
expiry is enforced by ``expires_at``, not by ``last_seen_at``. The touch is
now debounced: at most one conditional UPDATE per LAST_SEEN_WRITE_INTERVAL
per session, and zero writes while the stored value is fresh.
"""
import hashlib
from datetime import timedelta

from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Company, User
from security.authentication import (
    LAST_SEEN_WRITE_INTERVAL,
    SecurityCookieAuthentication,
)
from security.models import SecuritySession


class SessionLastSeenDebouncingTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.authenticator = SecurityCookieAuthentication()
        self.company = Company.objects.create(name='Touch Co')
        self.user = User.objects.create_user(
            username='touch-user', password='StrongPassword123!',
            company=self.company)
        self.raw = 'debounce-test-secret'
        self.session = SecuritySession.objects.create(
            user=self.user,
            company=self.company,
            secret_hash=hashlib.sha256(self.raw.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(hours=8),
        )

    def _authenticate(self):
        request = self.factory.get(
            '/api/anything/', HTTP_COOKIE=f'hrcloudpay_session={self.raw}')
        return self.authenticator.authenticate(request)

    def _session_updates(self, func):
        with CaptureQueriesContext(connection) as ctx:
            result = func()
        updates = [q['sql'] for q in ctx.captured_queries
                   if q['sql'].strip().upper().startswith('UPDATE')
                   and 'security_securitysession' in q['sql']]
        return result, updates

    def test_authentication_still_resolves_the_user(self):
        authenticated = self._authenticate()
        self.assertIsNotNone(authenticated)
        user, session = authenticated
        self.assertEqual(user, self.user)
        self.assertEqual(session.pk, self.session.pk)

    def test_second_request_within_window_does_not_write(self):
        # last_seen_at is auto_now, so a full .save() from anywhere in the
        # request cycle would also rewrite the column. Filter on our own
        # statement's signature: an UPDATE whose SET list contains ONLY
        # last_seen_at (the old code used save(update_fields=['last_seen_at']),
        # which compiles to exactly that).
        with CaptureQueriesContext(connection) as ctx:
            self._authenticate()  # first touch after creation: writes once
            self._authenticate()
            self._authenticate()
        writes = [q['sql'] for q in ctx.captured_queries
                  if 'security_securitysession' in q['sql']
                  and 'SET "last_seen_at" =' in q['sql']]
        self.assertEqual(
            len(writes), 1,
            f'expected one debounced write across three requests, got {len(writes)}')

    def test_many_requests_do_not_multiply_writes(self):
        self._authenticate()
        with CaptureQueriesContext(connection) as ctx:
            for _ in range(10):
                self._authenticate()
        writes = [q['sql'] for q in ctx.captured_queries
                  if 'security_securitysession' in q['sql']
                  and 'SET "last_seen_at" =' in q['sql']]
        self.assertEqual(
            writes, [],
            'steady-state traffic must not write last_seen_at per request')

    def test_stale_last_seen_is_refreshed(self):
        stale = timezone.now() - LAST_SEEN_WRITE_INTERVAL - timedelta(minutes=5)
        SecuritySession.objects.filter(pk=self.session.pk).update(
            last_seen_at=stale)
        self._authenticate()
        self.session.refresh_from_db()
        self.assertGreater(
            self.session.last_seen_at,
            timezone.now() - timedelta(seconds=30),
            'a stale last_seen_at should be refreshed on the next request')

    def test_revoked_session_is_rejected_without_touching(self):
        self.session.revoked_at = timezone.now()
        self.session.save(update_fields=['revoked_at'])
        before = SecuritySession.objects.get(pk=self.session.pk).last_seen_at
        self.assertIsNone(self._authenticate())
        self.session.refresh_from_db()
        self.assertEqual(self.session.last_seen_at, before)
