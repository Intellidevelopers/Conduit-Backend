from django.db import transaction

from .api import Problem, endpoint, field
from .models import Profile
from .workspaces import get_project


@endpoint()
@transaction.atomic
def flags(request, data, pid):
    op = data.get("op")
    project = get_project(request.user, pid, "write" if op else "read")
    profile = Profile.objects.select_for_update().get(user=request.user)
    marks = profile.preferences.setdefault("fileFlags", {})
    project_marks = marks.setdefault(str(project.id), {})
    if op:
        if op not in ("pinned", "archived"):
            raise Problem("Invalid file action.")
        source = project.files.get(path=field(data, "path", 300))
        mark = project_marks.setdefault(str(source.id), {})
        mark[op] = not mark.get(op, False)
        profile.save(update_fields=["preferences"])
    return {"flags": {f.path: project_marks.get(str(f.id), {}) for f in project.files.only("id","path")}}

