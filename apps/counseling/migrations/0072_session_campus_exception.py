"""회기별 상담 장소 예외.

빈 테이블만 추가한다. 사례 기본 장소와 기존 예약의 캠퍼스는 바꾸지 않는다.
"""

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("counseling", "0071_case_default_in_person_campus"),
    ]

    operations = [
        migrations.CreateModel(
            name="SessionCampusException",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("session_number", models.PositiveIntegerField(verbose_name="회기")),
                (
                    "in_person_campus",
                    models.CharField(
                        choices=[("JONGNO", "종로캠퍼스"), ("GURO", "구로캠퍼스")],
                        max_length=20,
                        verbose_name="상담 장소",
                    ),
                ),
                (
                    "updated_at",
                    models.DateTimeField(auto_now=True, verbose_name="수정일"),
                ),
                (
                    "case",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="session_campus_exceptions",
                        to="counseling.case",
                        verbose_name="사례",
                    ),
                ),
            ],
            options={
                "verbose_name": "회기별 상담 장소 예외",
                "verbose_name_plural": "회기별 상담 장소 예외",
            },
        ),
        migrations.AddConstraint(
            model_name="sessioncampusexception",
            constraint=models.UniqueConstraint(
                fields=("case", "session_number"),
                name="unique_case_session_campus_exception",
            ),
        ),
    ]
