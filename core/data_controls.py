import uuid
from django.db import transaction
from .api import endpoint, field, Problem
from .models import Task, Run
from .workspaces import access


@endpoint()
@transaction.atomic
def personal(request, data, ws):
    access(request.user, ws, "write")
    tasks = Task.objects.select_for_update().filter(author=request.user, chat_workspace_id=ws)
    op = field(data, "op")
    if op == "import":
        source = field(data, "source", 20)
        if source not in ("Claude Code","Cursor"):
            raise Problem("Unsupported source.")
        turns = data.get("turns")
        if not isinstance(turns,list) or not 1 <= len(turns) <= 100:
            raise Problem("Choose a conversation with 1 to 100 messages.")
        task = Task.objects.create(author=request.user, chat_workspace_id=ws, title=source+" · "+field(data,"name",90))
        for turn in turns:
            if not isinstance(turn,dict):
                raise Problem("Invalid message.")
            Run.objects.create(task=task, author=request.user, key=uuid.uuid4(), mode="chat",model="import",status="imported",prompt=field(turn,"prompt",16000), reply=field(turn,"reply",30000,True))
        return {"id":task.pk}
    if op not in ("delete","archive") or data.get("confirmed") is not True:
        raise Problem("Confirm the action first.")
    ids=list(tasks.values_list("pk",flat=True))
    if Run.objects.filter(task_id__in=ids,status__in=["running","queued"]).exists():
        raise Problem("Wait for active chats to finish.",409)
    if op=="delete":
        tasks.filter(id__in=ids).delete()
    else:
        tasks.filter(id__in=ids).update(archived=True)
    return {"count":len(ids)}

