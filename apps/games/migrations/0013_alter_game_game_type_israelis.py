from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('games', '0012_game_is_guest_game'),
    ]

    operations = [
        migrations.AlterField(
            model_name='game',
            name='game_type',
            field=models.CharField(choices=[('chess', 'Chess'), ('breakthrough', 'Breakthrough'), ('israelis', 'Israelis')], default='chess', max_length=20),
        ),
    ]
