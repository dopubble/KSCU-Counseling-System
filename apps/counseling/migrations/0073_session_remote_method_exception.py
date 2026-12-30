"""회기 예외에 비대면 상담방식을 둘 수 있게 한다.

기존 장소 예외 행은 상담방식을 비워 둔다. 기존 예약 데이터는 바꾸지 않는다.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("counseling", "0072_session_campus_exception"),
    ]

    operations = [
        migrations.AddField(
            model_name="sessioncampusexception",
            name="counseling_method",
            field=models.CharField(
                blank=True,
                choices=[("IN_PERSON", "대면"), ("REMOTE", "비대면")],
                default="",
                help_text="비대면 예외일 때만 REMOTE. 장소만 다른 회기는 비워 둔다.",
                max_length=20,
                verbose_name="상담 방식",
            ),
        ),
        migrations.AlterField(
            model_name="sessioncampusexception",
            name="in_person_campus",
            field=models.CharField(
                blank=True,
                choices=[("JONGNO", "종로캠퍼스"), ("GURO", "구로캠퍼스")],
                default="",
                max_length=20,
                verbose_name="상담 장소",
            ),
        ),
        migrations.AddConstraint(
            model_name="sessioncampusexception",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(counseling_method="REMOTE", in_person_campus="")
                    | (
                        models.Q(counseling_method="")
                        & models.Q(in_person_campus__in=["JONGNO", "GURO"])
                    )
                ),
                name="session_exception_method_matches_campus",
            ),
        ),
    ]
