from pathlib import Path
def read(path):
 global p,t
 p=Path(path)
 t=p.read_text(encoding="utf-8-sig")
def sub(a,b):
 global t
 assert a in t,a
 t=t.replace(a,b,1)
def block(a,b,v):
 global t
 i=t.index(a)
 t=t[:i]+v+t[t.index(b,i):]
def save():p.write_text(t,encoding="utf-8")
read('config/urls.py')
sub('from core import api,','from core import git_api, api,')
sub('urlpatterns = [','''urlpatterns = [
    path('api/github/<str:action>', git_api.github),
    path('api/projects/<int:pid>/git', git_api.project_git),''')
save()
