from django.urls import path

from . import quick_views, views

app_name = "skills"

urlpatterns = [
    path("", views.my_fighters, name="list"),
    path("guide/", views.guide, name="guide"),
    path("new/", views.new_fighter, name="new"),
    path("ai/", views.read_ai_answer, name="ai"),
    path("upload/", views.read_upload, name="upload"),
    path("cobol/", views.save_cobol, name="cobol"),
    path("sylbol.md", views.sylbol_spec, name="sylbol_spec"),
    path("files/upload/", views.upload_skill_file, name="file_upload"),
    path("confirm-change/", views.confirm_change, name="confirm_change"),
    path("quick/", quick_views.quick_home, name="quick_home"),
    path("quick/start/", quick_views.quick_start, name="quick_start"),
    path("quick/<str:token>/", quick_views.quick_challenge, name="quick_challenge"),
    path("quick/<str:token>/accept/", quick_views.quick_accept, name="quick_accept"),
    path("quick/<str:token>/build/", quick_views.quick_build, name="quick_build"),
    path("quick/<str:token>/status/", quick_views.quick_status, name="quick_status"),
    path("<int:pk>/download/", views.download_skill_file, name="download"),
    path("match/<int:pk>/", views.match_page, name="match"),
    path("match/<int:pk>/status/", views.match_status, name="match_status"),
    path("<int:pk>/edit/", views.edit_fighter, name="edit"),
    path("<int:pk>/history/", views.fighter_history, name="history"),
    path("<int:pk>/versions.json", views.fighter_versions_json, name="versions_json"),
    path("<int:pk>/versions/<int:number>/", views.fighter_version, name="version"),
    path("<int:pk>/versions/<int:number>/restore/", views.restore_fighter_version, name="restore"),
    path("<str:game>/instructions.txt", views.instructions, name="instructions"),
]
