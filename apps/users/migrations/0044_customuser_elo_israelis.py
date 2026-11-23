from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0043_usergamemodel_prepare_stage'),
    ]

    operations = [
        migrations.AddField(
            model_name='customuser',
            name='elo_israelis',
            field=models.IntegerField(db_default=1200, default=1200, help_text='ELO rating for Israelis games only.'),
        ),
    ]
