from django.contrib import admin
from django.urls import path, re_path

from core import file_flags, git_api, api, connections, repository
from core import workspaces as ws

from core import preferences, data_controls
urlpatterns = [
    path("api/workspaces/<int:ws>/personal",data_controls.personal),
    path("api/preferences", preferences.preferences),
    path("api/activity", preferences.activity),
    path("api/profile/<int:uid>", preferences.profile),
    path("api/projects/<int:pid>/flags", file_flags.flags),
    path("api/workspaces/<int:ws>/chat", ws.chat),
    path('api/github/<str:action>', git_api.github),
    path('api/projects/<int:pid>/git', git_api.project_git),
    path("api/projects/<int:pid>/link", repository.link),
    path("api/connections", connections.connection),
    path("api/projects/<int:pid>/browse", repository.browse),
    path("admin/", admin.site.urls),
    path("api/health", api.health),
    path("api/session", api.session),
    re_path(r"^api/(?P<action>login|signup)$", api.auth),
    path("api/logout", api.signout),
    path("api/recovery", api.recovery),
    path("api/reset", api.reset),
    path("api/account", api.account),
    path("api/setup", api.setup),
    path("api/contact", api.contact),
    path("api/state", ws.state),
    path("api/workspaces", ws.create_space),
    path("api/join", ws.join),
    path("api/workspaces/<int:ws>/team", ws.people),
    path("api/workspaces/<int:ws>/projects", ws.projects),
    path("api/projects/<int:pid>/files", ws.files),
    path("api/projects/<int:pid>/save", ws.save_file),
    path("api/projects/<int:pid>/submit", ws.submit),
    path("api/tasks/<int:tid>", ws.thread),
    path("api/tasks/<int:tid>/change", ws.change_task),
]




