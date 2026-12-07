import uuid

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('api', '0090_profile_free_week_claimed_at'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='FriendDuel',
            fields=[
                ('code', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('expires_at', models.DateTimeField()),
                ('subject', models.CharField(max_length=32)),
                ('difficulty', models.CharField(max_length=8)),
                ('questions', models.JSONField()),
                ('host_answers', models.JSONField(default=list)),
                ('guest_answers', models.JSONField(default=list)),
                ('guest_digest', models.CharField(blank=True, max_length=64)),
                ('host', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                           related_name='friend_duels', to=settings.AUTH_USER_MODEL)),
            ],
        ),
    ]
