# Guestbook on minikube, with Prometheus + Grafana

This deploys the classic Kubernetes [guestbook](https://github.com/pulumi/examples/tree/master/kubernetes-ts-guestbook)
app to a local **minikube** cluster using **Pulumi** (Python), alongside a small
**Prometheus + Grafana** stack that actually scrapes the guestbook's own traffic
and performance — not just node-level noise.

What you get:

- **Guestbook** — a PHP/Apache frontend backed by a Redis leader and two
  followers. The frontend is exposed on a NodePort so you can hit it directly.
- **Prometheus** scrapes two exporter sidecars that ride along with the app:
  - `apache-exporter` on the frontend → HTTP traffic (requests/s, bytes/s)
  - `redis-exporter` on each Redis pod → command rate, connected clients, memory
- **Grafana** with Prometheus already wired up as the default datasource and a
  **Guestbook** dashboard provisioned on startup (traffic + CPU/memory per pod).

The monitoring pieces live in the `monitoring` namespace; the guestbook lives in
`default`. Every UI is a NodePort service. Nothing extra is bundled in — no
Alertmanager, no Pushgateway, no persistence. It's meant to be small enough to
read in one sitting.

## Prerequisites

- A container/VM driver for minikube — **Docker** is the usual choice.
- Python 3 and `curl`.

`pulumi`, `kubectl`, and `minikube` are nice to have, but if they're missing the
deploy script downloads local copies into `./.tools` for you (see below) — on
Windows, macOS, and Linux alike. Tearing down with `--destroy` removes them
again. If you'd rather install Pulumi system-wide, see its
[install guide](https://www.pulumi.com/docs/install/).

## Quick start: `deploy_stack.py`

The easiest path is the orchestrator script. Run it with your **system** Python
(not the venv) — it builds the venv itself:

```bash
cd grafana_prom_monitoring
python deploy_stack.py
```

That single command walks through the whole thing end to end:

1. Starts minikube if it isn't already running (and picks a driver for you).
2. Creates the project virtualenv at `./venv` and installs the requirements.
3. Runs `pulumi up` to deploy the guestbook + monitoring stack.
4. Smoke-tests the frontend over a port-forward and prints pod/service status.
5. Prints the URLs for the guestbook, Grafana, and Prometheus.
6. Generates and runs a synthetic load test that POSTs entries into the
   guestbook, so you have something to watch in Grafana right away.

Anything the script installs (the venv, local `kubectl`/`minikube` binaries, the
cluster itself) is recorded in `.deploy_state.json`. Tearing down only removes
what the script added — your pre-existing tools are left alone:

```bash
python deploy_stack.py --destroy
```

### Useful flags

| Flag | What it does |
| --- | --- |
| `--skip-minikube` | Don't touch minikube; assume a cluster is already running. |
| `--skip-venv` | Reuse the existing venv as-is (skip create + install). |
| `--requests N` | Send `N` synthetic POSTs instead of the default 50. |
| `--no-test` | Skip the synthetic load step entirely. |
| `--destroy` | Tear everything down and remove only what the script created. |
| `--destroy --keep-cluster` | Tear down the stack but `minikube stop` instead of deleting the cluster. |
| `--destroy --delete-cluster` | Force `minikube delete` even on a cluster that pre-existed the script. |

## Manual deploy (if `deploy_stack.py` gives you trouble)

The script is just a convenience wrapper around standard tools. If it fails —
a flaky download, an odd environment, a driver quirk — you can run the same
steps by hand. Everything below assumes you're in `grafana_prom_monitoring/`.

### 1. Start minikube

```bash
minikube start --driver=docker
minikube addons enable metrics-server   # enables `kubectl top`; optional
```

### 2. Create the virtualenv and install requirements

Pulumi reads `virtualenv: venv` from `Pulumi.yaml`, so it expects the venv to
live at `./venv`:

```bash
python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt
```

### 3. Point Pulumi at a backend and select the stack

If you don't use the Pulumi service, the local filesystem backend is fine:

```bash
export PULUMI_CONFIG_PASSPHRASE=""        # the default stack ships a plaintext password
pulumi login --local
pulumi stack select dev || pulumi stack init dev
```

### 4. Deploy the guestbook + monitoring stack

```bash
pulumi up
```

This brings up both the guestbook (Redis + frontend, in `default`) and the
monitoring stack (Prometheus + Grafana, in `monitoring`). Give it a minute —
the Helm charts pull a few images on first run.

### 5. Confirm everything is up

```bash
kubectl get pods                       # guestbook: frontend + redis leader/followers
kubectl get pods -n monitoring         # prometheus + grafana
kubectl get svc -A                     # check the NodePorts are assigned
```

Wait until every pod is `Running` (Grafana and Prometheus can take a moment).

## Opening the UIs

```bash
minikube service frontend                            --url   # Guestbook  (NodePort 31000)
minikube service grafana            -n monitoring    --url   # Grafana    (NodePort 32000)
minikube service prometheus-server  -n monitoring    --url   # Prometheus (NodePort 30090)
```

Or just browse `http://$(minikube ip):<nodePort>`.

- **Grafana login:** `admin` / `admin`.
- **Dashboard:** Dashboards → Guestbook → Guestbook Monitoring.

## Generating traffic to watch

Click around the guestbook, or drive some load from the shell:

```bash
URL=$(minikube service frontend --url)
for i in $(seq 1 500); do curl -s "$URL" >/dev/null; done
```

There's also a synthetic load generator (the one `deploy_stack.py` runs for you).
It discovers the guestbook URL on its own:

```bash
python synthetic_test.py --count 100
```

Within ~15 seconds the **Guestbook Monitoring** dashboard shows the request rate
climb. You can confirm the same scrape directly in Prometheus:

```promql
sum(rate(apache_accesses_total[1m]))                      # frontend traffic
sum by (pod) (rate(redis_commands_processed_total[1m]))   # redis ops
```

## Logs

This stack is metrics-only — there's no log aggregation. Use plain `kubectl`:

```bash
kubectl logs -l app=guestbook -c php-redis --tail=50 -f      # frontend
kubectl logs -l app=guestbook -c apache-exporter             # exporter sidecar
kubectl logs -l app=redis     -c redis-leader                # redis
```

## Configuration

Override any of these with `pulumi config set grafana-prom-monitoring:<key> <value>`:

| Config key | Default | Meaning |
| --- | --- | --- |
| `frontendNodePort` | `31000` | NodePort for the guestbook UI |
| `grafanaNodePort` | `32000` | NodePort for the Grafana UI |
| `prometheusNodePort` | `30090` | NodePort for the Prometheus UI |
| `grafanaAdminUser` | `admin` | Grafana admin username |
| `grafanaAdminPassword` | `admin` | Grafana admin password |

To keep the password out of plaintext, set it as a secret:

```bash
pulumi config set --secret grafana-prom-monitoring:grafanaAdminPassword 'S3cret!'
```

## How the scraping works

Each metrics-bearing pod carries `prometheus.io/scrape: "true"` annotations
(plus the port and path). The Prometheus chart's built-in `kubernetes-pods` job
reads those annotations and scrapes the exporter ports automatically — so there
is no hand-written scrape config anywhere in this repo.

## Tear down

If you deployed manually:

```bash
pulumi destroy
minikube stop          # or `minikube delete` to reclaim the disk
```

If you used the script, let it clean up only what it created:

```bash
python deploy_stack.py --destroy
```
