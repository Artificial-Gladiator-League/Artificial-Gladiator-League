from django.urls import path
from . import gladiator_views, skill_file_views, views
from .webhooks import hf_webhook
from .hf_oauth import hf_oauth_callback
from .guest_oauth import guest_hf_start
from .guest_views import guest_delete_data, guest_upgrade, guest_upgrade_confirm, guest_upgrade_sent
from .instant import instant_start

app_name = "users"

urlpatterns = [
    path("webhooks/hf/", hf_webhook, name="hf_webhook"),
    # Hugging Face sign-in is kept for the guest flow only (registered accounts use a password).
    path("oauth/hf/callback/", hf_oauth_callback, name="hf_oauth_callback"),
    path("oauth/hf/guest/", guest_hf_start, name="guest_hf_start"),
    path("guest/delete-data/", guest_delete_data, name="guest_delete_data"),
    path("instant/start/", instant_start, name="instant_start"),
    path("guest/upgrade/", guest_upgrade, name="guest_upgrade"),
    path("guest/upgrade/sent/", guest_upgrade_sent, name="guest_upgrade_sent"),
    path("guest/upgrade/confirm/<uidb64>/<token>/", guest_upgrade_confirm, name="guest_upgrade_confirm"),
    path("register/", views.register, name="register"),
    path("activate/<uidb64>/<token>/", views.activate, name="activate"),
    path("activation-sent/", views.activation_sent, name="activation_sent"),
    path("login/", views.UserLoginView.as_view(), name="login"),
    path("logout/", views.UserLogoutView.as_view(), name="logout"),
    path("profile/", views.ProfileView.as_view(), name="profile"),
    path("profile/gladiator-name/", gladiator_views.choose_gladiator_name, name="choose_gladiator_name"),
    path("profile/skill-files/upload/", skill_file_views.skill_file_upload, name="skill_file_upload"),
    path("profile/skill-files/<int:pk>/download/", skill_file_views.skill_file_download, name="skill_file_download"),
    path("profile/skill-files/<int:pk>/preview/", skill_file_views.skill_file_preview, name="skill_file_preview"),
    path("profile/skill-files/<int:pk>/delete/", skill_file_views.skill_file_delete, name="skill_file_delete"),
    path("profile/ai-provider/", skill_file_views.save_ai_provider, name="save_ai_provider"),
    path("profile/@<str:username>/", views.public_profile, name="public_profile"),
    path("profile/gladiator/save/", views.save_gladiator_field, name="save_gladiator_field"),
    path("match/<int:match_id>/moves/", views.match_moves, name="match_moves"),
    path("game/<int:game_id>/moves/", views.game_moves, name="game_moves"),
    path("activity-heatmap/", views.activity_heatmap, name="activity_heatmap"),
    path("profile/model-file-status/<str:game_type>/", views.model_file_status_api, name="model_file_status_api"),
    path("profile/guest-model-status/<str:game_type>/", views.guest_model_status, name="guest_model_status"),
    path("search/", views.user_search, name="user_search"),
    # Diagnostics tab (own profile)
    path("profile/diagnostics/<str:game_type>/run/", views.run_diagnostics_start, name="run_diagnostics"),
    path("profile/diagnostics/run/<int:run_id>/status/", views.diagnostics_status, name="diagnostics_status"),
    path("profile/diagnostics/<str:game_type>/latest/", views.diagnostics_latest, name="diagnostics_latest"),
    # GDPR
    path("gdpr/", views.gdpr_portal, name="gdpr"),
    path("gdpr/export/", views.gdpr_export, name="gdpr_export"),
    path("gdpr/delete/", views.gdpr_delete, name="gdpr_delete"),
    # PayPal payout email
    path("profile/paypal-email/save/", views.save_paypal_email, name="save_paypal_email"),
    path("profile/paypal-email/delete/", views.delete_paypal_email, name="delete_paypal_email"),
    path("profile/country/", views.save_country, name="save_country"),
    # Email change
    path("profile/email/request-change/", views.request_email_change, name="request_email_change"),
    path("profile/email/confirm/<uidb64>/<token>/", views.confirm_email_change, name="confirm_email_change"),
    # Password change
    path("profile/password/change/", views.change_password, name="change_password"),
]
