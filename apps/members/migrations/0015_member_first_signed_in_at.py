from django.db import migrations, models
from django.db.models import OuterRef, Subquery


def backfill(apps, schema_editor):
    """Set only first_signed_in_at, from each member's earliest MemberSession.created_at. Members with no session stay null."""
    Member = apps.get_model("members", "Member")
    MemberSession = apps.get_model("members", "MemberSession")
    earliest = (
        MemberSession.objects.filter(member_id=OuterRef("pk")).order_by("created_at").values("created_at")[:1]
    )
    # QuerySet.update writes just this column: updated_at (auto_now) and every other field are left alone.
    Member.objects.filter(pk__in=MemberSession.objects.values("member_id")).update(first_signed_in_at=Subquery(earliest))


class Migration(migrations.Migration):

    dependencies = [
        ('members', '0014_member_username_confirmed_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='member',
            name='first_signed_in_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
