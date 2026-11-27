"""Run the paper stack as isolated Linux/WSL processes. Entry point: stack.sh."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile


HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent.parent
checkout = hashlib.sha256(os.fsencode(PROJECT)).hexdigest()[:12]
state = Path(os.getenv("XDG_STATE_HOME", Path.home() / ".local/state"))
NETWORK = os.getenv("PAPER_PROFILE") == "network-v2"
default_run = state / "anm-paper" / (checkout + ("-network-v2" if NETWORK else ""))
RUN = Path(os.getenv("PAPER_RUN_DIR", default_run)).resolve()
PORTS = {
    "zookeeper": int(os.getenv("PAPER_ZK_PORT", 22181 if NETWORK else 12181)),
    "kafka": int(os.getenv("PAPER_KAFKA_PORT", 29092 if NETWORK else 19092)),
    "transport": int(os.getenv("PAPER_TRANSPORT_PORT", 25011 if NETWORK else 15011)),
    "edge": int(os.getenv("PAPER_EDGE_PORT", 25012 if NETWORK else 15012)),
    "eni": int(os.getenv("PAPER_ENI_PORT", 28000 if NETWORK else 18000)),
    "transport-manager": int(os.getenv("PAPER_TRANSPORT_MANAGER_PORT", 28083 if NETWORK else 18083)),
    "edge-manager": int(os.getenv("PAPER_EDGE_MANAGER_PORT", 28084 if NETWORK else 18084)),
    "coordinator": int(os.getenv("PAPER_COORDINATOR_PORT", 28082 if NETWORK else 18082)),
}
DOMAINS = ("transport", "edge")
MODULES = ("collector-service", "orchestrator-service")


def address(name):
    return f"127.0.0.1:{PORTS[name]}"


def owner(name):
    return f"{RUN}/{name}"


def owned_pid(name):
    """A stale pidfile must never target another process, even after PID reuse."""
    try:
        pid = int((RUN / f"{name}.pid").read_text())
        environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        if os.fsencode("PAPER_STACK_OWNER=" + owner(name)) in environ:
            return pid
    except (OSError, ValueError):
        pass
    return None


def start_process(name, command, extra_env=None):
    if owned_pid(name):
        return
    with socket.socket() as port:
        port.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            port.bind(("127.0.0.1", PORTS[name]))
        except OSError as exc:
            raise RuntimeError(f"{name}: {address(name)} is already in use outside this runtime") from exc
    env = os.environ | {"PAPER_STACK_OWNER": owner(name)} | (extra_env or {})
    with (RUN / "logs" / f"{name}.log").open("ab") as log:
        log.write(f"\n--- {time.strftime('%Y-%m-%dT%H:%M:%S%z')} start {name} ---\n".encode())
        log.flush()
        proc = subprocess.Popen(command, cwd=PROJECT, env=env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    (RUN / f"{name}.pid").write_text(f"{proc.pid}\n")
    print(f"Started {name} (pid {proc.pid}, {address(name)})", flush=True)


def probe(name):
    if name in ("zookeeper", "kafka"):
        with socket.create_connection(("127.0.0.1", PORTS[name]), timeout=1) as conn:
            if name == "zookeeper":
                conn.sendall(b"ruok")
                return conn.recv(4) == b"imok"
            # Kafka ApiVersions v0 request with correlation ID 1 and empty client ID.
            conn.sendall(bytes.fromhex("0000000a 0012 0000 00000001 0000"))
            reply = conn.makefile("rb").read(10)
            return len(reply) == 10 and reply[4:10] == bytes.fromhex("00000001 0000")
    with urllib.request.urlopen(f"http://{address(name)}/health", timeout=2) as response:
        return response.status == 200


def wait_for(name):
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        if not owned_pid(name):
            break
        try:
            if probe(name):
                return
        except OSError:
            pass
        time.sleep(.15)
    raise RuntimeError(f"{name} failed readiness; see {RUN}/logs/{name}.log")


def distribution(kind):
    path = subprocess.check_output([HERE / "toolchain.sh", kind], text=True).strip()
    return Path(path)


def configure(name, settings):
    target = RUN / f"{name}.properties"
    target.write_text("".join(f"{key}={value}\n" for key, value in settings.items()))
    return target


def broker(zookeeper_only=False):
    kafka = distribution("kafka") / "bin"
    env = {"KAFKA_HEAP_OPTS": "-Xms64m -Xmx256m",
           "KAFKA_OPTS": "-XX:ActiveProcessorCount=4",
           "LOG_DIR": str(RUN / "logs")}
    zk_config = configure("zookeeper", {
        "clientPort": PORTS["zookeeper"], "clientPortAddress": "127.0.0.1",
        "dataDir": RUN / "zk-data", "tickTime": 2000, "admin.enableServer": "false",
        "4lw.commands.whitelist": "ruok", "maxClientCnxns": 20,
    })
    start_process("zookeeper", [kafka / "zookeeper-server-start.sh", zk_config], env)
    wait_for("zookeeper")
    if zookeeper_only:
        return
    kafka_config = configure("kafka", {
        "broker.id": 1, "listeners": "PLAINTEXT://" + address("kafka"),
        "advertised.listeners": "PLAINTEXT://" + address("kafka"),
        "zookeeper.connect": address("zookeeper"), "log.dirs": RUN / "kafka-data",
        "num.partitions": 1, "auto.create.topics.enable": "false",
        "offsets.topic.replication.factor": 1, "offsets.topic.num.partitions": 1,
        "transaction.state.log.replication.factor": 1, "transaction.state.log.min.isr": 1,
        "group.initial.rebalance.delay.ms": 0,
    })
    start_process("kafka", [kafka / "kafka-server-start.sh", kafka_config], env)
    wait_for("kafka")
    subprocess.run([HERE / "topics.sh"], cwd=PROJECT, timeout=90, check=True,
                   env=os.environ | env | {"PAPER_BROKER": address("kafka"),
                                           "KAFKA_TOPICS": str(kafka / "kafka-topics.sh")})


def build(modules=MODULES):
    mvn = os.getenv("PAPER_MVN") or str(distribution("maven") / "bin/mvn")
    artifacts = RUN / "artifacts"
    artifacts.mkdir(exist_ok=True)
    # Maven writes target/ in place. Private build trees keep parallel stacks
    # and normal developer builds independent, including the shared wire types.
    with tempfile.TemporaryDirectory(prefix="maven-", dir=RUN) as tmp:
        source = Path(tmp)
        for name in MODULES:
            shutil.copytree(PROJECT / name / "src", source / name / "src")
            shutil.copyfile(PROJECT / name / "pom.xml", source / name / "pom.xml")
        shutil.copytree(PROJECT / "contracts/paper", source / "contracts/paper")
        for name in modules:
            subprocess.run([mvn, "-B", "-ntp", "-Ppaper", "package"],
                           cwd=source / name, check=True)
        # Publish only after every requested module has passed its tests.
        for name in modules:
            jar = source / name / "target" / f"{name}-0.0.1-SNAPSHOT.jar"
            jar.replace(artifacts / f"{name}.jar")


def fingerprint(inputs, env, jar=None):
    digest = hashlib.sha256(json.dumps(env, sort_keys=True).encode())
    for path in inputs:
        digest.update(path.read_bytes())
    if jar is not None:
        # Maven ZIP timestamps vary between builds; the entry names and bytes
        # describe the classpath, libraries, resources and Start-Class in use.
        with zipfile.ZipFile(jar) as archive:
            for entry in sorted(archive.namelist()):
                digest.update(entry.encode() + b"\0")
                digest.update(archive.read(entry))
    return digest.hexdigest()


def application(name):
    env = {"PAPER_HOST": "127.0.0.1", "PAPER_PORT": str(PORTS[name]),
           "PAPER_BROKER": address("kafka"), "PAPER_ENI_URL": "http://" + address("eni")}
    if NETWORK:
        env.update(PAPER_PROFILE="network-v2", NETWORK_COORD_STATE=str(RUN / "network-state"))
        for key in ("NETWORK_OSPF_PORT", "NETWORK_OVS_PORT"):
            if key in os.environ:
                env[key] = os.environ[key]
    jar = None
    inputs = [PROJECT / "simulation/paper_http.py"]
    if name in DOMAINS:
        env.update(PAPER_DOMAIN=name, PAPER_DB=str(RUN / f"{name}.sqlite"))
        command = [sys.executable, PROJECT / "simulation/paper_resource.py"]
        if NETWORK:
            command = [sys.executable, PROJECT / "simulation/network_resource.py",
                       "--domain", name, "--port", str(PORTS[name]), "--db", env["PAPER_DB"]]
            inputs.extend(sorted((PROJECT / "simulation").glob("network*.py")))
        else:
            inputs.extend([command[1], PROJECT / "simulation/metric_generator.py"])
    elif name == "eni":
        command = [sys.executable, PROJECT / "ai-engine/paper_api.py"]
        inputs.extend([command[1], PROJECT / "ai-engine/topology.py"])
    else:
        module = "orchestrator-service" if name == "coordinator" else "collector-service"
        if name != "coordinator":
            domain = name.split("-")[0]
            env.update(PAPER_DOMAIN=domain, PAPER_RESOURCE_URL="http://" + address(domain))
        for key in ("PAPER_TIMEOUT_MS", "PAPER_TRANSPORT_SHARE"):
            if key in os.environ:
                env[key] = os.environ[key]
        jar = RUN / "artifacts" / f"{module}.jar"
        if not jar.is_file():
            build([module])
        inputs = []
        command = ["java", "-Xms32m", "-Xmx256m", "-XX:ActiveProcessorCount=4", "-jar", RUN / f"{name}.jar"]
    stamp = RUN / f"{name}.sha256"
    signature = fingerprint(inputs, env, jar)
    if owned_pid(name) and (not stamp.exists() or stamp.read_text().strip() != signature):
        stop(name)
    if jar and not owned_pid(name):
        shutil.copyfile(jar, command[-1])
    start_process(name, command, env)
    wait_for(name)
    stamp.write_text(signature + "\n")


def stop(name):
    pid = owned_pid(name)
    if pid:
        # An fd remains bound to this process even if its numeric PID is recycled.
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return
        try:
            if owned_pid(name) == pid:
                signal.pidfd_send_signal(fd, signal.SIGTERM)
                deadline = time.monotonic() + 15
                while owned_pid(name) == pid and time.monotonic() < deadline:
                    time.sleep(.1)
                if owned_pid(name) == pid:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                print(f"Stopped {name} (pid {pid})")
        except ProcessLookupError:
            pass
        finally:
            os.close(fd)
    (RUN / f"{name}.pid").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("broker", "build", "up", "start", "stop", "status", "config"))
    parser.add_argument("service", nargs="?", choices=PORTS)
    args = parser.parse_args()
    if args.command == "start" and not args.service:
        parser.error("start requires a service")
    if args.service and args.command not in ("start", "stop"):
        parser.error(f"{args.command} does not take a service")
    os.umask(0o077)
    (RUN / "logs").mkdir(parents=True, exist_ok=True)
    if args.command == "config":
        print(json.dumps({"directory": str(RUN), "ports": PORTS}, indent=2))
        return
    if args.command == "status":
        for name in PORTS:
            print(f"{name:<20} {owned_pid(name) or 'stopped':>8}   {address(name)}")
        return
    with (RUN / "stack.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.command == "build":
            build()
        elif args.command == "broker" or (args.command == "start" and args.service in ("kafka", "zookeeper")):
            broker(zookeeper_only=args.service == "zookeeper")
        elif args.command == "stop":
            for name in ([args.service] if args.service else reversed(PORTS)):
                stop(name)
        elif args.command == "start":
            application(args.service)
        else:
            broker()
            build()
            for name in PORTS:
                if name not in ("zookeeper", "kafka"):
                    application(name)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"paper stack: {error}")
