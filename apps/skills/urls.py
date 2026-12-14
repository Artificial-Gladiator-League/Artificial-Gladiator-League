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
    path("<int:pk>/download/", views.download_skill_file, name="download"),
    path("fight/", views.fight, name="fight"),
    path("keep/", views.keep_guest_fighter, name="keep"),
    path("match/<int:pk>/", views.match_page, name="match"),
    path("match/<int:pk>/status/", views.match_status, name="match_status"),
    path("match/<int:pk>/again/", views.match_again, name="match_again"),
    path("arena/", views.arena, name="arena"),
    path("challenge/", views.challenge, name="challenge"),
    path("challenges/", views.my_challenges, name="challenges"),
    path("<int:pk>/sharing/", views.fighter_sharing, name="sharing"),
    path("<int:pk>/report/", views.report_fighter, name="report"),
    path("<int:pk>/edit/", views.edit_fighter, name="edit"),
    path("<int:pk>/delete/", views.delete_fighter, name="delete"),
    path("<int:pk>/history/", views.fighter_history, name="history"),
    path("<int:pk>/versions/<int:number>/", views.fighter_version, name="version"),
    path("<int:pk>/versions/<int:number>/restore/", views.restore_fighter_version, name="restore"),
    path("<str:game>/instructions.txt", views.instructions, name="instructions"),
]
