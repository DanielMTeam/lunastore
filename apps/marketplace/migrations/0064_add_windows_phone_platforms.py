from django.db import migrations


def add_windows_phone_platforms(apps, schema_editor):
    Platform = apps.get_model("marketplace", "Platform")
    platforms = Platform.objects.using(schema_editor.connection.alias)
    for code, name in (
        ("windows_phone_7", "Windows Phone 7"),
        ("windows_phone_7_5", "Windows Phone 7.5"),
        ("windows_phone_8", "Windows Phone 8"),
        ("windows_phone_8_1", "Windows Phone 8.1"),
        ("windows_10_mobile", "Windows 10 Mobile"),
    ):
        platforms.get_or_create(code=code, defaults={"name": name})


class Migration(migrations.Migration):
    dependencies = [("marketplace", "0063_backfill_distribution_platforms")]

    # Keep platform associations when rolling back.
    operations = [migrations.RunPython(add_windows_phone_platforms, migrations.RunPython.noop)]
