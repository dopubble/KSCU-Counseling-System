"""예약에 선택적 상담방식 필드를 추가한다.

기존 예약은 빈 값으로 두고 사례 기본 상담방식을 따른다. 일괄 수정은 하지 않는다.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("scheduling", "0016_appointment_place_display_name"),
    ]

    operations = [
        migrations.AddField(
            model_name="appointment",
            name="counseling_method",
            field=models.CharField(
                blank=True,
                db_index=True,
                default="",
                help_text=(
                    "비어 있으면 사례 기본 상담방식을 따릅니다. "
                    "회기별 비대면 예외로 만든 예약만 REMOTE를 저장합니다."
                ),
                max_length=20,
                verbose_name="상담 방식",
            ),
        ),
    ]
