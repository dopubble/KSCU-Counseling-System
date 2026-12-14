from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("scheduling", "0015_appointment_in_person_floor_label"),
    ]

    operations = [
        migrations.AlterField(
            model_name="appointment",
            name="in_person_floor_label",
            field=models.CharField(
                blank=True,
                default="",
                help_text=(
                    "화면에 표시되는 상담 장소만 변경됩니다. "
                    "실제 예약 장소 및 예약 가능 여석에는 영향을 주지 않습니다. "
                    "미입력 시 기존 상담 장소가 표시됩니다."
                ),
                max_length=20,
                verbose_name="상담 장소 표시명",
            ),
        ),
    ]
