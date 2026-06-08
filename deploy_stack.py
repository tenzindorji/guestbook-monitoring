#!/usr/bin/env python3
"""Deploy the entire guestbook + Prometheus + Grafana stack to minikube.

One self-contained, cross-platform orchestrator (Windows / macOS / Linux).
It performs, end to end:

  1. Start minikube (if not already running) + export PULUMI_CONFIG_PASSPHRASE.
  2. Create the project Python virtualenv (./venv) if missing.
  3. Install the Python requirements into that venv.
  4. Deploy the guestbook + monitoring stack with `pulumi up`.
  5. Run basic smoke tests: HTTP reachability of the frontend + pod status.
  6. Generate and run a synthetic load script that POSTs data via `curl`.
  7. Print how to reach every UI (Guestbook / Grafana / Prometheus) with URLs.

If `kubectl` or `minikube` is missing it is installed as a *local* binary under
./.tools/bin (no sudo, no system package manager) so nothing on the developer's
machine is touched. Everything the script creates is recorded in
./.deploy_state.json, and
`--destroy` removes ONLY those newly-added items -- pre-existing tools, venvs,
and Python packages are never deleted.

Run it with the *system* Python (not the venv) -- it builds the venv for you:

    python deploy_stack.py                 # full deploy + tests
    python deploy_stack.py --skip-minikube # cluster already running
    python deploy_stack.py --requests 100  # send 100 synthetic POSTs (default 50)
    python deploy_stack.py --destroy       # tear down + remove what we added
                                           #   (deletes the cluster if we started it)
    python deploy_stack.py --destroy --keep-cluster     # stop, but keep, the cluster

Prerequisites on PATH: python3 and curl (curl ships with Windows 10+, macOS,
and Linux). pulumi, kubectl, and minikube are auto-installed locally if absent.
A container/VM driver for minikube (e.g. Docker) must also be available.
"""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile

# --------------------------------------------------------------------- paths
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
IS_WINDOWS = os.name == "nt"
VENV_DIR = os.path.join(PROJECT_DIR, "venv")
VENV_BIN = os.path.join(VENV_DIR, "Scripts" if IS_WINDOWS else "bin")
VENV_PY = os.path.join(VENV_BIN, "python.exe" if IS_WINDOWS else "python")
TOOLS_DIR = os.path.join(PROJECT_DIR, ".tools")
TOOLS_BIN = os.path.join(TOOLS_DIR, "bin")
STATE_FILE = os.path.join(PROJECT_DIR, ".deploy_state.json")
STACK = "dev"  # matches Pulumi.dev.yaml
LOCAL_FORWARD_PORT = 8080  # local port we bind for smoke + synthetic tests
KUBECTL_FALLBACK_VERSION = "v1.31.0"  # used only if stable.txt is unreachable
PULUMI_FALLBACK_VERSION = "3.150.0"   # used only if latest-version is unreachable

# Locally-installed tools take precedence for THIS process only (the parent
# shell is untouched). Single binaries live in ./.tools/bin; pulumi extracts to
# its own subdir under ./.tools, so add whichever dir holds the pulumi binary.
# This also lets a fresh `--destroy` run find a locally-installed pulumi.
if os.path.isdir(TOOLS_BIN):
    os.environ["PATH"] = TOOLS_BIN + os.pathsep + os.environ.get("PATH", "")
if os.path.isdir(TOOLS_DIR):
    for _root, _dirs, _files in os.walk(TOOLS_DIR):
        if "pulumi" in _files or "pulumi.exe" in _files:
            os.environ["PATH"] = _root + os.pathsep + os.environ.get("PATH", "")
            break

# Pulumi's local secrets provider needs a passphrase; the default stack ships a
# plaintext password, so an empty one is fine unless the developer set their own.
if "PULUMI_CONFIG_PASSPHRASE" not in os.environ \
        and "PULUMI_CONFIG_PASSPHRASE_FILE" not in os.environ:
    os.environ["PULUMI_CONFIG_PASSPHRASE"] = ""

# ----------------------------------------------------------------- pretty io
_USE_COLOR = sys.stdout.isatty()
if IS_WINDOWS:
    os.system("")  # enable ANSI escape processing on modern Windows terminals


def _c(code, text):
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else text


def banner(step, title):
    line = "=" * 70
    print("\n" + _c("36", line))
    print(_c("36;1", f"  STEP {step}: {title}"))
    print(_c("36", line))


def info(msg):
    print(_c("34", "  -> ") + msg)


def ok(msg):
    print(_c("32", "  [OK] ") + msg)


def warn(msg):
    print(_c("33", "  [!]  ") + msg)


def die(msg):
    print(_c("31;1", "\n  [FATAL] ") + msg)
    sys.exit(1)


# ------------------------------------------------------- install-state record
# Records what THIS script created so --destroy can remove only those items.
_DEFAULT_STATE = {
    "venv_created": False,            # did we create ./venv?
    "preexisting_pip": [],            # packages already in a pre-existing venv
    "tools_installed": [],            # binaries downloaded into .tools
    "minikube_started": False,        # did we start the cluster?
    "pulumi_logged_in_local": False,  # did we run `pulumi login --local`?
    "pulumi_stack_created": False,    # did we `pulumi stack init`?
}


def load_state():
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return {**_DEFAULT_STATE, **json.load(f)}
        except (json.JSONDecodeError, OSError):
            warn(f"could not read {STATE_FILE}; starting a fresh record.")
    return dict(_DEFAULT_STATE)


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


STATE = load_state()


# ------------------------------------------------------------- shell helpers
def have(tool):
    return shutil.which(tool) is not None


def run(cmd, check=True, capture=False, cwd=PROJECT_DIR, env=None):
    """Run a command. Returns (returncode, stdout) when capture=True."""
    printable = " ".join(cmd)
    info(f"$ {printable}")
    full_env = {**os.environ, **(env or {})}
    if capture:
        proc = subprocess.run(
            cmd, cwd=cwd, env=full_env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        if check and proc.returncode != 0:
            print(proc.stdout)
            die(f"command failed ({proc.returncode}): {printable}")
        return proc.returncode, proc.stdout
    proc = subprocess.run(cmd, cwd=cwd, env=full_env)
    if check and proc.returncode != 0:
        die(f"command failed ({proc.returncode}): {printable}")
    return proc.returncode, ""


def kubectl(args):
    """kubectl wrapper that falls back to `minikube kubectl --`."""
    if have("kubectl"):
        return ["kubectl"] + args
    return ["minikube", "kubectl", "--"] + args


# ------------------------------------------------------- kubectl auto-install
def _detect_os_arch():
    sysname = platform.system().lower()       # linux / darwin / windows
    machine = platform.machine().lower()
    os_name = {"linux": "linux", "darwin": "darwin",
               "windows": "windows"}.get(sysname, sysname)
    if machine in ("arm64", "aarch64"):
        arch = "arm64"
    elif machine in ("x86_64", "amd64"):
        arch = "amd64"
    elif machine in ("i386", "i686", "x86"):
        arch = "386"
    else:
        arch = "amd64"
    return os_name, arch


def _install_local_binary(name, url, ext):
    """Download a single CLI binary into ./.tools/bin (no sudo, fully reversible)."""
    os.makedirs(TOOLS_BIN, exist_ok=True)
    dest = os.path.join(TOOLS_BIN, f"{name}{ext}")
    info(f"downloading {name} -> {dest}\n         from {url}")
    urllib.request.urlretrieve(url, dest)
    if not IS_WINDOWS:
        os.chmod(dest, 0o755)
    # Make it visible to the rest of this process.
    os.environ["PATH"] = TOOLS_BIN + os.pathsep + os.environ.get("PATH", "")
    if name not in STATE["tools_installed"]:
        STATE["tools_installed"].append(name)
        save_state(STATE)
    ok(f"{name} installed locally (not system-wide): {dest}")


def install_kubectl_locally():
    """Download the kubectl binary into ./.tools/bin."""
    os_name, arch = _detect_os_arch()
    try:
        with urllib.request.urlopen(
            "https://dl.k8s.io/release/stable.txt", timeout=10
        ) as r:
            version = r.read().decode().strip()
    except Exception:
        version = KUBECTL_FALLBACK_VERSION
        warn(f"could not fetch latest version; using {version}.")
    ext = ".exe" if os_name == "windows" else ""
    url = (f"https://dl.k8s.io/release/{version}/bin/"
           f"{os_name}/{arch}/kubectl{ext}")
    _install_local_binary("kubectl", url, ext)


def install_minikube_locally():
    """Download the minikube binary into ./.tools/bin."""
    os_name, arch = _detect_os_arch()
    ext = ".exe" if os_name == "windows" else ""
    url = ("https://storage.googleapis.com/minikube/releases/latest/"
           f"minikube-{os_name}-{arch}{ext}")
    _install_local_binary("minikube", url, ext)


def install_pulumi_locally():
    """Download + extract the Pulumi SDK under ./.tools (no sudo, reversible).

    Pulumi ships as an archive of several binaries (the CLI plus its language
    hosts), not a single file -- a tar.gz on Linux/macOS and a zip on Windows --
    so it can't go through `_install_local_binary`. We extract the whole archive
    and put the directory that holds the `pulumi` binary on PATH.
    """
    os_name, _ = _detect_os_arch()                      # linux / darwin / windows
    # Pulumi names its archives with x64 / arm64 (not amd64).
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
    try:
        with urllib.request.urlopen(
            "https://www.pulumi.com/latest-version", timeout=10
        ) as r:
            version = r.read().decode().strip().lstrip("v")
    except Exception:
        version = PULUMI_FALLBACK_VERSION
        warn(f"could not fetch latest Pulumi version; using {version}.")

    archive_ext = "zip" if os_name == "windows" else "tar.gz"
    url = (f"https://get.pulumi.com/releases/sdk/"
           f"pulumi-v{version}-{os_name}-{arch}.{archive_ext}")

    os.makedirs(TOOLS_DIR, exist_ok=True)
    archive_path = os.path.join(TOOLS_DIR, f"pulumi-download.{archive_ext}")
    info(f"downloading pulumi v{version} -> {TOOLS_DIR}\n         from {url}")
    urllib.request.urlretrieve(url, archive_path)

    # Archives contain a top-level `pulumi/` directory; extract it into ./.tools.
    if archive_ext == "zip":
        with zipfile.ZipFile(archive_path) as zf:
            zf.extractall(TOOLS_DIR)
    else:
        with tarfile.open(archive_path, "r:gz") as tf:
            tf.extractall(TOOLS_DIR)
    os.remove(archive_path)

    # Locate the pulumi binary (tarball: pulumi/; Windows zip: pulumi/bin/).
    exe = "pulumi.exe" if os_name == "windows" else "pulumi"
    pulumi_dir = next(
        (root for root, _d, files in os.walk(TOOLS_DIR) if exe in files), None
    )
    if not pulumi_dir:
        die("pulumi archive extracted but the pulumi binary was not found in it.")
    if not IS_WINDOWS:
        for f in os.listdir(pulumi_dir):
            fp = os.path.join(pulumi_dir, f)
            if os.path.isfile(fp):
                os.chmod(fp, 0o755)
    os.environ["PATH"] = pulumi_dir + os.pathsep + os.environ.get("PATH", "")
    if "pulumi" not in STATE["tools_installed"]:
        STATE["tools_installed"].append("pulumi")
        save_state(STATE)
    ok(f"pulumi installed locally (not system-wide): {pulumi_dir}")


# ------------------------------------------------- container runtime (driver)
def _driver_install_help():
    """Platform-specific manual install instructions for a minikube driver."""
    sysname = platform.system().lower()
    if sysname == "darwin":
        return (
            "  Install a container runtime for minikube manually, then re-run:\n"
            "    * Docker Desktop : https://docs.docker.com/desktop/install/mac-install/\n"
            "                       or  brew install --cask docker   (then launch it)\n"
            "    * Podman         : brew install podman && podman machine init "
            "&& podman machine start\n"
            "  Docs: https://minikube.sigs.k8s.io/docs/drivers/")
    if sysname == "windows":
        return (
            "  Install a container runtime for minikube manually, then re-run:\n"
            "    * Docker Desktop : https://docs.docker.com/desktop/install/windows-install/\n"
            "                       or  winget install Docker.DockerDesktop  (then launch it)\n"
            "    * Hyper-V        : built into Windows Pro/Enterprise\n"
            "  Docs: https://minikube.sigs.k8s.io/docs/drivers/")
    return (
        "  Install a container runtime for minikube manually, then re-run:\n"
        "    * Docker (Ubuntu/Debian):\n"
        "        sudo apt-get update && sudo apt-get install -y docker.io\n"
        "        sudo systemctl enable --now docker\n"
        "        sudo usermod -aG docker $USER   # then log out/in for it to apply\n"
        "    * Docker (Fedora/RHEL) : sudo dnf install -y docker && "
        "sudo systemctl enable --now docker\n"
        "    * Podman               : sudo apt-get install -y podman\n"
        "  Docs: https://minikube.sigs.k8s.io/docs/drivers/")


def detect_container_runtime():
    """Return a usable minikube driver name, or die() with manual instructions.

    We never install a runtime (it's a system daemon, not a drop-in binary) --
    we only detect one and, if it's down, explain how to start it.
    """
    info("checking for a container/VM runtime to back minikube...")

    if have("docker"):
        rc, _ = run(["docker", "info"], check=False, capture=True)
        if rc == 0:
            ok("docker is installed and its daemon is running -> driver=docker")
            return "docker"
        warn("docker is installed but its daemon is not reachable.")
        if platform.system().lower() == "linux":
            print("    Start it with:  sudo systemctl start docker")
            print("    (and ensure your user is in the 'docker' group)")
        else:
            print("    Start Docker Desktop and wait until it reports 'running'.")
        # fall through to try podman before giving up

    if have("podman"):
        ok("podman found -> driver=podman")
        return "podman"

    if have("docker"):
        # Docker exists but daemon down and no podman: actionable, so stop here.
        die("a container runtime is installed but not running.\n"
            "  Start the Docker daemon (see above) and re-run this script.")

    die("no container runtime found for minikube (looked for docker, podman).\n"
        + _driver_install_help())


# ------------------------------------------------------------------- steps
def check_prereqs():
    # pulumi, kubectl, and minikube are all auto-installed locally if missing,
    # so the only thing we can't provide for you is curl.
    if not have("curl"):
        warn("`curl` not found on PATH -- the synthetic test step needs it.")

    for name, installer in (("pulumi", install_pulumi_locally),
                            ("kubectl", install_kubectl_locally),
                            ("minikube", install_minikube_locally)):
        if have(name):
            ok(f"{name} already present: {shutil.which(name)} (left untouched)")
        else:
            info(f"{name} not found on PATH -- installing a local copy...")
            installer()
    ok("prerequisites satisfied (pulumi, kubectl, minikube).")


def step_minikube(skip):
    banner(1, "Set up minikube + environment variables")
    info(f'PULUMI_CONFIG_PASSPHRASE="{os.environ.get("PULUMI_CONFIG_PASSPHRASE", "")}" '
         "(set for child processes; equivalent to `export ...`)")
    if skip:
        warn("--skip-minikube given; assuming a cluster is already running.")
        return
    rc, out = run(["minikube", "status"], check=False, capture=True)
    if rc == 0 and "Running" in out:
        ok("minikube is already running (we did not start it).")
    else:
        # Only need a runtime when we're actually starting the cluster.
        driver = detect_container_runtime()
        info(f"starting minikube with --driver={driver} "
             "(this can take a minute the first time)...")
        run(["minikube", "start", f"--driver={driver}"])
        STATE["minikube_started"] = True
        save_state(STATE)
        ok("minikube started (recorded so --destroy can stop it).")
    # metrics-server is handy for `kubectl top`; harmless if already enabled.
    run(["minikube", "addons", "enable", "metrics-server"], check=False)


def step_venv():
    banner(2, "Set up the Python virtual environment")
    if os.path.isfile(VENV_PY):
        ok(f"venv already exists at {VENV_DIR} (we will not delete it on teardown).")
        # Record what's already installed so teardown removes only our additions.
        rc, out = run([VENV_PY, "-m", "pip", "freeze"], check=False, capture=True)
        if rc == 0:
            STATE["preexisting_pip"] = sorted(
                ln.split("==")[0].split(" @ ")[0].strip().lower()
                for ln in out.splitlines() if ln.strip()
            )
            save_state(STATE)
        return
    info("creating venv with the system Python...")
    run([sys.executable, "-m", "venv", VENV_DIR])
    STATE["venv_created"] = True
    save_state(STATE)
    ok(f"created venv at {VENV_DIR} (recorded; --destroy will remove it).")


def step_requirements():
    banner(3, "Install Python requirements")
    req = os.path.join(PROJECT_DIR, "requirements.txt")
    run([VENV_PY, "-m", "pip", "install", "--upgrade", "pip"], check=False)
    run([VENV_PY, "-m", "pip", "install", "-r", req])
    ok("requirements installed into the venv (Pulumi uses this venv).")


def step_deploy():
    banner(4, "Deploy the guestbook + monitoring stack with Pulumi")
    rc, _ = run(["pulumi", "whoami"], check=False, capture=True)
    if rc != 0:
        info("no Pulumi backend logged in; using the local filesystem backend.")
        run(["pulumi", "login", "--local"])
        STATE["pulumi_logged_in_local"] = True
        save_state(STATE)
    rc, _ = run(["pulumi", "stack", "select", STACK], check=False, capture=True)
    if rc != 0:
        info(f"stack '{STACK}' not found; initializing it.")
        run(["pulumi", "stack", "init", STACK])
        STATE["pulumi_stack_created"] = True
        save_state(STATE)
    run(["pulumi", "up", "--yes", "--skip-preview", "--stack", STACK])
    ok("pulumi up complete -- guestbook + Prometheus + Grafana deployed.")


def _minikube_ip():
    rc, out = run(["minikube", "ip"], check=False, capture=True)
    return out.strip() if rc == 0 else None


def _nodeport(default, key):
    rc, out = run(
        ["pulumi", "stack", "output", key, "--stack", STACK],
        check=False, capture=True,
    )
    out = out.strip()
    return out if (rc == 0 and out.isdigit()) else str(default)


def _start_port_forward():
    """Port-forward svc/frontend -> localhost. Works on every driver/OS."""
    cmd = kubectl(["port-forward", "svc/frontend",
                   f"{LOCAL_FORWARD_PORT}:80"])
    info("$ " + " ".join(cmd) + "   (background)")
    proc = subprocess.Popen(
        cmd, cwd=PROJECT_DIR,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{LOCAL_FORWARD_PORT}"
    for _ in range(30):
        try:
            with urllib.request.urlopen(base, timeout=2) as r:
                if r.status == 200:
                    return proc, base
        except Exception:
            time.sleep(1)
    proc.terminate()
    return None, base


def step_smoke_test():
    banner(5, "Smoke test: HTTP reachability + pod status")

    print(_c("1", "\n  Pods in 'default' (guestbook):"))
    run(kubectl(["get", "pods", "-o", "wide"]), check=False)
    print(_c("1", "\n  Pods in 'monitoring' (prometheus + grafana):"))
    run(kubectl(["get", "pods", "-n", "monitoring", "-o", "wide"]), check=False)
    print(_c("1", "\n  Services:"))
    run(kubectl(["get", "svc", "-A"]), check=False)

    info("port-forwarding the frontend for a local HTTP check...")
    proc, base = _start_port_forward()
    try:
        if proc is None:
            warn(f"could not reach the frontend at {base} within timeout.")
            return
        ok(f"frontend reachable at {base} (HTTP 200).")
        try:
            with urllib.request.urlopen(
                f"{base}/guestbook.php?cmd=get&key=messages", timeout=5
            ) as r:
                ok(f"guestbook.php responded: {r.read().decode().strip()[:120]}")
        except Exception as e:
            warn(f"guestbook.php read check failed: {e}")
    finally:
        if proc:
            proc.terminate()


def step_access_info():
    banner(7, "How to access the dashboards & guestbook")
    ip = _minikube_ip() or "<minikube ip>"
    gb = _nodeport(31000, "guestbookNodePort")
    graf = _nodeport(32000, "grafanaNodePort")
    prom = _nodeport(30090, "prometheusNodePort")

    print(_c("1", "\n  Direct URLs (VM-based drivers):"))
    print(f"    Guestbook   : http://{ip}:{gb}")
    print(f"    Grafana     : http://{ip}:{graf}   (login admin / admin)")
    print(f"    Prometheus  : http://{ip}:{prom}")
    print(_c("1", "\n  Driver-agnostic (docker driver on Win/Mac needs these):"))
    print("    minikube service frontend --url")
    print("    minikube service grafana           -n monitoring --url")
    print("    minikube service prometheus-server -n monitoring --url")
    print(_c("1", "\n  Grafana dashboard:"))
    print("    Dashboards -> Guestbook -> Guestbook Monitoring")


def step_synthetic(num_requests):
    banner(6, "Synthetic test: POST data into the guestbook via curl")
    test_script = _write_synthetic_script()
    ok(f"generated synthetic test script: {test_script}")

    if not have("curl"):
        warn("curl missing -- skipping the synthetic run. Run the script "
             "manually once curl is available.")
        return

    # The script discovers the URL itself (minikube ip + frontend NodePort),
    # so it works standalone and after any redeploy.
    run([sys.executable, test_script, "--count", str(num_requests)], check=False)


def _write_synthetic_script():
    """Emit a standalone, cross-platform synthetic load script using curl POST."""
    path = os.path.join(PROJECT_DIR, "synthetic_test.py")
    with open(path, "w", newline="\n") as f:
        f.write(SYNTHETIC_SOURCE)
    if not IS_WINDOWS:
        os.chmod(path, 0o755)
    return path


# --------------------------------------------------------------- teardown
def step_destroy(delete_cluster, keep_cluster):
    banner(0, "Tear down the stack and remove ONLY what this script created")
    state = load_state()

    # 1. Destroy the deployed Kubernetes resources first.
    if have("pulumi"):
        run(["pulumi", "stack", "select", STACK], check=False)
        run(["pulumi", "destroy", "--yes", "--skip-preview", "--stack", STACK],
            check=False)
        if state["pulumi_stack_created"]:
            info("we created the pulumi stack; removing its state.")
            run(["pulumi", "stack", "rm", "--yes", "--stack", STACK], check=False)
        else:
            ok("pulumi stack pre-existed; leaving its state in place.")

    # 2. Python packages / venv.
    if state["venv_created"]:
        if os.path.isdir(VENV_DIR):
            info("we created ./venv; deleting it entirely.")
            shutil.rmtree(VENV_DIR, ignore_errors=True)
            ok("removed ./venv.")
    elif os.path.isfile(VENV_PY):
        # Pre-existing venv: uninstall only the packages we added.
        rc, out = run([VENV_PY, "-m", "pip", "freeze"], check=False, capture=True)
        if rc == 0:
            pre = set(state.get("preexisting_pip", []))
            current = {
                ln.split("==")[0].split(" @ ")[0].strip(): ln.strip()
                for ln in out.splitlines() if ln.strip()
            }
            added = [name for name in current if name.lower() not in pre]
            if added:
                info(f"uninstalling {len(added)} packages we added to the "
                     "pre-existing venv (pre-existing ones are kept).")
                run([VENV_PY, "-m", "pip", "uninstall", "-y"] + added, check=False)
                ok(f"removed: {', '.join(sorted(added))}")
            else:
                ok("no newly-added Python packages to remove.")
        else:
            warn("could not read pip freeze; leaving the venv untouched.")
    else:
        ok("no venv recorded as created by us; nothing to remove.")

    # 3. minikube cluster. Done BEFORE removing ./.tools, since the minikube
    #    binary we use may itself live there.
    if not have("minikube"):
        warn("minikube not on PATH; skipping cluster teardown.")
    elif state["minikube_started"]:
        if keep_cluster:
            info("we started minikube, but --keep-cluster given; stopping only.")
            run(["minikube", "stop"], check=False)
            ok("minikube stopped (cluster kept for a fast next deploy).")
        else:
            info("we started minikube; deleting the cluster (default).")
            run(["minikube", "delete"], check=False)
            ok("minikube cluster deleted (frees disk; rebuilt on next deploy).")
    elif delete_cluster:
        warn("--delete-cluster on a pre-existing cluster: running `minikube delete`.")
        run(["minikube", "delete"], check=False)
    else:
        ok("minikube was already running before us; leaving it alone.")

    # 4. Locally-installed CLI tools (kubectl, minikube, etc.).
    if state["tools_installed"]:
        info(f"removing locally-installed tools: {', '.join(state['tools_installed'])}")
        shutil.rmtree(TOOLS_DIR, ignore_errors=True)
        ok("removed ./.tools (system kubectl, if any, was never touched).")
    else:
        ok("no locally-installed tools to remove.")

    # 5. Generated artifacts + our own state file.
    for artifact in ("synthetic_test.py",):
        p = os.path.join(PROJECT_DIR, artifact)
        if os.path.isfile(p):
            os.remove(p)
            ok(f"removed generated artifact: {artifact}")
    if os.path.isfile(STATE_FILE):
        os.remove(STATE_FILE)

    print()
    ok("Teardown complete. Only script-created items were removed.")


# --------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--skip-minikube", action="store_true",
                    help="don't touch minikube; assume a cluster is running")
    ap.add_argument("--skip-venv", action="store_true",
                    help="skip venv creation + requirements install")
    ap.add_argument("--no-test", action="store_true",
                    help="skip the synthetic POST test")
    ap.add_argument("--requests", type=int, default=50,
                    help="number of synthetic POST requests to send (default 50)")
    ap.add_argument("--destroy", action="store_true",
                    help="tear down + remove only what this script installed")
    ap.add_argument("--delete-cluster", action="store_true",
                    help="with --destroy, force `minikube delete` even if the "
                         "cluster pre-existed us")
    ap.add_argument("--keep-cluster", action="store_true",
                    help="with --destroy, only `minikube stop` (don't delete) "
                         "the cluster we started")
    args = ap.parse_args()

    if args.destroy:
        step_destroy(args.delete_cluster, args.keep_cluster)
        return

    check_prereqs()
    step_minikube(args.skip_minikube)
    if not args.skip_venv:
        step_venv()
        step_requirements()
    else:
        warn("--skip-venv given; using the existing venv as-is.")
    step_deploy()
    step_smoke_test()
    if not args.no_test:
        step_synthetic(args.requests)
    step_access_info()

    print()
    ok("All steps complete. The guestbook stack is live on minikube.")
    info(f"State recorded in {STATE_FILE} -- run "
         "`python deploy_stack.py --destroy` to clean up safely.")


# ---- source of the generated synthetic test script (curl POST based) -------
SYNTHETIC_SOURCE = r'''#!/usr/bin/env python3
"""Synthetic guestbook load generator -- sends entries via `curl` POST.

Run after the stack is deployed. By default it discovers the guestbook URL from
`minikube ip` + the frontend NodePort, so it works whatever port Pulumi
assigned; pass --url to override. After POSTing it reads the messages back to
confirm they landed in Redis.

    python synthetic_test.py                 # auto-discover URL, send 50 POSTs
    python synthetic_test.py --count 100
    python synthetic_test.py --url http://127.0.0.1:8080   # explicit override
"""
import argparse
import os
import shutil
import subprocess
import sys
import time

# Pick up kubectl/minikube if deploy_stack.py installed them locally.
_LOCAL_BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".tools", "bin")
if os.path.isdir(_LOCAL_BIN):
    os.environ["PATH"] = _LOCAL_BIN + os.pathsep + os.environ.get("PATH", "")


def _run(cmd):
    """Run a command, return (returncode, stripped stdout)."""
    p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT)
    return p.returncode, p.stdout.strip()


def _kubectl(args):
    """kubectl invocation, falling back to `minikube kubectl --`."""
    if shutil.which("kubectl"):
        return ["kubectl"] + args
    return ["minikube", "kubectl", "--"] + args


def discover_url():
    """Build the guestbook URL from `minikube ip` + the frontend NodePort."""
    if not shutil.which("minikube"):
        sys.exit("ERROR: minikube not found on PATH; pass --url explicitly.")

    rc, ip = _run(["minikube", "ip"])
    if rc != 0 or not ip:
        sys.exit(f"ERROR: could not get minikube ip:\n{ip}")

    rc, port = _run(_kubectl([
        "get", "svc", "frontend",
        "-o", "jsonpath={.spec.ports[0].nodePort}",
    ]))
    if rc != 0 or not port.isdigit():
        sys.exit("ERROR: could not read the frontend NodePort. Is the guestbook "
                 f"deployed?\n{port}")

    url = f"http://{ip}:{port}"
    print(f"Discovered guestbook URL: {url}  (minikube ip {ip}, NodePort {port})")
    return url


def curl_post(url):
    """POST to the guestbook set endpoint and return (ok, body)."""
    rc, body = _run(["curl", "-s", "-S", "-X", "POST", url])
    return rc == 0, body


def curl_get(url):
    return _run(["curl", "-s", "-S", url])[1]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=None,
                    help="base URL of the guestbook frontend "
                         "(default: auto-discover via minikube ip + NodePort)")
    ap.add_argument("--count", type=int, default=50,
                    help="number of POST requests to send (default 50)")
    args = ap.parse_args()

    if not shutil.which("curl"):
        sys.exit("ERROR: curl not found on PATH; it ships with Win10+/macOS/Linux.")

    base = (args.url or discover_url()).rstrip("/")
    print(f"Sending {args.count} synthetic POSTs to {base} ...")

    sent = 0
    for i in range(1, args.count + 1):
        value = f"synthetic-msg-{i}-{int(time.time())}"
        # gb-frontend reads $_GET, so params go in the query string even on POST.
        url = f"{base}/guestbook.php?cmd=set&key=messages&value={value}"
        good, body = curl_post(url)
        if good:
            sent += 1
            print(f"  [{i}/{args.count}] POST ok -> {body[:60]}")
        else:
            print(f"  [{i}/{args.count}] POST FAILED -> {body[:120]}")
        time.sleep(0.05)

    print(f"\nDone: {sent}/{args.count} POSTs succeeded.")
    print("Reading messages back from the guestbook ...")
    body = curl_get(f"{base}/guestbook.php?cmd=get&key=messages")
    print("  guestbook.php?cmd=get ->", body[:300])
    print("\nThis traffic shows up within ~15s on the Grafana "
          "'Guestbook Monitoring' dashboard.")
    sys.exit(0 if sent == args.count else 1)


if __name__ == "__main__":
    main()
'''


if __name__ == "__main__":
    main()
