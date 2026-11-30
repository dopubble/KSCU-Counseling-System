from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("counseling", "0069_training_enrollment_two_active"),
    ]

    operations = [
        migrations.AddField(
            model_name="sessionschedulechangerequest",
            name="preferred_in_person_campus",
            field=models.CharField(
                blank=True,
                default="",
                help_text="비어 있으면 기존 예약의 캠퍼스를 유지합니다. 구로로 적힌 경우에만 장소를 바꿉니다.",
                max_length=20,
                verbose_name="변경 희망 대면 장소",
            ),
        ),
    ]
