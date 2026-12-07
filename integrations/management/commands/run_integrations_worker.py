"""Integrations worker: processes the webhook inbox, executes the sync
outbox with retry/backoff, and runs per-connection reconciliation polls.

Run on a Heroku worker dyno:  python manage.py run_integrations_worker
One-shot (cron / tests):      python manage.py run_integrations_worker --once
"""

import logging
import time

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from datetime import timedelta

from integrations.connector_base import LIFECYCLE_TOPICS
from integrations.models import Connection, SyncJob, SyncOutbox, WebhookInbox
from integrations.services import catalog, intake

logger = logging.getLogger(__name__)

INBOX_BATCH = 20
OUTBOX_BATCH = 20
# needs_mapping rows are retried on this cadence (mapping may have been fixed)
NEEDS_MAPPING_RETRY = timedelta(minutes=10)
MAX_BACKOFF_MINUTES = 360


class Command(BaseCommand):
    help = 'Run the integrations background worker loop.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true',
                            help='Run a single pass and exit.')
        parser.add_argument('--sleep', type=float, default=5.0,
                            help='Idle sleep between passes in seconds.')

    def handle(self, *args, **options):
        self._last_poll = {}
        logger.info("Integrations worker started")
        while True:
            try:
                did_work = self.run_pass()
            except Exception:
                logger.exception("Worker pass crashed")
                did_work = False
            if options['once']:
                break
            if not did_work:
                time.sleep(options['sleep'])

    def run_pass(self):
        processed = self.process_inbox()
        executed = self.process_outbox()
        synced = self.process_sync_jobs()
        self.run_due_polls()
        return bool(processed or executed or synced)

    # ---- inbox -------------------------------------------------------------

    @staticmethod
    def exclude_paused(queryset, paused_ids):
        """Hold back the order traffic of paused connections.

        "Incoming orders are on hold until you resume it" is what the portal
        promises, and webhook deliveries are not replayable by us — so the
        rows stay pending and resuming replays them, rather than being
        dropped on arrival or imported anyway. The connection ids are passed
        in as a list on purpose: a join here would put FOR UPDATE on the
        connection rows too, and a second worker's claim would then skip
        whole connections instead of individual rows.
        """
        if not paused_ids:
            return queryset
        return queryset.filter(Q(topic__in=LIFECYCLE_TOPICS)
                               | ~Q(connection_id__in=paused_ids))

    def claim_inbox_rows(self):
        now = timezone.now()
        paused_ids = list(Connection.objects
                          .filter(status='paused')
                          .values_list('pk', flat=True))
        with transaction.atomic():
            rows = list(
                self.exclude_paused(
                    WebhookInbox.objects
                    .select_for_update(skip_locked=True)
                    .filter(status='pending'), paused_ids)
                .order_by('received_at')[:INBOX_BATCH]
            )
            if len(rows) < INBOX_BATCH:
                rows += list(
                    self.exclude_paused(
                        WebhookInbox.objects
                        .select_for_update(skip_locked=True)
                        .filter(status='needs_mapping',
                                processed_at__lt=now - NEEDS_MAPPING_RETRY),
                        paused_ids)
                    .order_by('processed_at')[:INBOX_BATCH - len(rows)]
                )
            for row in rows:
                row.status = 'processing'
                row.save(update_fields=['status'])
        return rows

    def process_inbox(self):
        rows = self.claim_inbox_rows()
        for row in rows:
            self.process_inbox_row(row)
        return len(rows)

    def process_inbox_row(self, row):
        row.attempts += 1
        try:
            connector = row.connection.get_connector()

            if connector.handle_event(row):
                row.status = 'processed'
            elif row.connection.status == 'disconnected':
                # handle_event has had its say (lifecycle topics are its job),
                # so anything left here is order or catalog traffic from a
                # store that is no longer connected. Rows already in the inbox
                # when the connection closed must not become orders either.
                row.status = 'skipped'
            elif row.connection.status == 'paused':
                # Claimed just before the merchant paused: hand it back
                # instead of importing it. claim_inbox_rows leaves it alone
                # until the connection is active again.
                row.status = 'pending'
            else:
                ext_order = connector.parse_order_event(row)
                if ext_order is None:
                    row.status = 'skipped'
                elif ext_order.status in ('cancelled', 'fulfilled_elsewhere'):
                    intake.cancel_external_order(
                        row.connection, ext_order.external_order_id,
                        reason=ext_order.status,
                    )
                    row.status = 'processed'
                else:
                    intake.import_external_order(row.connection, ext_order)
                    row.status = 'processed'
            row.error = ''
        except intake.UnresolvedLinesError as exc:
            row.status = 'needs_mapping'
            row.error = str(exc)
        except Exception as exc:
            logger.exception("Inbox row %s failed", row.pk)
            row.status = 'failed' if row.attempts >= 5 else 'pending'
            row.error = str(exc)[:2000]
        if row.pk is None or row.connection.pk is None:
            # shop/redact erased this event along with the rest of the shop's
            # data (and the connection itself when it was the install's own
            # throwaway tenant), so there is nothing left to save.
            return
        row.processed_at = timezone.now()
        row.save(update_fields=['status', 'attempts', 'error', 'processed_at'])

    # ---- outbox ------------------------------------------------------------

    def claim_outbox_rows(self):
        now = timezone.now()
        with transaction.atomic():
            rows = list(
                SyncOutbox.objects
                .select_for_update(skip_locked=True)
                .filter(status='pending', next_attempt_at__lte=now)
                .order_by('next_attempt_at')[:OUTBOX_BATCH]
            )
            for row in rows:
                row.status = 'processing'
                row.save(update_fields=['status'])
        return rows

    def process_outbox(self):
        rows = self.claim_outbox_rows()
        for row in rows:
            row.attempts += 1
            try:
                connector = row.connection.get_connector()
                connector.execute(row)
                row.status = 'done'
                row.error = ''
            except Exception as exc:
                logger.exception("Outbox row %s (%s) failed", row.pk, row.action)
                row.error = str(exc)[:2000]
                if row.attempts >= row.max_attempts:
                    row.status = 'failed'
                else:
                    row.status = 'pending'
                    backoff = min(2 ** row.attempts, MAX_BACKOFF_MINUTES)
                    row.next_attempt_at = timezone.now() + timedelta(minutes=backoff)
            row.save(update_fields=['status', 'attempts', 'error', 'next_attempt_at', 'updated_at'])
        return len(rows)

    # ---- sync jobs ---------------------------------------------------------

    def process_sync_jobs(self):
        """Run one queued sync job per pass (a full catalog sync can take
        minutes; inbox/outbox latency stays bounded this way)."""
        with transaction.atomic():
            job = (SyncJob.objects
                   .select_for_update(skip_locked=True)
                   .filter(status='pending')
                   .order_by('created_at')
                   .first())
            if job is None:
                return 0
            job.status = 'running'
            job.started_at = timezone.now()
            job.save(update_fields=['status', 'started_at'])

        try:
            if job.kind == 'product_sync':
                linked, unresolved = catalog.sync_products(job.connection, job=job)
                job.linked = linked
                job.unresolved = unresolved
            else:
                raise NotImplementedError(f"Unsupported sync job kind {job.kind}")
            job.status = 'done'
            job.error = ''
        except Exception as exc:
            logger.exception("Sync job %s failed", job.pk)
            job.status = 'failed'
            job.error = str(exc)[:2000]
        job.finished_at = timezone.now()
        job.save(update_fields=['status', 'linked', 'unresolved', 'error', 'finished_at'])
        return 1

    # ---- polls -------------------------------------------------------------

    def run_due_polls(self):
        now = time.monotonic()
        for connection in Connection.objects.filter(status='active'):
            try:
                connector = connection.get_connector()
            except LookupError:
                continue
            last = self._last_poll.get(connection.pk)
            if (last is not None and now - last < connector.poll_interval
                    and not connector.needs_immediate_poll()):
                continue
            self._last_poll[connection.pk] = now
            try:
                connector.refresh_auth()
                connector.poll()
            except Exception as exc:
                if connector.shop_unavailable(exc):
                    # The shop is gone, not slow: a deleted development store
                    # or a frozen one. Stop polling rather than filing the
                    # same traceback every cycle for weeks, and say why, so an
                    # automatic pause is never read as a merchant's own.
                    #
                    # Paused, not disconnected: disconnecting cancels the
                    # merchant's queued orders and is how a tenant gets
                    # orphaned. A frozen shop that gets paid up re-activates
                    # itself on the next embedded-app load, and the inbox rows
                    # held meanwhile are replayed.
                    reason = str(exc)[:255]
                    Connection.objects.filter(pk=connection.pk).update(
                        status='paused', paused_reason=reason)
                    logger.warning(
                        "Connection %s paused: the shop is unavailable (%s)",
                        connection.pk, reason)
                else:
                    logger.exception("Poll failed for connection %s", connection.pk)
