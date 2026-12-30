import uuid
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion as deletion


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0005_included"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="GitClone",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        primary_key=True,
                        editable=False,
                        serialize=False,
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(on_delete=deletion.CASCADE, to="core.workspace"),
                ),
                (
                    "author",
                    models.ForeignKey(
                        null=True,
                        on_delete=deletion.SET_NULL,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "project",
                    models.OneToOneField(
                        null=True, on_delete=deletion.CASCADE, to="core.project"
                    ),
                ),
                ("repo", models.CharField(max_length=200)),
                ("installation", models.PositiveBigIntegerField()),
                ("base", models.CharField(max_length=250)),
                ("branch", models.CharField(max_length=250)),
                ("head", models.CharField(max_length=64, blank=True)),
                ("pushed", models.CharField(max_length=64, blank=True)),
                ("status", models.CharField(max_length=30, default="queued")),
                ("error", models.CharField(max_length=300, blank=True)),
                ("updated", models.DateTimeField(auto_now=True)),
            ],
        )
    ]
