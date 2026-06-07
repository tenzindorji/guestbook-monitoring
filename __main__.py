"""Pulumi entry point: Guestbook app + Prometheus/Grafana monitoring on minikube.

Run with `pulumi up`. The guestbook frontend and both monitoring UIs are
exposed via NodePort so everything works on a local minikube cluster.
Prometheus scrapes the guestbook's exporter sidecars (Apache + Redis) and
Grafana ships with a pre-provisioned "Guestbook" dashboard. See README.md.
"""

import pulumi

from guestbook import deploy_guestbook
from monitoring import deploy_monitoring

config = pulumi.Config()
grafana_admin_user = config.get("grafanaAdminUser") or "admin"
grafana_admin_password = config.get("grafanaAdminPassword") or "admin"
grafana_node_port = config.get_int("grafanaNodePort") or 32000
prometheus_node_port = config.get_int("prometheusNodePort") or 30090
frontend_node_port = config.get_int("frontendNodePort") or 31000

# 1. The guestbook app (frontend + redis) with metrics exporter sidecars.
gb = deploy_guestbook(frontend_node_port)

# 2. The monitoring stack (Prometheus + Grafana) into the `monitoring` ns.
mon = deploy_monitoring(
    grafana_admin_user=grafana_admin_user,
    grafana_admin_password=grafana_admin_password,
    grafana_node_port=grafana_node_port,
    prometheus_node_port=prometheus_node_port,
)

# --------------------------------------------------------------------- outputs
pulumi.export("namespace", mon["namespace"])
pulumi.export("guestbookNodePort", frontend_node_port)
pulumi.export("grafanaNodePort", grafana_node_port)
pulumi.export("grafanaAdminUser", grafana_admin_user)
pulumi.export("grafanaAdminPassword", pulumi.Output.secret(grafana_admin_password))
pulumi.export("prometheusNodePort", prometheus_node_port)

pulumi.export(
    "notes",
    "Open the services on minikube with: "
    f"`minikube service frontend --url` (Guestbook, NodePort {frontend_node_port}), "
    f"`minikube service grafana -n monitoring --url` (Grafana, NodePort "
    f"{grafana_node_port}), and `minikube service prometheus-server -n monitoring "
    f"--url` (Prometheus, NodePort {prometheus_node_port}). "
    "Or browse http://$(minikube ip):<nodePort>.",
)
