"""Private bare clones. Nothing in the object store is checked out or executed."""

import os
import shutil
import uuid
from pathlib import Path

from django.conf import settings
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import Project, Workspace


class GitClone(models.Model):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL
    )
    project = models.OneToOneField(Project, null=True, on_delete=models.CASCADE)
    repo = models.CharField(max_length=200)
    installation = models.PositiveBigIntegerField()
    base = models.CharField(max_length=250)
    branch = models.CharField(max_length=250)
    head = models.CharField(max_length=64, blank=True)
    pushed = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=30, default="queued")
    error = models.CharField(max_length=300, blank=True)
    updated = models.DateTimeField(auto_now=True)

    @property
    def path(self):
        root = Path(
            os.getenv("CONDUIT_GIT_ROOT")
            or settings.BASE_DIR.parent / ".conduit-clones"
        )
        return root.resolve() / self.id.hex


@receiver(post_delete, sender=GitClone)
def discard_clone(sender, instance, **kwargs):
    path = instance.path
    transaction.on_commit(lambda: shutil.rmtree(path, ignore_errors=True))
