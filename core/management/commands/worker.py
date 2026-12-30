import logging
import time

from django.core.management.base import BaseCommand
from django.db import OperationalError, close_old_connections
from django.utils import timezone

from core.git_store import clone_one
from core.models import Throttle, WorkerHeartbeat
from core.repository import publish_one
from core.worker import process_one


class Command(BaseCommand):
    help = "Process pending coding tasks. Use --once for a single job."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        last = heartbeat = -3601
        while True:
            close_old_connections()
            try:
                if time.monotonic() - last > 3600:
                    Throttle.objects.filter(expires__lt=timezone.now()).delete()
                    last = time.monotonic()
                if not options["once"] and time.monotonic() - heartbeat > 15:
                    WorkerHeartbeat.objects.update_or_create(
                        pk=1, defaults={"last_seen": timezone.now()}
                    )
                    heartbeat = time.monotonic()
                done = process_one()
                if not options["once"] or not done:
                    done = publish_one() or done
                if not options["once"] or not done:
                    done = clone_one() or done
            except OperationalError:
                if options["once"]:
                    raise
                logging.exception("Worker storage unavailable")
                time.sleep(5)
                continue
            if options["once"]:
                return
            if not done:
                time.sleep(2)

