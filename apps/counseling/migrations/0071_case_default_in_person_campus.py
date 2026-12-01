"""사례별 기본 대면 장소.

기존 대면 사례는 종로로 둔다. 예약의 캠퍼스 값은 바꾸지 않는다.
구로 예약이 있어도 사례 기본 장소를 구로로 추정하지 않는다.
"""

from django.db import migrations, models


def set_existing_in_person_default_campus(apps, schema_editor):
    Case = apps.get_model("counseling", "Case")
    Case.objects.filter(
        counseling_method="IN_PERSON",
        default_in_person_campus="",
    ).update(default_in_person_campus="JONGNO")


class Migration(migrations.Migration):

    dependencies = [
        ("counseling", "0070_schedule_change_in_person_campus"),
    ]

    operations = [
        migrations.AddField(
            model_name="case",
            name="default_in_person_campus",
            field=models.CharField(
                blank=True,
                choices=[("JONGNO", "종로캠퍼스"), ("GURO", "구로캠퍼스")],
                default="",
                help_text=(
                    "대면 사례에서 이후 예약에 사용할 기본 장소입니다. "
                    "이미 생성된 예약은 바꾸지 않습니다. "
                    "비대면 사례는 예약 처리에 사용하지 않습니다."
                ),
                max_length=20,
                verbose_name="기본 상담 장소",
            ),
        ),
        migrations.RunPython(
            set_existing_in_person_default_campus,
            migrations.RunPython.noop,
        ),
    ]
