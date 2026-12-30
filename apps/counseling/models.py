import uuid

from django.conf import settings
from django.db import IntegrityError, models
from django.utils import timezone

from apps.counseling.constants import (
    APPLICATION_COUNSELING_METHOD_CHOICES,
    TIME_SLOT_CHOICES,
    WEEKDAY_CHOICES,
    choice_labels,
    weekly_availability_lines as format_weekly_availability_lines,
)
from apps.scheduling.constants import DEFAULT_APPOINTMENT_DURATION_MINUTES
from apps.scheduling.models import InPersonCampus


class ApplicationStatus(models.TextChoices):
    RECEIVED = "RECEIVED", "접수"
    WAITING_MATCH = "WAITING_MATCH", "매칭대기"
    MATCHED = "MATCHED", "매칭완료"
    IN_PROGRESS = "IN_PROGRESS", "진행중"
    CLOSED = "CLOSED", "종결"
    CANCELLED = "CANCELLED", "취소"


class CaseStatus(models.TextChoices):
    ACTIVE = "ACTIVE", "개입중"
    ON_HOLD = "ON_HOLD", "휴지"
    CLOSED = "CLOSED", "종결"
    TRANSFERRED = "TRANSFERRED", "이관"


class CaseTerminationType(models.TextChoices):
    NORMAL = "NORMAL", "정상종결"
    EARLY = "EARLY", "조기종결"


class RiskLevel(models.TextChoices):
    LOW = "LOW", "낮음"
    MEDIUM = "MEDIUM", "보통"
    HIGH = "HIGH", "높음"


class CounselingMethod(models.TextChoices):
    IN_PERSON = "IN_PERSON", "대면"
    REMOTE = "REMOTE", "비대면"


class CounselingApplicationQuerySet(models.QuerySet):
    """상담 신청 조회 헬퍼"""

    def waiting_for_match(self):
        """상담사 미배정·접수/매칭대기 상태 신청"""
        return self.filter(
            status__in=[
                ApplicationStatus.RECEIVED,
                ApplicationStatus.WAITING_MATCH,
            ]
        )


class CounselingApplication(models.Model):
    objects = CounselingApplicationQuerySet.as_manager()

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="applications",
        verbose_name="내담자",
    )
    counseling_types = models.JSONField("상담 유형", default=list, blank=True)
    reason = models.TextField("주요 호소 문제")
    residence_region = models.CharField(
        "거주지역",
        max_length=200,
        blank=True,
        default="",
        help_text="국내: 시·도 단위 / 해외: 국가명 포함",
    )
    clinical_diagnosis = models.TextField(
        "병원 진단명",
        blank=True,
        default="",
    )
    current_medication = models.TextField(
        "복용 중인 약",
        blank=True,
        default="",
        help_text="관련 약물 없으면 '없음'",
    )
    occupation = models.CharField(
        "직업",
        max_length=100,
        blank=True,
        default="",
    )
    preferred_schedule = models.JSONField("희망 일정", default=dict, blank=True)
    counseling_method = models.CharField(
        "상담 방식",
        max_length=20,
        choices=APPLICATION_COUNSELING_METHOD_CHOICES,
        default=CounselingMethod.IN_PERSON,
    )
    status = models.CharField(
        "상태",
        max_length=20,
        choices=ApplicationStatus.choices,
        default=ApplicationStatus.WAITING_MATCH,
    )
    created_at = models.DateTimeField("신청일", default=timezone.now)
    updated_at = models.DateTimeField("수정일", auto_now=True)

    class Meta:
        verbose_name = "상담 신청"
        verbose_name_plural = "상담 신청"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "created_at"]),
        ]

    def available_weekday_label(self) -> str:
        schedule = self.preferred_schedule or {}
        return choice_labels(schedule.get("available_weekdays"), WEEKDAY_CHOICES)

    def available_time_slot_label(self) -> str:
        schedule = self.preferred_schedule or {}
        return choice_labels(schedule.get("available_time_slots"), TIME_SLOT_CHOICES)

    def weekly_availability_lines(self) -> list[str]:
        schedule = self.preferred_schedule or {}
        return format_weekly_availability_lines(schedule.get("weekly_availability"))

    def other_requests_text(self) -> str:
        schedule = self.preferred_schedule or {}
        value = schedule.get("other_requests") or ""
        if not isinstance(value, str):
            return ""
        return value

    def get_counseling_types_display(self, separator: str = ", ") -> str:
        raw = self.counseling_types
        if raw is None:
            return ""
        if isinstance(raw, str):
            return raw.strip()
        if isinstance(raw, (list, tuple)):
            return separator.join(
                str(item) for item in raw if item is not None and str(item).strip()
            )
        return str(raw)

    @property
    def counseling_type(self) -> str:
        """템플릿·레거시 호환용 (쉼표로 연결된 표시 문자열)."""
        return self.get_counseling_types_display()

    def __str__(self):
        return f"{self.client.name} - {self.counseling_type} ({self.get_status_display()})"


class Case(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.OneToOneField(
        CounselingApplication,
        on_delete=models.CASCADE,
        related_name="case",
        verbose_name="상담 신청",
    )
    client = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="client_cases",
        verbose_name="내담자",
    )
    counselor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="counselor_cases",
        verbose_name="상담사",
    )
    training_enrollment = models.ForeignKey(
        "counseling.TrainingEnrollment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cases",
        verbose_name="수련 단위",
    )
    case_number = models.CharField("사례번호", max_length=20, unique=True)
    status = models.CharField(
        "상태", max_length=20, choices=CaseStatus.choices, default=CaseStatus.ACTIVE
    )
    termination_type = models.CharField(
        "종결유형",
        max_length=20,
        choices=CaseTerminationType.choices,
        blank=True,
        default="",
        help_text="종결 상태일 때만 사용합니다. 종결되지 않은 사례에서는 저장 시 비워집니다.",
    )
    risk_level = models.CharField(
        "위험도", max_length=20, choices=RiskLevel.choices, default=RiskLevel.LOW
    )
    tags = models.JSONField("태그", default=list, blank=True)
    notes = models.TextField("메모", blank=True)
    zoom_meeting_url = models.URLField(
        "Zoom 회의 링크",
        max_length=2000,
        blank=True,
        help_text="상담 예약 시 Zoom API로 생성된 회의 URL(참가 링크)",
    )
    counseling_method = models.CharField(
        "상담 진행 방식",
        max_length=20,
        choices=CounselingMethod.choices,
        default=CounselingMethod.IN_PERSON,
    )
    default_in_person_campus = models.CharField(
        "기본 상담 장소",
        max_length=20,
        choices=InPersonCampus.choices,
        blank=True,
        default="",
        help_text=(
            "대면 사례에서 이후 예약에 사용할 기본 장소입니다. "
            "이미 생성된 예약은 바꾸지 않습니다. "
            "비대면 사례는 예약 처리에 사용하지 않습니다."
        ),
    )
    intake_counseling_method = models.CharField(
        "접수면접 진행 방식",
        max_length=20,
        choices=CounselingMethod.choices,
        null=True,
        blank=True,
        help_text="접수면접지 최초 제출 시점의 상담방식 스냅샷. 과거 데이터는 비어 있을 수 있습니다.",
    )
    total_sessions = models.PositiveIntegerField(
        "총 회기 수",
        default=10,
        help_text="상담사 매칭 시 설정하는 전체 상담 회기 수",
    )
    remaining_sessions = models.PositiveIntegerField(
        "남은 회기 수",
        default=10,
        help_text="상담일지 완료 시 1회씩 차감됩니다.",
    )
    day_of_cancel_count = models.PositiveIntegerField(
        "당일 취소 횟수",
        default=0,
        help_text="예약 당일 취소 요청이 누적된 횟수(3회 이상 시 조기 종결)",
    )
    opened_at = models.DateTimeField("개시일", default=timezone.now)
    closed_at = models.DateTimeField("종결일", null=True, blank=True)
    records_submitted_at = models.DateTimeField(
        "기록 최종 제출일",
        null=True,
        blank=True,
        help_text="상담사가 상담일지·종결기록지를 최종 제출한 시각. 값이 있으면 기록이 잠깁니다.",
    )
    records_submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="submitted_cases",
        verbose_name="기록 최종 제출자",
    )

    class Meta:
        verbose_name = "사례"
        verbose_name_plural = "사례"
        ordering = ["-opened_at"]
        indexes = [
            models.Index(fields=["counselor", "status"]),
        ]

    def __str__(self):
        return f"{self.case_number} - {self.client.name}"

    @property
    def sessions_label(self) -> str:
        return f"{self.remaining_sessions} / {self.total_sessions}"

    @property
    def records_submitted(self) -> bool:
        """기록 최종 제출 완료 여부 — 상담일지·종결기록지 잠금 기준."""
        return self.records_submitted_at is not None

    def save(self, *args, **kwargs):
        from django.db import IntegrityError

        if self.case_number:
            super().save(*args, **kwargs)
            return

        year = timezone.now().year
        prefix = f"CASE-{year}-"
        last_error = None
        for _ in range(8):
            last = (
                Case.objects.filter(case_number__startswith=prefix)
                .order_by("-case_number")
                .values_list("case_number", flat=True)
                .first()
            )
            if last:
                try:
                    seq = int(str(last).rsplit("-", 1)[-1]) + 1
                except ValueError:
                    seq = Case.objects.filter(case_number__startswith=prefix).count() + 1
            else:
                seq = 1
            self.case_number = f"{prefix}{seq:04d}"
            try:
                super().save(*args, **kwargs)
                return
            except IntegrityError as exc:
                last_error = exc
                self.case_number = ""
        if last_error:
            raise last_error
        super().save(*args, **kwargs)


class SessionCampusException(models.Model):
    """특정 회기만 사례 기본 장소와 다르게 예약할 때 쓰는 예외.

    예약이 없는 회기의 예정 장소다. 이미 만든 예약 행은 바꾸지 않는다.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(
        Case,
        on_delete=models.CASCADE,
        related_name="session_campus_exceptions",
        verbose_name="사례",
    )
    session_number = models.PositiveIntegerField("회기")
    in_person_campus = models.CharField(
        "상담 장소",
        max_length=20,
        choices=InPersonCampus.choices,
        blank=True,
        default="",
    )
    counseling_method = models.CharField(
        "상담 방식",
        max_length=20,
        choices=CounselingMethod.choices,
        blank=True,
        default="",
        help_text="비대면 예외일 때만 REMOTE. 장소만 다른 회기는 비워 둔다.",
    )
    updated_at = models.DateTimeField("수정일", auto_now=True)

    class Meta:
        verbose_name = "회기별 상담 장소 예외"
        verbose_name_plural = "회기별 상담 장소 예외"
        constraints = [
            models.UniqueConstraint(
                fields=["case", "session_number"],
                name="unique_case_session_campus_exception",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(counseling_method="REMOTE", in_person_campus="")
                    | (
                        models.Q(counseling_method="")
                        & models.Q(in_person_campus__in=["JONGNO", "GURO"])
                    )
                ),
                name="session_exception_method_matches_campus",
            ),
        ]

    def __str__(self):
        if self.counseling_method == CounselingMethod.REMOTE:
            return f"{self.case.case_number} {self.session_number}회기 비대면"
        return f"{self.case.case_number} {self.session_number}회기 {self.in_person_campus}"


class ChatMessage(models.Model):
    """사례별 1:1 실시간 채팅 메시지 (내담자 ↔ 담당 상담사)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(
        Case,
        on_delete=models.CASCADE,
        related_name="chat_messages",
        verbose_name="사례",
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sent_chat_messages",
        verbose_name="보낸 사람",
    )
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="received_chat_messages",
        verbose_name="받는 사람",
    )
    body = models.TextField("메시지", max_length=2000)
    is_read = models.BooleanField("읽음", default=False)
    created_at = models.DateTimeField("보낸 시간", auto_now_add=True)

    class Meta:
        verbose_name = "채팅 메시지"
        verbose_name_plural = "채팅 메시지"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["case", "created_at"]),
            models.Index(fields=["case", "recipient", "is_read"]),
        ]

    def __str__(self):
        preview = (self.body[:40] + "…") if len(self.body) > 40 else self.body
        return f"{self.case.case_number} — {self.sender.name}: {preview}"


class SessionScheduleChangeRequest(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(
        Case,
        on_delete=models.CASCADE,
        related_name="schedule_change_requests",
        verbose_name="사례",
    )
    session_number = models.PositiveIntegerField("회차")
    appointment = models.ForeignKey(
        "scheduling.Appointment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="schedule_change_requests",
        verbose_name="예약",
    )
    client = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="schedule_change_requests",
        verbose_name="내담자",
    )
    preferred_datetime = models.DateTimeField("희망 일시", null=True, blank=True)
    preferred_in_person_campus = models.CharField(
        "변경 희망 대면 장소",
        max_length=20,
        blank=True,
        default="",
        help_text="비어 있으면 기존 예약의 캠퍼스를 유지합니다. 구로로 적힌 경우에만 장소를 바꿉니다.",
    )
    message = models.TextField("요청 내용", blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "일정 변경 요청"
        verbose_name_plural = "일정 변경 요청"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.case.case_number} {self.session_number}회기 일정 변경"


def _presentation_post_upload_path(instance, filename: str) -> str:
    import os

    from django.utils.text import get_valid_filename

    basename = get_valid_filename(os.path.basename((filename or "").replace("\\", "/")))
    date_path = timezone.now().strftime("%Y/%m/%d")
    return f"presentation_board/{instance.cohort}/posts/{date_path}/{basename}"


def _presentation_comment_upload_path(instance, filename: str) -> str:
    import os

    from django.utils.text import get_valid_filename

    basename = get_valid_filename(os.path.basename((filename or "").replace("\\", "/")))
    date_path = timezone.now().strftime("%Y/%m/%d")
    cohort = instance.post.cohort if instance.post_id else 0
    return f"presentation_board/{cohort}/comments/{instance.post_id}/{date_path}/{basename}"


class CasePresentationPost(models.Model):
    """기수 사례발표 게시판 — 수퍼비전(사례발표)보고서 게시글."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    cohort = models.PositiveIntegerField("기수", db_index=True)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="case_presentation_posts",
        verbose_name="작성자",
    )
    case = models.ForeignKey(
        "counseling.Case",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="presentation_posts",
        verbose_name="담당 사례",
        help_text="사례보고서 수련실적에 연결할 담당 사례. 기존 글은 비어 있을 수 있습니다.",
    )
    title = models.CharField("제목", max_length=200)
    content = models.TextField("내용", blank=True)
    file = models.FileField(
        "첨부 파일",
        upload_to=_presentation_post_upload_path,
    )
    file_password_hash = models.CharField(
        "파일 다운로드 암호 해시",
        max_length=128,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "사례발표 게시글"
        verbose_name_plural = "사례발표 게시글"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.cohort}기 — {self.title}"

    @property
    def filename(self) -> str:
        import os

        if not self.file:
            return ""
        return os.path.basename(self.file.name.replace("\\", "/"))


class CasePresentationComment(models.Model):
    """사례발표 게시글 댓글 — 사례개념화보고서."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    post = models.ForeignKey(
        CasePresentationPost,
        on_delete=models.CASCADE,
        related_name="comments",
        verbose_name="게시글",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="case_presentation_comments",
        verbose_name="작성자",
    )
    content = models.TextField("내용", blank=True)
    file = models.FileField(
        "첨부 파일",
        upload_to=_presentation_comment_upload_path,
        blank=True,
    )
    file_password_hash = models.CharField(
        "파일 다운로드 암호 해시",
        max_length=128,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "사례발표 댓글"
        verbose_name_plural = "사례발표 댓글"
        ordering = ["created_at"]

    def __str__(self):
        return f"댓글 — {self.post.title}"

    @property
    def filename(self) -> str:
        import os

        if not self.file:
            return ""
        return os.path.basename(self.file.name.replace("\\", "/"))


class SupervisionSessionStatus(models.TextChoices):
    SCHEDULED = "SCHEDULED", "예정"
    COMPLETED = "COMPLETED", "완료"
    CANCELLED = "CANCELLED", "취소"


class SupervisionAttendanceStatus(models.TextChoices):
    UNCHECKED = "UNCHECKED", "미체크"
    PRESENT = "PRESENT", "출석"
    ABSENT = "ABSENT", "결석"


class SupervisionSession(models.Model):
    """기수 수퍼비전 회차. 출석률의 분모는 완료 회차만 사용한다."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    cohort = models.PositiveIntegerField("기수", db_index=True)
    session_number = models.PositiveIntegerField("회차")
    title = models.CharField("제목", max_length=200, blank=True, default="")
    scheduled_at = models.DateTimeField("일시")
    duration_minutes = models.PositiveIntegerField(
        "인정시간(분)",
        default=DEFAULT_APPOINTMENT_DURATION_MINUTES,
    )
    counseling_method = models.CharField(
        "진행 방식",
        max_length=20,
        choices=CounselingMethod.choices,
        null=True,
        blank=True,
        help_text="해당 수퍼비전 회차의 진행방식. 과거 데이터는 비어 있을 수 있습니다.",
    )
    status = models.CharField(
        "상태",
        max_length=20,
        choices=SupervisionSessionStatus.choices,
        default=SupervisionSessionStatus.SCHEDULED,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "수퍼비전 회차"
        verbose_name_plural = "수퍼비전 회차"
        ordering = ["cohort", "session_number", "scheduled_at"]
        indexes = [
            models.Index(fields=["cohort", "status"]),
        ]

    def __str__(self):
        label = self.title or f"{self.session_number}회차"
        return f"{self.cohort}기 {label}"


class SupervisionAttendance(models.Model):
    """수퍼비전 회차별 상담사 출석. 회차·상담사 조합은 하나다."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(
        SupervisionSession,
        on_delete=models.CASCADE,
        related_name="attendances",
        verbose_name="수퍼비전 회차",
    )
    counselor = models.ForeignKey(
        "accounts.CounselorProfile",
        on_delete=models.CASCADE,
        related_name="supervision_attendances",
        verbose_name="상담사",
    )
    status = models.CharField(
        "출석상태",
        max_length=20,
        choices=SupervisionAttendanceStatus.choices,
        default=SupervisionAttendanceStatus.UNCHECKED,
    )
    checked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="checked_supervision_attendances",
        verbose_name="출석 확인자",
    )
    checked_at = models.DateTimeField("출석 확인 시각", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "수퍼비전 출석"
        verbose_name_plural = "수퍼비전 출석"
        constraints = [
            models.UniqueConstraint(
                fields=["session", "counselor"],
                name="uniq_supervision_attendance_session_counselor",
            ),
        ]

    def __str__(self):
        return f"{self.session} — {self.counselor}"


class TrainingEnrollmentStatus(models.TextChoices):
    ACTIVE = "ACTIVE", "진행"
    COMPLETED = "COMPLETED", "완료"
    WITHDRAWN = "WITHDRAWN", "중단"


class TrainingEnrollment(models.Model):
    """상담사가 한 기수에서 수행하는 수련 단위."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    counselor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="training_enrollments",
        verbose_name="상담사",
    )
    cohort = models.PositiveIntegerField("기수")
    status = models.CharField(
        "상태",
        max_length=20,
        choices=TrainingEnrollmentStatus.choices,
        default=TrainingEnrollmentStatus.ACTIVE,
    )
    started_at = models.DateTimeField("시작일", null=True, blank=True)
    completed_at = models.DateTimeField("완료일", null=True, blank=True)
    active_slot = models.PositiveSmallIntegerField(
        "진행 슬롯",
        null=True,
        blank=True,
        help_text="진행 중일 때만 1 또는 2. 상담사당 진행 중 등록은 두 개까지다.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "수련 등록"
        verbose_name_plural = "수련 등록"
        ordering = ["counselor_id", "cohort"]
        constraints = [
            models.UniqueConstraint(
                fields=["counselor", "cohort"],
                name="uniq_training_enrollment_counselor_cohort",
            ),
            models.UniqueConstraint(
                fields=["counselor", "active_slot"],
                name="uniq_training_enrollment_counselor_active_slot",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status=TrainingEnrollmentStatus.ACTIVE,
                        active_slot__in=[1, 2],
                    )
                    | models.Q(
                        status=TrainingEnrollmentStatus.COMPLETED,
                        active_slot__isnull=True,
                    )
                    | models.Q(
                        status=TrainingEnrollmentStatus.WITHDRAWN,
                        active_slot__isnull=True,
                    )
                ),
                name="training_enrollment_active_slot_matches_status",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.status == TrainingEnrollmentStatus.ACTIVE:
            if self.active_slot not in (1, 2):
                self.active_slot = self._next_active_slot()
        else:
            self.active_slot = None
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "active_slot" not in update_fields:
            kwargs["update_fields"] = [*update_fields, "active_slot"]
        super().save(*args, **kwargs)

    def _next_active_slot(self) -> int:
        taken = set(
            TrainingEnrollment.objects.filter(
                counselor_id=self.counselor_id,
                status=TrainingEnrollmentStatus.ACTIVE,
            )
            .exclude(pk=self.pk)
            .values_list("active_slot", flat=True)
        )
        for slot in (1, 2):
            if slot not in taken:
                return slot
        raise IntegrityError("한 상담사의 진행 중 수련은 2개를 넘길 수 없습니다.")

    def __str__(self):
        return f"{self.counselor_id} {self.cohort}기"


class TrainingCertificateApproval(models.Model):
    """수련확인증 승인 이력. 재승인 때도 행을 지우지 않고 추가한다."""

    counselor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="training_certificate_approvals",
        verbose_name="상담사",
    )
    training_enrollment = models.ForeignKey(
        "counseling.TrainingEnrollment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="certificate_approvals",
        verbose_name="수련 단위",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="issued_training_certificate_approvals",
        verbose_name="승인자",
    )
    approved_role = models.CharField(
        "승인 당시 역할",
        max_length=20,
        blank=True,
        default="",
    )
    approved_at = models.DateTimeField("승인일시", auto_now_add=True)
    content_hash = models.CharField("내용 해시", max_length=64)

    class Meta:
        verbose_name = "수련확인증 승인"
        verbose_name_plural = "수련확인증 승인"
        ordering = ["-approved_at", "-id"]
        indexes = [
            models.Index(fields=["counselor", "approved_at"]),
        ]

    def __str__(self):
        return f"{self.counselor_id} {self.approved_at:%Y-%m-%d}"


class TrainingCertificateApprovalRevocation(models.Model):
    """수련확인증 승인 취소 이력. 승인 행은 지우거나 고치지 않는다."""

    approval = models.OneToOneField(
        TrainingCertificateApproval,
        on_delete=models.PROTECT,
        related_name="revocation",
        verbose_name="취소한 승인",
    )
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="revoked_training_certificate_approvals",
        verbose_name="취소자",
    )
    revoked_role = models.CharField(
        "취소 당시 역할",
        max_length=20,
        blank=True,
        default="",
    )
    revoked_at = models.DateTimeField("취소일시", auto_now_add=True)
    reason = models.TextField("취소 사유", blank=True, default="")

    class Meta:
        verbose_name = "수련확인증 승인 취소"
        verbose_name_plural = "수련확인증 승인 취소"
        ordering = ["-revoked_at", "-id"]

    def __str__(self):
        return f"{self.approval_id} {self.revoked_at:%Y-%m-%d}"
