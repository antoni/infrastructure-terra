# Sets up GlitchTip for the terra feed workers, idempotently (run with ./manage.py shell; playbooks/terra_backend_host.yml).
# Input (environment): GT_ADMIN_EMAIL and GT_ADMIN_PASSWORD, the superuser who owns the organisation (created when
# missing; the password is used only then); GT_FEEDS, JSON {feed id: poll interval
# in seconds}; GT_NTFY_URL, an ntfy topic URL for alerts, optional. Prints one line: TERRA_GLITCHTIP <json> with the
# project's DSN key and id, each feed's heartbeat endpoint, and whether anything was created.
import json
import os

from apps.alerts.models import AlertRecipient, ProjectAlert
from apps.organizations_ext.models import Organization
from apps.projects.models import Project, ProjectKey
from apps.teams.models import Team
from apps.uptime.constants import MonitorType
from apps.uptime.models import Monitor
from apps.users.models import User

created = []
admin = User.objects.filter(email=os.environ["GT_ADMIN_EMAIL"]).first()
if admin is None:
    admin = User.objects.create_superuser(email=os.environ["GT_ADMIN_EMAIL"], password=os.environ["GT_ADMIN_PASSWORD"])
    created.append("superuser")
org = Organization.objects.filter(slug="terra").first()
if org is None:
    org = Organization.objects.create(name="terra", slug="terra")
    created.append("organization")
if not org.users.filter(pk=admin.pk).exists():
    org.add_user(admin)
    created.append("owner")
project = Project.objects.filter(organization=org, name="feed-workers").first()
if project is None:
    project = Project.objects.create(organization=org, name="feed-workers", platform="go")
    created.append("project")
team = Team.objects.filter(organization=org, slug="ops").first()
if team is None:
    team = Team.objects.create(organization=org, slug="ops")
    created.append("team")
member = org.organization_users.get(user=admin)
if not team.members.filter(pk=member.pk).exists():
    team.members.add(member)
    created.append("team member")
if not team.projects.filter(pk=project.pk).exists():
    team.projects.add(project)
    created.append("team project")
key = ProjectKey.objects.filter(project=project).first() or ProjectKey.objects.create(project=project)

# One rule: the first event of a new or reopened issue, and every uptime state change, to the team by mail and,
# when given, to ntfy.
alert = ProjectAlert.objects.filter(project=project, name="feed alerts").first()
if alert is None:
    alert = ProjectAlert.objects.create(project=project, name="feed alerts", timespan_minutes=1, quantity=1, uptime=True)
    created.append("alert")
if not AlertRecipient.objects.filter(alert=alert, recipient_type="email").exists():
    AlertRecipient.objects.create(alert=alert, recipient_type="email")
    created.append("mail recipient")
ntfy = os.environ.get("GT_NTFY_URL", "")
AlertRecipient.objects.filter(alert=alert, recipient_type="ntfy").exclude(url=ntfy).delete()
if ntfy and not AlertRecipient.objects.filter(alert=alert, recipient_type="ntfy", url=ntfy).exists():
    AlertRecipient.objects.create(alert=alert, recipient_type="ntfy", url=ntfy)
    created.append("ntfy recipient")

# A heartbeat monitor per polled feed, its interval twice the poll interval (docs/avalanche.md, G1 step 3).
heartbeats = {}
for feed, poll in sorted(json.loads(os.environ["GT_FEEDS"]).items()):
    name = f"{feed} feed"
    m = Monitor.objects.filter(organization=org, name=name).first()
    if m is None:
        m = Monitor(organization=org, project=project, name=name, monitor_type=MonitorType.HEARTBEAT)
        created.append(f"monitor {feed}")
    if m.interval != 2 * int(poll) or m.monitor_type != MonitorType.HEARTBEAT or m.project_id != project.pk:
        m.interval, m.monitor_type, m.project = 2 * int(poll), MonitorType.HEARTBEAT, project
        m.save()
        if f"monitor {feed}" not in created:
            created.append(f"monitor {feed} interval")
    heartbeats[feed] = str(m.endpoint_id)

print("TERRA_GLITCHTIP " + json.dumps({"key": key.public_key_hex, "project": project.id,
                                       "heartbeats": heartbeats, "created": created}))
