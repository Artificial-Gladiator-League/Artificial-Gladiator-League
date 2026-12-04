from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0047_customuser_is_instant_guest'),
    ]

    operations = [
        migrations.AddField(
            model_name='customuser',
            name='guest_logged_out_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
