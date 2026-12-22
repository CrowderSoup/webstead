from django.db import migrations


def set_strava_source(apps, schema_editor):
    """Mark posts the Strava importer made with the activity they came from."""
    Post = apps.get_model("blog", "Post")
    StravaActivity = apps.get_model("strava_integration", "StravaActivity")
    links = StravaActivity.objects.values_list("post_id", "strava_activity_id")
    for post_id, activity_id in links.iterator():
        url = f"https://www.strava.com/activities/{activity_id}" if activity_id.isdigit() else ""
        Post.objects.filter(pk=post_id).update(source="strava", source_id=activity_id, source_url=url)


class Migration(migrations.Migration):

    dependencies = [
        ("blog", "0022_post_project_source_and_kinds"),
        ("strava_integration", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(set_strava_source, migrations.RunPython.noop),
    ]
