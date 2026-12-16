from django.urls import path

from . import views

app_name = "skills"

urlpatterns = [
    path("", views.my_fighters, name="list"),
    path("guide/", views.guide, name="guide"),
    path("new/", views.new_fighter, name="new"),
    path("ai/", views.read_ai_answer, name="ai"),
    path("upload/", views.read_upload, name="upload"),
    path("files/upload/", views.upload_skill_file, name="file_upload"),
    path("confirm-change/", views.confirm_change, name="confirm_change"),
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
