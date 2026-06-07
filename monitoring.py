"""Monitoring stack: Prometheus + Grafana, deployed as two Helm charts.

Both UIs are exposed via NodePort for local minikube use. Grafana ships with
Prometheus pre-wired as the default datasource and the guestbook dashboard
provisioned on boot, so metrics flow straight into Grafana after `pulumi up`.
"""

import os

import pulumi
from pulumi_kubernetes.core.v1 import Namespace
from pulumi_kubernetes.helm.v3 import Release, ReleaseArgs, RepositoryOptsArgs
from pulumi_kubernetes.meta.v1 import ObjectMetaArgs

PROMETHEUS_REPO = "https://prometheus-community.github.io/helm-charts"
GRAFANA_REPO = "https://grafana.github.io/helm-charts"

# In-cluster service URL for Prometheus (release "prometheus" + chart's "-server").
PROMETHEUS_SVC_URL = "http://prometheus-server.monitoring.svc.cluster.local"

_DASHBOARD_FILE = os.path.join(
    os.path.dirname(__file__), "dashboards", "guestbook-dashboard.json"
)


def _load_dashboard() -> str:
    """Read the guestbook dashboard JSON so Grafana can provision it on boot."""
    with open(_DASHBOARD_FILE, "r", encoding="utf-8") as fh:
        return fh.read()


def deploy_monitoring(
    grafana_admin_user: str,
    grafana_admin_password: pulumi.Input,
    grafana_node_port: int,
    prometheus_node_port: int,
) -> dict:
    """Deploy Prometheus + Grafana into a dedicated `monitoring` namespace."""

    namespace = Namespace(
        "monitoring",
        metadata=ObjectMetaArgs(name="monitoring"),
    )
    ns_name = namespace.metadata.name

    # Prometheus. The chart's default scrape config already honours the
    # prometheus.io/scrape pod annotations, so no custom scrape config is needed.
    # Kept light for local use: no persistence, alertmanager, or pushgateway.
    prometheus = Release(
        "prometheus",
        ReleaseArgs(
            chart="prometheus",
            name="prometheus",
            namespace=ns_name,
            repository_opts=RepositoryOptsArgs(repo=PROMETHEUS_REPO),
            version="25.27.0",
            values={
                "server": {
                    "service": {
                        "type": "NodePort",
                        "nodePort": prometheus_node_port,
                    },
                    "persistentVolume": {"enabled": False},
                },
                "alertmanager": {"enabled": False},
                "prometheus-pushgateway": {"enabled": False},
            },
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    # Grafana, with Prometheus as the default datasource and the guestbook
    # dashboard provisioned from dashboards/guestbook-dashboard.json on boot.
    grafana = Release(
        "grafana",
        ReleaseArgs(
            chart="grafana",
            name="grafana",
            namespace=ns_name,
            repository_opts=RepositoryOptsArgs(repo=GRAFANA_REPO),
            version="8.5.1",
            values={
                "adminUser": grafana_admin_user,
                "adminPassword": grafana_admin_password,
                "service": {
                    "type": "NodePort",
                    "port": 80,
                    "nodePort": grafana_node_port,
                },
                "persistence": {"enabled": False},
                "datasources": {
                    "datasources.yaml": {
                        "apiVersion": 1,
                        "datasources": [
                            {
                                "name": "Prometheus",
                                "uid": "prometheus",
                                "type": "prometheus",
                                "access": "proxy",
                                "url": PROMETHEUS_SVC_URL,
                                "isDefault": True,
                            }
                        ],
                    }
                },
                "dashboardProviders": {
                    "dashboardproviders.yaml": {
                        "apiVersion": 1,
                        "providers": [
                            {
                                "name": "default",
                                "orgId": 1,
                                "folder": "Guestbook",
                                "type": "file",
                                "disableDeletion": False,
                                "editable": True,
                                "options": {
                                    "path": "/var/lib/grafana/dashboards/default"
                                },
                            }
                        ],
                    }
                },
                "dashboards": {
                    "default": {"guestbook": {"json": _load_dashboard()}},
                },
            },
        ),
        opts=pulumi.ResourceOptions(depends_on=[prometheus]),
    )

    return {
        "namespace": ns_name,
        "prometheus": prometheus,
        "grafana": grafana,
        "grafana_node_port": grafana_node_port,
        "prometheus_node_port": prometheus_node_port,
    }
