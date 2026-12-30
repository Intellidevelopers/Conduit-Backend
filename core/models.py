from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


class Profile(models.Model):
    connections = models.JSONField(default=dict, blank=True)
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    onboarding = models.JSONField(default=dict)
    preferences = models.JSONField(default=dict)


class Organization(models.Model):
    name = models.CharField(max_length=100)
    owner = models.ForeignKey(User, on_delete=models.PROTECT)

    def __str__(self):
        return self.name


class Workspace(models.Model):
    name = models.CharField(max_length=100)
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    created = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class Member(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    role = models.CharField(
        max_length=12,
        choices=[(x, x) for x in ("owner", "admin", "developer", "viewer")],
    )

    class Meta:
        unique_together = [("workspace", "user")]


class Invitation(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    email = models.EmailField()
    role = models.CharField(max_length=12)
    expires = models.DateTimeField()

    class Meta:
        unique_together = [("workspace", "email")]


class Project(models.Model):
    upstream = models.JSONField(default=dict, blank=True)
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    name = models.CharField(max_length=120)
    repo = models.CharField(max_length=250, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("workspace", "name")]

    def __str__(self):
        return self.name


class Source(models.Model):
    imported = models.BooleanField(default=False)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="files")
    path = models.CharField(max_length=300)
    content = models.TextField()
    version = models.PositiveIntegerField(default=1)

    class Meta:
        unique_together = [("project", "path")]


class Task(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE, null=True)
    chat_workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, null=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(project__isnull=False, chat_workspace__isnull=True)
                    | models.Q(project__isnull=True, chat_workspace__isnull=False)
                ),
                name="task_has_one_scope",
            ),
        ]

    author = models.ForeignKey(User, on_delete=models.PROTECT)
    title = models.CharField(max_length=120)
    pinned = models.BooleanField(default=False)
    archived = models.BooleanField(default=False)
    updated = models.DateTimeField(auto_now=True, db_index=True)


class ModelReservation(models.Model):
    """Survives task deletion so deleting history cannot restore allowance."""

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    key = models.UUIDField()
    model = models.CharField(max_length=20)
    day = models.DateField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "key"], name="unique_reservation"),
        ]
        indexes = [models.Index(fields=["user", "day", "model"])]


class Run(models.Model):
    attachments = models.JSONField(default=list, blank=True)
    research = models.BooleanField(default=False)
    publication = models.JSONField(default=dict, blank=True)
    checks = models.TextField(blank=True)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="runs")
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    key = models.UUIDField()
    prompt = models.TextField()
    model = models.CharField(max_length=160)
    mode = models.CharField(max_length=20)
    status = models.CharField(max_length=16, default="queued", db_index=True)
    reply = models.TextField(blank=True)
    changes = models.JSONField(default=list)
    usage = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=300, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    started = models.DateTimeField(null=True)
    finished = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["author", "key"], name="unique_submission"),
            models.UniqueConstraint(
                fields=["task"],
                condition=models.Q(status__in=["queued", "running", "review"]),
                name="single_active_run",
            ),
        ]


class Contact(models.Model):
    name = models.CharField(max_length=150)
    email = models.EmailField()
    details = models.JSONField()
    created = models.DateTimeField(auto_now_add=True)


class Throttle(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    count = models.PositiveIntegerField(default=0)
    expires = models.DateTimeField(default=timezone.now)


class WorkerHeartbeat(models.Model):
    last_seen = models.DateTimeField(auto_now=True)

    @classmethod
    def available(cls):
        from datetime import timedelta

        return cls.objects.filter(
            pk=1, last_seen__gte=timezone.now() - timedelta(minutes=3)
        ).exists()
