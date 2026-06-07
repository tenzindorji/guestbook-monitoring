"""Guestbook app: Redis leader/follower + PHP/Apache frontend, in `default`.

Two exporter sidecars give Prometheus real guestbook metrics to scrape:

  * apache_exporter on the frontend  -> HTTP traffic (requests/s, bytes/s)
  * redis_exporter   on each redis   -> command rate, clients, memory

Every metrics-bearing pod carries `prometheus.io/scrape` annotations, which
Prometheus' default `kubernetes-pods` job picks up automatically.
"""

import pulumi
from pulumi_kubernetes.apps.v1 import Deployment, DeploymentSpecArgs
from pulumi_kubernetes.core.v1 import (
    Service,
    ServiceSpecArgs,
    ServicePortArgs,
    ContainerArgs,
    ContainerPortArgs,
    EnvVarArgs,
    PodSpecArgs,
    PodTemplateSpecArgs,
    ResourceRequirementsArgs,
)
from pulumi_kubernetes.meta.v1 import LabelSelectorArgs, ObjectMetaArgs

# Pinned images for reproducibility on a local cluster.
REDIS_IMAGE = "redis:6.0.5"
FRONTEND_IMAGE = "gcr.io/google-samples/gb-frontend:v5"
REDIS_EXPORTER_IMAGE = "oliver006/redis_exporter:v1.62.0"
APACHE_EXPORTER_IMAGE = "lusotycoon/apache-exporter:v1.0.0"

REDIS_EXPORTER_PORT = 9121
APACHE_EXPORTER_PORT = 9117


def _scrape_annotations(port: int) -> dict:
    """Annotations consumed by Prometheus' default `kubernetes-pods` job."""
    return {
        "prometheus.io/scrape": "true",
        "prometheus.io/port": str(port),
        "prometheus.io/path": "/metrics",
    }


def _redis_exporter() -> ContainerArgs:
    """Sidecar that reads the local redis over localhost and exposes /metrics."""
    return ContainerArgs(
        name="redis-exporter",
        image=REDIS_EXPORTER_IMAGE,
        env=[EnvVarArgs(name="REDIS_ADDR", value="redis://localhost:6379")],
        ports=[ContainerPortArgs(name="metrics", container_port=REDIS_EXPORTER_PORT)],
        resources=ResourceRequirementsArgs(
            requests={"cpu": "25m", "memory": "32Mi"},
            limits={"cpu": "100m", "memory": "64Mi"},
        ),
    )


def deploy_guestbook(frontend_node_port: int) -> dict:
    """Deploy redis (leader + followers) and the frontend into `default`."""

    # ----------------------------------------------------------- redis leader
    redis_leader_labels = {"app": "redis", "role": "leader", "tier": "backend"}
    Deployment(
        "redis-leader",
        metadata=ObjectMetaArgs(name="redis-leader"),
        spec=DeploymentSpecArgs(
            replicas=1,
            selector=LabelSelectorArgs(match_labels=redis_leader_labels),
            template=PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(
                    labels=redis_leader_labels,
                    annotations=_scrape_annotations(REDIS_EXPORTER_PORT),
                ),
                spec=PodSpecArgs(
                    containers=[
                        ContainerArgs(
                            name="redis-leader",
                            image=REDIS_IMAGE,
                            ports=[ContainerPortArgs(container_port=6379)],
                            resources=ResourceRequirementsArgs(
                                requests={"cpu": "100m", "memory": "100Mi"},
                            ),
                        ),
                        _redis_exporter(),
                    ],
                ),
            ),
        ),
    )
    Service(
        "redis-leader",
        metadata=ObjectMetaArgs(name="redis-leader", labels=redis_leader_labels),
        spec=ServiceSpecArgs(
            ports=[ServicePortArgs(port=6379, target_port=6379)],
            selector=redis_leader_labels,
        ),
    )

    # --------------------------------------------------------- redis follower
    redis_follower_labels = {"app": "redis", "role": "follower", "tier": "backend"}
    Deployment(
        "redis-follower",
        metadata=ObjectMetaArgs(name="redis-follower"),
        spec=DeploymentSpecArgs(
            replicas=2,
            selector=LabelSelectorArgs(match_labels=redis_follower_labels),
            template=PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(
                    labels=redis_follower_labels,
                    annotations=_scrape_annotations(REDIS_EXPORTER_PORT),
                ),
                spec=PodSpecArgs(
                    containers=[
                        ContainerArgs(
                            name="redis-follower",
                            image=REDIS_IMAGE,
                            # Replicate from the leader service (resolved via DNS).
                            command=["redis-server"],
                            args=["--replicaof", "redis-leader", "6379"],
                            ports=[ContainerPortArgs(container_port=6379)],
                            resources=ResourceRequirementsArgs(
                                requests={"cpu": "100m", "memory": "100Mi"},
                            ),
                        ),
                        _redis_exporter(),
                    ],
                ),
            ),
        ),
    )
    Service(
        "redis-follower",
        metadata=ObjectMetaArgs(name="redis-follower", labels=redis_follower_labels),
        spec=ServiceSpecArgs(
            ports=[ServicePortArgs(port=6379, target_port=6379)],
            selector=redis_follower_labels,
        ),
    )

    # ---------------------------------------------------------------- frontend
    frontend_labels = {"app": "guestbook", "tier": "frontend"}
    Deployment(
        "frontend",
        metadata=ObjectMetaArgs(name="frontend"),
        spec=DeploymentSpecArgs(
            replicas=3,
            selector=LabelSelectorArgs(match_labels=frontend_labels),
            template=PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(
                    labels=frontend_labels,
                    # Scrape the apache_exporter sidecar, not the PHP app port.
                    annotations=_scrape_annotations(APACHE_EXPORTER_PORT),
                ),
                spec=PodSpecArgs(
                    containers=[
                        ContainerArgs(
                            name="php-redis",
                            image=FRONTEND_IMAGE,
                            # Resolve redis-leader / redis-follower via DNS.
                            env=[EnvVarArgs(name="GET_HOSTS_FROM", value="dns")],
                            ports=[ContainerPortArgs(container_port=80)],
                            resources=ResourceRequirementsArgs(
                                requests={"cpu": "100m", "memory": "100Mi"},
                            ),
                        ),
                        ContainerArgs(
                            name="apache-exporter",
                            image=APACHE_EXPORTER_IMAGE,
                            # gb-frontend:v5 exposes mod_status on localhost, which
                            # the sidecar reads over the shared pod loopback.
                            args=["--scrape_uri=http://localhost/server-status/?auto"],
                            ports=[
                                ContainerPortArgs(
                                    name="metrics", container_port=APACHE_EXPORTER_PORT
                                )
                            ],
                            resources=ResourceRequirementsArgs(
                                requests={"cpu": "25m", "memory": "32Mi"},
                                limits={"cpu": "100m", "memory": "64Mi"},
                            ),
                        ),
                    ],
                ),
            ),
        ),
    )

    frontend_service = Service(
        "frontend",
        metadata=ObjectMetaArgs(name="frontend", labels=frontend_labels),
        spec=ServiceSpecArgs(
            type="NodePort",
            ports=[
                ServicePortArgs(port=80, target_port=80, node_port=frontend_node_port)
            ],
            selector=frontend_labels,
        ),
    )

    return {
        "frontend_service": frontend_service,
        "frontend_node_port": frontend_node_port,
    }
