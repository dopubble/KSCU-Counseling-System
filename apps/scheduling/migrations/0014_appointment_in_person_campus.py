from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("scheduling", "0013_remotezoomschedulingsettings_licensed_hosts"),
    ]

    operations = [
        migrations.AddField(
            model_name="appointment",
            name="in_person_campus",
            field=models.CharField(
                blank=True,
                choices=[("JONGNO", "종로캠퍼스"), ("GURO", "구로캠퍼스")],
                default="JONGNO",
                help_text="대면 예약의 캠퍼스. 비어 있으면 종로캠퍼스입니다. 비대면 예약에는 사용하지 않습니다.",
                max_length=20,
                verbose_name="대면 상담 장소",
            ),
        ),
    ]
