"""관리자 수련현황 통합 조회. 목록과 상세의 기준키는 TrainingEnrollment다."""

from django.contrib import messages
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from apps.accounts.decorators import role_required
from apps.accounts.models import CounselorProfile, User, UserRole
from apps.counseling.cohort_reenrollment import (
    CohortReenrollmentError,
    cancel_training_enrollment,
    complete_training_enrollment,
    describe_cohort_reenrollment,
    enrollment_cancel_blockers,
    enrollment_cancel_policy_blockers,
    register_next_cohort,
)
from apps.counseling.models import (
    Case,
    CaseStatus,
    TrainingEnrollment,
    TrainingEnrollmentStatus,
)
from apps.counseling.training_certificate import get_training_certificate_approval_status
from apps.counseling.training_certificate_list import (
    valid_certificate_approval_enrollment_ids,
)
from apps.counseling.training_enrollment import (
    counselor_training_enrollments,
    resolve_legacy_counselor_training_enrollment,
    training_enrollment_cohorts,
)
from apps.counseling.training_progress import (
    format_counseling_experience_method_label,
    get_cohort_counselors_training_progress,
    get_counselor_training_progress,
)


def _parse_required_cohort(raw, cohorts: list[int]) -> int | None:
    """GET cohort. 없거나 잘못되면 최신 기수(내림차순 첫 값). 기수 목록이 비면 None."""
    if not cohorts:
        return None
    if raw in (None, ""):
        return cohorts[0]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return cohorts[0]
    if value <= 0:
        return cohorts[0]
    return value


def _list_display(progress: dict) -> dict:
    return {
        "intake_label": (
            f"{progress['intake_required_count']}/{progress['intake_completed_count']}건"
        ),
        "counseling_label": (
            f"{progress['counseling_assigned_count']}/"
            f"{progress['journal_completed_count']}시간"
        ),
        "counseling_method_label": format_counseling_experience_method_label(
            in_person_minutes=progress["counseling_in_person_minutes"],
            remote_minutes=progress["counseling_remote_minutes"],
            unknown_minutes=progress["counseling_unknown_minutes"],
        ),
        "termination_label": (
            f"{progress['termination_required_count']}/"
            f"{progress['termination_completed_count']}건"
        ),
        "supervision_label": (
            f"{progress['supervision_total_count']}/"
            f"{progress['supervision_attended_count']}회"
        ),
        "case_report_label": (
            f"{progress['case_report_submitted_count']}사례 완료"
        ),
        "public_presentation_label": (
            f"{progress['public_presentation_participation_count']}회"
        ),
        "training_time_label": progress["training_completed_label"],
        "supervision_attendance_percent": progress["supervision_attendance_percent"],
        "intake_done": (
            progress["intake_required_count"] > 0
            and progress["intake_completed_count"] >= progress["intake_required_count"]
        ),
        "counseling_done": (
            progress["counseling_assigned_count"] > 0
            and progress["journal_completed_count"]
            >= progress["counseling_assigned_count"]
        ),
        "termination_done": (
            progress["termination_required_count"] > 0
            and progress["termination_completed_count"]
            >= progress["termination_required_count"]
        ),
        "case_report_done": (
            progress["case_report_required_count"] > 0
            and progress["case_report_submitted_count"]
            >= progress["case_report_required_count"]
        ),
    }


def _empty_record_submission_summary() -> dict:
    return {
        "linked_count": 0,
        "submitted_count": 0,
        "unsubmitted_count": 0,
        "in_progress_count": 0,
        "closed_unsubmitted_count": 0,
        "other_unsubmitted_count": 0,
    }


def case_record_submission_kind(case) -> str:
    """사례 최종 제출 구분. 완료 여부는 records_submitted_at만 본다."""
    if case.records_submitted_at is not None:
        return "submitted"
    if case.status == CaseStatus.ACTIVE:
        return "in_progress"
    if case.status == CaseStatus.CLOSED:
        return "closed_unsubmitted"
    return "other_unsubmitted"


def case_record_submission_label(case) -> str:
    kind = case_record_submission_kind(case)
    if kind == "submitted":
        return "최종 제출 완료"
    if kind == "in_progress":
        return "상담 진행 중"
    if kind == "closed_unsubmitted":
        return "종결 · 미제출"
    return f"{case.get_status_display()} · 미제출"


def record_submission_summaries(enrollment_ids) -> dict:
    """선택한 Enrollment에 연결된 사례만 집계한다."""
    summaries = {
        enrollment_id: _empty_record_submission_summary()
        for enrollment_id in enrollment_ids
    }
    if not enrollment_ids:
        return summaries
    rows = (
        Case.objects.filter(training_enrollment_id__in=enrollment_ids)
        .values("training_enrollment_id")
        .annotate(
            linked_count=Count("pk"),
            submitted_count=Count(
                "pk",
                filter=Q(records_submitted_at__isnull=False),
            ),
            in_progress_count=Count(
                "pk",
                filter=Q(
                    records_submitted_at__isnull=True,
                    status=CaseStatus.ACTIVE,
                ),
            ),
            closed_unsubmitted_count=Count(
                "pk",
                filter=Q(
                    records_submitted_at__isnull=True,
                    status=CaseStatus.CLOSED,
                ),
            ),
        )
    )
    for row in rows:
        linked = int(row["linked_count"] or 0)
        submitted = int(row["submitted_count"] or 0)
        in_progress = int(row["in_progress_count"] or 0)
        closed_unsubmitted = int(row["closed_unsubmitted_count"] or 0)
        summaries[row["training_enrollment_id"]] = {
            "linked_count": linked,
            "submitted_count": submitted,
            "unsubmitted_count": linked - submitted,
            "in_progress_count": in_progress,
            "closed_unsubmitted_count": closed_unsubmitted,
            "other_unsubmitted_count": linked - submitted - in_progress - closed_unsubmitted,
        }
    return summaries


def enrollment_record_submission(enrollment) -> dict:
    """상세 화면용. 이 Enrollment의 사례와 제출 일시만 담는다."""
    cases = Case.objects.filter(training_enrollment_id=enrollment.pk).select_related(
        "client"
    )
    items = [
        {
            "case": case,
            "kind": case_record_submission_kind(case),
            "label": case_record_submission_label(case),
        }
        for case in cases
    ]
    summary = _empty_record_submission_summary()
    summary["linked_count"] = len(items)
    for item in items:
        if item["kind"] == "submitted":
            summary["submitted_count"] += 1
        elif item["kind"] == "in_progress":
            summary["in_progress_count"] += 1
        elif item["kind"] == "closed_unsubmitted":
            summary["closed_unsubmitted_count"] += 1
        else:
            summary["other_unsubmitted_count"] += 1
    summary["unsubmitted_count"] = summary["linked_count"] - summary["submitted_count"]
    return {"summary": summary, "cases": items}


def enrollment_record_submissions(enrollment_ids) -> dict:
    """선택한 Enrollment의 사례를 한 번에 읽는다. 다른 기수 사례는 넣지 않는다."""
    submissions = {enrollment_id: [] for enrollment_id in enrollment_ids}
    if not enrollment_ids:
        return submissions
    cases = Case.objects.filter(training_enrollment_id__in=enrollment_ids).select_related(
        "client"
    )
    for case in cases:
        bucket = submissions.get(case.training_enrollment_id)
        if bucket is None:
            continue
        bucket.append(
            {
                "case": case,
                "kind": case_record_submission_kind(case),
                "label": case_record_submission_label(case),
            }
        )
    return submissions


def legacy_training_enrollment_or_404(counselor):
    enrollment = resolve_legacy_counselor_training_enrollment(counselor)
    if enrollment is None:
        raise Http404("수련 기수를 찾을 수 없습니다.")
    return enrollment


def redirect_to_enrollment_training_progress(enrollment, *, url_name, request):
    target = reverse(url_name, kwargs={"enrollment_id": enrollment.pk})
    cohort = request.GET.get("cohort")
    if cohort:
        return redirect(f"{target}?cohort={cohort}")
    return redirect(target)


def render_enrollment_training_progress(request, enrollment, template):
    counselor = enrollment.counselor
    try:
        profile = counselor.counselor_profile
    except CounselorProfile.DoesNotExist:
        profile = None
    # 수련실적과 수련확인증 승인은 이 Enrollment만 본다.
    cancel_blockers = []
    show_cancel_button = False
    if template == "admin_panel/counselor_training_progress_detail.html":
        policy_blockers = enrollment_cancel_policy_blockers(enrollment)
        cancel_blockers = enrollment_cancel_blockers(enrollment)
        show_cancel_button = not policy_blockers
    return render(
        request,
        template,
        {
            "counselor": counselor,
            "profile": profile,
            "cohort": enrollment.cohort,
            "training_enrollment": enrollment,
            "training_progress": get_counselor_training_progress(
                counselor,
                training_enrollment=enrollment,
            ),
            "list_cohort": enrollment.cohort,
            "certificate_approval": get_training_certificate_approval_status(
                counselor,
                training_enrollment=enrollment,
            ),
            "counselor_enrollments": counselor_training_enrollments(counselor),
            "cancel_blockers": cancel_blockers,
            "show_cancel_button": show_cancel_button,
            "record_submission": (
                enrollment_record_submission(enrollment)
                if template == "admin_panel/counselor_training_progress_detail.html"
                else None
            ),
        },
    )


@role_required(UserRole.ADMIN)
def admin_training_progress(request):
    cohorts = training_enrollment_cohorts()
    selected_cohort = _parse_required_cohort(request.GET.get("cohort"), cohorts)
    rows = []
    if selected_cohort is not None:
        entries = get_cohort_counselors_training_progress(selected_cohort)
        enrollment_ids = [entry["enrollment"].pk for entry in entries]
        summaries = record_submission_summaries(enrollment_ids)
        submissions = enrollment_record_submissions(enrollment_ids)
        valid_approval_ids = valid_certificate_approval_enrollment_ids(entries)
        for entry in entries:
            rows.append(
                {
                    "counselor": entry["counselor"],
                    "profile": entry["profile"],
                    "enrollment": entry["enrollment"],
                    "progress": entry["progress"],
                    "display": _list_display(entry["progress"]),
                    "record_submission": summaries[entry["enrollment"].pk],
                    "record_cases": submissions[entry["enrollment"].pk],
                    "certificate_can_revoke": entry["enrollment"].pk in valid_approval_ids,
                }
            )

    return render(
        request,
        "admin_panel/training_progress.html",
        {
            "cohorts": cohorts,
            "selected_cohort": selected_cohort,
            "rows": rows,
            "counselors_count": len(rows),
        },
    )


@role_required(UserRole.ADMIN)
def admin_counselor_training_progress_detail(request, counselor_id):
    """기존 URL. 기수가 하나로 정해지면 Enrollment 상세로 보낸다."""
    counselor = get_object_or_404(
        User.objects.select_related("counselor_profile"),
        pk=counselor_id,
        role=UserRole.COUNSELOR,
    )
    enrollment = legacy_training_enrollment_or_404(counselor)
    return redirect_to_enrollment_training_progress(
        enrollment,
        url_name="admin_panel:enrollment_training_progress_detail",
        request=request,
    )


@role_required(UserRole.ADMIN)
def admin_enrollment_training_progress_detail(request, enrollment_id):
    enrollment = get_object_or_404(
        TrainingEnrollment.objects.select_related("counselor", "counselor__counselor_profile"),
        pk=enrollment_id,
        counselor__role=UserRole.COUNSELOR,
    )
    return render_enrollment_training_progress(
        request,
        enrollment,
        "admin_panel/counselor_training_progress_detail.html",
    )


@role_required(UserRole.ADMIN)
def admin_complete_training_enrollment(request, enrollment_id):
    """한 기수만 종료한다. 다른 기수와 상담기록은 바꾸지 않는다."""
    enrollment = get_object_or_404(
        TrainingEnrollment.objects.select_related("counselor"),
        pk=enrollment_id,
        counselor__role=UserRole.COUNSELOR,
    )
    if request.method == "POST":
        try:
            complete_training_enrollment(enrollment)
        except CohortReenrollmentError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, f"{enrollment.cohort}기 수련을 종료했습니다.")
    return redirect(
        "admin_panel:enrollment_training_progress_detail",
        enrollment_id=enrollment.pk,
    )


@role_required(UserRole.ADMIN)
def admin_cancel_training_enrollment(request, enrollment_id):
    """활동 이력이 없는 기수 등록만 취소한다. 다른 기수와 기록은 바꾸지 않는다."""
    enrollment = get_object_or_404(
        TrainingEnrollment.objects.select_related("counselor"),
        pk=enrollment_id,
        counselor__role=UserRole.COUNSELOR,
    )
    if request.method != "POST":
        return redirect(
            "admin_panel:enrollment_training_progress_detail",
            enrollment_id=enrollment.pk,
        )
    counselor_id = enrollment.counselor_id
    cohort = enrollment.cohort
    try:
        cancel_training_enrollment(enrollment, actor=request.user)
    except CohortReenrollmentError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect(
            "admin_panel:enrollment_training_progress_detail",
            enrollment_id=enrollment.pk,
        )
    messages.success(request, f"{cohort}기 등록을 취소했습니다.")
    remaining = TrainingEnrollment.objects.filter(counselor_id=counselor_id).order_by(
        "cohort"
    )
    active = remaining.filter(status=TrainingEnrollmentStatus.ACTIVE).first()
    target = active or remaining.first()
    if target is not None:
        return redirect(
            "admin_panel:enrollment_training_progress_detail",
            enrollment_id=target.pk,
        )
    return redirect("admin_panel:training_progress")


@role_required(UserRole.ADMIN)
def admin_counselor_cohort_reenrollment(request, counselor_id):
    """수련 기수를 등록한다. 이력이 없으면 승인된 프로필 기수로 최초 등록한다. GET은 확인만 한다."""
    counselor = get_object_or_404(
        User.objects.select_related("counselor_profile"),
        pk=counselor_id,
        role=UserRole.COUNSELOR,
    )
    preview = describe_cohort_reenrollment(counselor)
    errors = []
    if request.method == "POST":
        try:
            created = register_next_cohort(counselor, request.POST.get("cohort"))
        except CohortReenrollmentError as exc:
            errors = exc.messages
            preview = describe_cohort_reenrollment(counselor)
        else:
            messages.success(
                request, f"{created.cohort}기 수련 등록이 완료되었습니다."
            )
            return redirect(
                "admin_panel:enrollment_training_progress_detail",
                enrollment_id=created.pk,
            )
    return render(
        request,
        "admin_panel/cohort_reenrollment.html",
        {
            "counselor": counselor,
            "preview": preview,
            "errors": errors,
        },
    )
