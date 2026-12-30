from django.contrib import admin

from .models import (
    Contact,
    Invitation,
    Member,
    Organization,
    Project,
    Run,
    Task,
    Workspace,
)

admin.site.register(
    [Contact, Organization, Workspace, Member, Invitation, Project, Task, Run]
)
from . import git_models  # noqa: F401, E402 - register clone model and cleanup
