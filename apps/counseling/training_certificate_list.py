"""관리자 수련현황 목록의 수련확인증 버튼용 승인 유효성.

승인·취소 저장 규칙은 바꾸지 않는다. 목록은 선택 기수의 승인 이력을
일괄 조회하고, 취소되지 않은 승인이 있는 Enrollment만 기존 hash 규칙으로
현재 유효한 최종승인인지 확인한다.
"""

from __future__ import annotations

from collections import defaultdict

from django.db.models import Count, F, Q

from apps.accounts.models import SupervisorProfile
from apps.counseling.models import (
    Case,
    CasePresentationPost,
    CounselingMethod,
    SupervisionAttendance,
    SupervisionAttendanceStatus,
    SupervisionSessionStatus,
    TrainingCertificateApproval,
    TrainingCertificateApprovalRevocation,
)
from apps.counseling.training_certificate import (
    CERTIFICATE_SUPERVISOR_EXCLUDED_USER_IDS,
    _CASES_5PLUS_MIN_JOURNALS,
    _recognized_supervision_buckets,
    _write_supervision_buckets,
    certificate_date_for_counselor,
    current_certificate_hashes,
    recognized_supervision_credit,
)
from apps.counseling.training_progress import (
    TRAINING_CREDIT_MINUTES_PER_SESSION,
    _METHOD_UNKNOWN,
    _effective_method_expr,
    _fold_method_count_rows,
    _intake_submitted_exists,
    _method_fields_from_buckets,
    _supervision_effective_method_expr,
    _zero_method_minutes,
)
from apps.sessions_app.models import CounselingJournal


def valid_certificate_approval_enrollment_ids(entries) -> set:
    """현재 유효한 최종승인이 있는 Enrollment pk 집합."""
    if not entries:
        return set()
    enrollment_ids = [entry["enrollment"].pk for entry in entries]
    approvals_by_enrollment = _approvals_by_enrollment(enrollment_ids)
    revoked_ids = set(
        TrainingCertificateApprovalRevocation.objects.filter(
            approval__training_enrollment_id__in=enrollment_ids
        ).values_list("approval_id", flat=True)
    )
    candidates = []
    for entry in entries:
        enrollment = entry["enrollment"]
        rows = approvals_by_enrollment.get(enrollment.pk, [])
        if any(approval.pk not in revoked_ids for approval in rows):
            candidates.append(entry)
    if not candidates:
        return set()
    return _valid_ids_for_candidates(
        candidates,
        approvals_by_enrollment,
        revoked_ids,
    )


def _approvals_by_enrollment(enrollment_ids):
    grouped = defaultdict(list)
    rows = TrainingCertificateApproval.objects.filter(
        training_enrollment_id__in=enrollment_ids
    ).order_by("training_enrollment_id", "-approved_at", "-pk")
    for approval in rows:
        grouped[approval.training_enrollment_id].append(approval)
    return grouped


def _valid_ids_for_candidates(candidates, approvals_by_enrollment, revoked_ids):
    cohort = candidates[0]["enrollment"].cohort
    enrollment_ids = [entry["enrollment"].pk for entry in candidates]
    counselor_ids = [entry["counselor"].pk for entry in candidates]
    profile_ids = [
        entry["profile"].pk for entry in candidates if entry.get("profile") is not None
    ]
    intake_by_enrollment = _submitted_intake_minutes(enrollment_ids)
    journal_by_enrollment = _submitted_journal_minutes(enrollment_ids)
    cases_5plus = _cases_5plus_by_enrollment(enrollment_ids)
    posts_by_counselor = _own_case_post_counts(counselor_ids, cohort)
    present_counts = _present_method_counts_by_profile(profile_ids, cohort)
    supervisor_label, excluded_supervisor_label = _cohort_supervisor_labels(cohort)
    issued_on = certificate_date_for_counselor(candidates[0]["counselor"], cohort)

    valid_ids = set()
    for entry in candidates:
        enrollment = entry["enrollment"]
        counselor = entry["counselor"]
        progress = entry["progress"]
        recognized = _certificate_hash_context(
            counselor=counselor,
            enrollment=enrollment,
            progress=progress,
            intake=intake_by_enrollment.get(enrollment.pk) or _zero_method_minutes(),
            counseling=journal_by_enrollment.get(enrollment.pk) or _zero_method_minutes(),
            cases_5plus=cases_5plus.get(enrollment.pk, 0),
            post_count=posts_by_counselor.get(counselor.pk, 0),
            present_counts=present_counts.get(
                getattr(entry.get("profile"), "pk", None), {}
            ),
            supervisor_label=supervisor_label,
            issued_on=issued_on,
            supervision_credit="recognized",
        )
        duration = _certificate_hash_context(
            counselor=counselor,
            enrollment=enrollment,
            progress=progress,
            intake=intake_by_enrollment.get(enrollment.pk) or _zero_method_minutes(),
            counseling=journal_by_enrollment.get(enrollment.pk) or _zero_method_minutes(),
            cases_5plus=cases_5plus.get(enrollment.pk, 0),
            post_count=posts_by_counselor.get(counselor.pk, 0),
            present_counts=present_counts.get(
                getattr(entry.get("profile"), "pk", None), {}
            ),
            supervisor_label=supervisor_label,
            issued_on=issued_on,
            supervision_credit="duration",
        )
        approvals = approvals_by_enrollment.get(enrollment.pk, [])
        match = _latest_matching(
            approvals,
            current_certificate_hashes(
                counselor,
                recognized,
                excluded_supervisor_label=excluded_supervisor_label,
            ),
        )
        if match is None:
            match = _latest_matching(
                approvals,
                current_certificate_hashes(
                    counselor,
                    duration,
                    excluded_supervisor_label=excluded_supervisor_label,
                ),
            )
        if match is not None and match.pk not in revoked_ids:
            valid_ids.add(enrollment.pk)
    return valid_ids


def _latest_matching(approvals, hashes):
    hash_set = set(hashes or [])
    if not hash_set:
        return None
    for approval in approvals:
        if approval.content_hash in hash_set:
            return approval
    return None


def _certificate_hash_context(
    *,
    counselor,
    enrollment,
    progress,
    intake,
    counseling,
    cases_5plus,
    post_count,
    present_counts,
    supervisor_label,
    issued_on,
    supervision_credit,
):
    figures = dict(progress)
    supervision = {
        CounselingMethod.IN_PERSON: int(progress.get("supervision_in_person_minutes") or 0),
        CounselingMethod.REMOTE: int(progress.get("supervision_remote_minutes") or 0),
        _METHOD_UNKNOWN: int(progress.get("supervision_unknown_minutes") or 0),
    }
    figures.update(
        _method_fields_from_buckets(
            intake=intake,
            counseling=counseling,
            supervision=supervision,
        )
    )
    context = {
        "progress": figures,
        "counseling_cases_5plus_count": int(cases_5plus or 0),
        "own_case_supervision_posts": int(post_count or 0),
        "supervisor_label": supervisor_label,
        "issued_on": issued_on,
        "training_enrollment": enrollment,
    }
    if supervision_credit != "recognized":
        return context
    credit = recognized_supervision_credit(
        figures.get("supervision_attended_count"),
        post_count,
    )
    buckets, method_label, split_methods = _recognized_supervision_buckets(
        counselor,
        enrollment.cohort,
        credit,
        counts=present_counts,
    )
    _write_supervision_buckets(figures, buckets)
    credit["method_label"] = method_label
    credit["split_methods"] = split_methods
    context["supervision_credit_mode"] = "recognized"
    context["supervision_credit"] = credit
    context["progress"] = figures
    return context


def _submitted_intake_minutes(enrollment_ids):
    rows = (
        Case.objects.filter(
            training_enrollment_id__in=enrollment_ids,
            records_submitted_at__isnull=False,
        )
        .annotate(intake_submitted=_intake_submitted_exists())
        .filter(intake_submitted=True)
        .annotate(
            effective_method=_effective_method_expr(
                snapshot_field="intake_counseling_method",
                fallback_field="counseling_method",
            )
        )
        .values("training_enrollment_id", "effective_method")
        .annotate(total=Count("pk"))
    )
    return _minutes_by_enrollment(rows)


def _submitted_journal_minutes(enrollment_ids):
    rows = (
        CounselingJournal.objects.filter(
            case__training_enrollment_id__in=enrollment_ids,
            case__records_submitted_at__isnull=False,
            is_draft=False,
            counselor_id=F("case__counselor_id"),
        )
        .annotate(
            effective_method=_effective_method_expr(
                snapshot_field="counseling_method",
                fallback_field="case__counseling_method",
            )
        )
        .values("case__training_enrollment_id", "effective_method")
        .annotate(total=Count("pk"))
    )
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["case__training_enrollment_id"]].append(row)
    return {
        enrollment_id: _fold_method_count_rows(
            method_rows,
            method_key="effective_method",
            count_key="total",
            minutes_per=TRAINING_CREDIT_MINUTES_PER_SESSION,
        )
        for enrollment_id, method_rows in grouped.items()
    }


def _minutes_by_enrollment(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["training_enrollment_id"]].append(row)
    return {
        enrollment_id: _fold_method_count_rows(
            method_rows,
            method_key="effective_method",
            count_key="total",
            minutes_per=TRAINING_CREDIT_MINUTES_PER_SESSION,
        )
        for enrollment_id, method_rows in grouped.items()
    }


def _cases_5plus_by_enrollment(enrollment_ids):
    rows = (
        Case.objects.filter(
            training_enrollment_id__in=enrollment_ids,
            records_submitted_at__isnull=False,
        )
        .annotate(
            completed_journal_count=Count(
                "journals",
                filter=Q(journals__is_draft=False),
                distinct=True,
            )
        )
        .filter(completed_journal_count__gte=_CASES_5PLUS_MIN_JOURNALS)
        .values("training_enrollment_id")
        .annotate(total=Count("pk"))
    )
    return {row["training_enrollment_id"]: int(row["total"] or 0) for row in rows}


def _own_case_post_counts(counselor_ids, cohort):
    rows = (
        CasePresentationPost.objects.filter(
            author_id__in=counselor_ids,
            cohort=cohort,
        )
        .values("author_id")
        .annotate(total=Count("pk"))
    )
    return {row["author_id"]: int(row["total"] or 0) for row in rows}


def _present_method_counts_by_profile(profile_ids, cohort):
    if not profile_ids:
        return {}
    rows = (
        SupervisionAttendance.objects.filter(
            counselor_id__in=profile_ids,
            status=SupervisionAttendanceStatus.PRESENT,
            session__status=SupervisionSessionStatus.COMPLETED,
            session__cohort=cohort,
        )
        .annotate(effective_method=_supervision_effective_method_expr())
        .values("counselor_id", "effective_method")
        .annotate(total=Count("pk"))
    )
    grouped = defaultdict(dict)
    for row in rows:
        count = int(row["total"] or 0)
        if count:
            grouped[row["counselor_id"]][row["effective_method"]] = count
    return grouped


def _cohort_supervisor_labels(cohort):
    try:
        target = int(cohort)
    except (TypeError, ValueError):
        return "—", "—"
    current_names: list[str] = []
    excluded_names: list[str] = []
    current_seen: set[str] = set()
    excluded_seen: set[str] = set()
    profiles = SupervisorProfile.objects.select_related("user").order_by(
        "user__name",
        "user__email",
    )
    for supervisor in profiles:
        assigned: list[int] = []
        for value in supervisor.assigned_cohorts or []:
            try:
                assigned.append(int(value))
            except (TypeError, ValueError):
                continue
        if target not in assigned:
            continue
        name = (supervisor.user.name or "").strip()
        if not name:
            continue
        if name not in excluded_seen:
            excluded_seen.add(name)
            excluded_names.append(name)
        if (
            str(supervisor.user_id) in CERTIFICATE_SUPERVISOR_EXCLUDED_USER_IDS
            or name in current_seen
        ):
            continue
        current_seen.add(name)
        current_names.append(name)
    return _format_supervisor_names(current_names), _format_supervisor_names(excluded_names)


def _format_supervisor_names(names: list[str]) -> str:
    if not names:
        return "—"
    return ", ".join(f"{name} 교수" for name in names)
