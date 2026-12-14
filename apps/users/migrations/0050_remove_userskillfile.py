from django.db import migrations


class Migration(migrations.Migration):
    """Drop the SKILL.md / zip upload table. Run `purge_legacy_skill_files` first to remove the files on disk."""

    dependencies = [
        ("users", "0049_gladiator_name_provider_skill_files"),
    ]

    operations = [
        migrations.DeleteModel(name="UserSkillFile"),
    ]
