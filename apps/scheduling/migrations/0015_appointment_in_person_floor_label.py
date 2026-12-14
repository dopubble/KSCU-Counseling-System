from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("scheduling", "0014_appointment_in_person_campus"),
    ]

    operations = [
        migrations.AddField(
            model_name="appointment",
            name="in_person_floor_label",
            field=models.CharField(
                blank=True,
                choices=[("FLOOR_1", "1층"), ("B1", "B1")],
                default="",
                help_text="구로캠퍼스 대면 예약의 화면 표시에만 사용합니다. 실제 상담 장소와 예약 정원은 바꾸지 않습니다.",
                max_length=20,
                verbose_name="상담 장소 세부 표시",
            ),
        ),
    ]
