from django.urls import path

from apps.counseling import (
    views_admin_training_progress,
    views_supervision,
    views_training_certificate,
)

from . import views

app_name = "admin_panel"

urlpatterns = [
    path("dashboard/", views.admin_dashboard, name="dashboard"),
    path("matching/", views.matching_list, name="matching_list"),
    path(
        "counseling-management/",
        views.counseling_management,
        name="counseling_management",
    ),
    path("applications/", views.application_list, name="application_list"),
    path("cases/", views.case_list, name="case_list"),
    path("statistics/", views.statistics, name="statistics"),
    path("cancel-pending/", views.cancel_pending_list, name="cancel_pending_list"),
    path("appointments/calendar/", views.appointment_calendar, name="appointment_calendar"),
    path(
        "appointments/calendar/events/",
        views.appointment_calendar_events,
        name="appointment_calendar_events",
    ),
    path("counselors/", views.counselor_list, name="counselor_list"),
    path(
        "counselors/<uuid:counselor_id>/cohort-reenrollment/",
        views_admin_training_progress.admin_counselor_cohort_reenrollment,
        name="counselor_cohort_reenrollment",
    ),
    path(
        "training-progress/",
        views_admin_training_progress.admin_training_progress,
        name="training_progress",
    ),
    path(
        "training-progress/counselors/<uuid:counselor_id>/",
        views_admin_training_progress.admin_counselor_training_progress_detail,
        name="counselor_training_progress_detail",
    ),
    path(
        "training-progress/enrollments/<uuid:enrollment_id>/",
        views_admin_training_progress.admin_enrollment_training_progress_detail,
        name="enrollment_training_progress_detail",
    ),
    path(
        "training-progress/enrollments/<uuid:enrollment_id>/complete/",
        views_admin_training_progress.admin_complete_training_enrollment,
        name="enrollment_complete",
    ),
    path(
        "training-progress/enrollments/<uuid:enrollment_id>/cancel/",
        views_admin_training_progress.admin_cancel_training_enrollment,
        name="enrollment_cancel",
    ),
    path(
        "training-progress/enrollments/<uuid:enrollment_id>/certificate/status/",
        views_training_certificate.admin_enrollment_training_certificate_status,
        name="enrollment_training_certificate_status",
    ),
    path(
        "training-progress/enrollments/<uuid:enrollment_id>/certificate/",
        views_training_certificate.admin_enrollment_training_certificate,
        name="enrollment_training_certificate",
    ),
    path(
        "training-progress/enrollments/<uuid:enrollment_id>/certificate/approve/",
        views_training_certificate.admin_approve_enrollment_training_certificate,
        name="enrollment_training_certificate_approve",
    ),
    path(
        "training-progress/enrollments/<uuid:enrollment_id>/certificate/revoke/",
        views_training_certificate.admin_revoke_enrollment_training_certificate,
        name="enrollment_training_certificate_revoke",
    ),
    path(
        "counselors/<uuid:counselor_id>/training-certificate/",
        views_training_certificate.admin_counselor_training_certificate,
        name="counselor_training_certificate",
    ),
    path(
        "training-progress/counselors/<uuid:counselor_id>/certificate/approve/",
        views_training_certificate.admin_approve_training_certificate,
        name="counselor_training_certificate_approve",
    ),
    path(
        "training-progress/counselors/<uuid:counselor_id>/certificate/revoke/",
        views_training_certificate.admin_revoke_training_certificate,
        name="counselor_training_certificate_revoke",
    ),
    path(
        "supervision/",
        views_supervision.admin_supervision_cohorts,
        name="supervision_cohorts",
    ),
    path(
        "supervision/<int:cohort>/",
        views_supervision.admin_supervision_sessions,
        name="supervision_sessions",
    ),
    path(
        "supervision/<int:cohort>/sessions/new/",
        views_supervision.admin_supervision_session_create,
        name="supervision_session_create",
    ),
    path(
        "supervision/sessions/<uuid:pk>/edit/",
        views_supervision.admin_supervision_session_edit,
        name="supervision_session_edit",
    ),
    path(
        "supervision/sessions/<uuid:pk>/delete/",
        views_supervision.admin_supervision_session_delete,
        name="supervision_session_delete",
    ),
    path(
        "supervision/sessions/<uuid:pk>/",
        views_supervision.admin_supervision_attendance,
        name="supervision_attendance",
    ),
    path("consents/", views.consent_submissions, name="consent_submissions"),
]
