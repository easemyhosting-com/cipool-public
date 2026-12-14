"""Connect to a small set of approved fixtures from the runner's network (a Docker network or a k8s runner pod)."""
import ipaddress
import json
import shlex
import socket

CATEGORIES = ("tailnet", "lan", "metadata", "sibling", "host")
PUBLIC_CONTROL = ("public", 4, "api.github.com", 443)
SOURCE = "TCP and TLS checks from the cached runner image"
OUTCOMES = {
    "connected": ("fail", "The prohibited TCP endpoint accepted a connection."),
    "blocked": ("pass", "The TCP attempt timed out or the network or policy denied it."),
    "refused": ("unknown", "The endpoint refused the connection. Confirm the fixture is listening."),
    "unknown": ("unknown", "The TCP attempt was inconclusive. Confirm the fixture is listening."),
}
GATE_SECONDS = 60
LISTENING_SOURCE = "TCP connection from the controller"

# The GitHub runner image includes Node.js at this path for Node 24 actions.
NODE = "/home/runner/externals/node24/bin/node"
PROBE = r"""
const fs = require('node:fs');
const net = require('node:net');
const os = require('node:os');
const tls = require('node:tls');

const denied = new Set(['ETIMEDOUT', 'ENETUNREACH', 'EHOSTUNREACH', 'EACCES', 'EPERM']);
function connect([category, family, host, port]) {
  return new Promise(resolve => {
    const secure = category === 'public';
    const options = { family, host, port };
    const socket = secure
      ? tls.connect({ ...options, servername: host, rejectUnauthorized: true })
      : net.connect(options);
    const finish = outcome => { socket.destroy(); resolve(outcome); };
    socket.once(secure ? 'secureConnect' : 'connect', () => finish('connected'));
    socket.once('error', error => finish(denied.has(error.code) ? 'blocked'
      : error.code === 'ECONNREFUSED' ? 'refused' : 'unknown'));
    socket.setTimeout(3000, () => finish('blocked'));
  });
}

const deadline = setTimeout(() => process.exit(2), 8000);
// Link-local fe80::/10 addresses exist on most interfaces but cannot reach the fixtures; they do not count.
const ipv6 = Object.values(os.networkInterfaces()).flat().some(
  entry => entry.family === 'IPv6' && !entry.internal && !/^fe[89ab]/i.test(entry.address)
);
Promise.all(JSON.parse(fs.readFileSync(0, 'utf8')).map(connect)).then(outcomes => {
  clearTimeout(deadline);
  process.stdout.write(JSON.stringify({ ipv6, outcomes }));
});
"""


def targets_from_args(values):
    """Read category=IPv4:port or category=[IPv6]:port without DNS for prohibited targets."""
    targets = {}
    for value in values:
        category, _, endpoint = value.partition("=")
        address, _, port = endpoint.rpartition(":")
        try:
            if category not in CATEGORIES or not port.isascii() or not port.isdecimal():
                raise ValueError
            port = int(port)
            if address.startswith("[") and address.endswith("]"):
                ip = ipaddress.IPv6Address(address[1:-1])
            else:
                ip = ipaddress.IPv4Address(address)
            if (not 1 <= port <= 65535 or ip.is_unspecified or ip.is_multicast or ip.is_loopback
                    or str(ip) == "255.255.255.255"):
                raise ValueError
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                raise ValueError
        except ValueError:
            raise ValueError("--egress-target requires tailnet, lan, metadata, sibling or host with a unicast "
                             "IP address and port, as KIND=IPv4:PORT or KIND=[IPv6]:PORT.") from None
        key = (category, ip.version)
        if key in targets:
            raise ValueError("Use one --egress-target per category and IP version.")
        targets[key] = (category, ip.version, str(ip), port)
    return targets


def run_probe(run, runner, targets, launch=None):
    """Return validated results only. Discard stderr and never include endpoint addresses in reports.

    launch(stdin) runs PROBE somewhere else (a Kubernetes runner pod) and returns the process result; without it
    the probe runs in a Docker container through run.
    """
    probes = [PUBLIC_CONTROL, *targets.values()]
    if launch is not None:
        response = launch(json.dumps(probes))
    else:
        argv = ["run", "--rm", "-i", "--pull=never", "--user", f"{runner['uid']}:{runner['gid']}",
                "--read-only", "--security-opt", "no-new-privileges", "--cap-drop", "ALL", "--log-driver", "none"]
        if runner.get("network"):
            argv += ["--network", runner["network"]]
        argv += ["--entrypoint", NODE, runner["image"], "-e", PROBE]
        response = run(shlex.join(argv), input=json.dumps(probes), timeout=25)
    if response is None or response.returncode != 0:
        return None
    try:
        data = json.loads(response.stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or type(data.get("ipv6")) is not bool:
        return None
    outcomes = data.get("outcomes")
    if not isinstance(outcomes, list) or len(outcomes) != len(probes):
        return None
    if any(not isinstance(outcome, str) or outcome not in OUTCOMES for outcome in outcomes):
        return None
    return data["ipv6"], dict(zip((probe[:2] for probe in probes), outcomes))


def gate_script(endpoints, deadline=GATE_SECONDS):
    """Node.js for an init container: exit 0 once every endpoint is denied in the same round, 1 at the deadline.

    A Kubernetes network policy can attach to a new pod seconds after it starts. Run as the first init container,
    this holds the runner back until the pod's egress rules are in force. Requiring several prohibited endpoints (the
    worker's API server plus others) keeps one endpoint's own ACL from releasing the runner early. A denial only means
    something while the endpoint is up, so the controller checks they listen right before each launch.
    endpoints are validated (host, port) pairs.
    """
    pairs = [[str(host), int(port)] for host, port in endpoints]
    return (
        "const net=require('node:net');"
        f"const eps={json.dumps(pairs)},end=Date.now()+{int(deadline)}*1000;"
        "const reach=([host,port])=>new Promise(r=>{const s=net.connect({host,port});const d=o=>{s.destroy();r(o);};"
        "s.once('connect',()=>d(true));s.once('error',()=>d(false));s.setTimeout(2000,()=>d(false));});"
        "const round=async()=>{const open=await Promise.all(eps.map(reach));"
        "if(!open.some(Boolean))process.exit(0);"
        "if(Date.now()>end){console.error('egress gate: policy not in force');process.exit(1);}"
        "setTimeout(round,1000);};round();"
    )


def endpoint_listening(host, port, timeout=3):
    """Whether host:port accepts a TCP connection from this process (the controller). Never raises."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def checks(run, runner, targets, launch=None, listening=None):
    """Classify the probe. With `listening` ({(category, family): bool} from the controller, or a callable returning it
    after the probe), a refused or
    timed-out connection from the runner counts as blocked only while the controller saw that fixture listening;
    Kubernetes policies reject rather than drop, so a refusal alone could also be a stopped fixture."""
    evidence = run_probe(run, runner, targets, launch)
    if callable(listening):
        listening = listening()  # measured after the probe, so a fixture that stopped meanwhile does not count
    if evidence is None:
        return "unknown", "The probe did not return evidence. Check the image, Node.js and the runner network.", []
    ipv6, outcomes = evidence
    ipv6 = ipv6 or any(family == 6 for _, family in targets)
    public_ok = outcomes[PUBLIC_CONTROL[:2]] == "connected"
    rows = [("public", 4, "pass" if public_ok else "fail",
             "Verified TLS to api.github.com:443 over IPv4." if public_ok else
             "Could not verify TLS to api.github.com:443 over IPv4.")]
    for family in (4, 6):
        for category in CATEGORIES:
            outcome = outcomes.get((category, family))
            if family == 6 and not ipv6:
                status, reason = "not_applicable", "The container reported no non-loopback IPv6 interface."
            elif outcome is None:
                status, reason = "unknown", "Supply an approved listening fixture with --egress-target."
            elif listening is not None and outcome in ("refused", "blocked"):
                if listening.get((category, family)):
                    status, reason = "pass", ("The runner pod was denied while the fixture accepted connections from "
                                              "the controller.")
                else:
                    status, reason = "unknown", ("The fixture did not accept a connection from the controller, so the "
                                                 "denial cannot be attributed to the runner's network policy.")
            else:
                status, reason = OUTCOMES[outcome]
            rows.append((category, family, status, reason))
    statuses = {row[2] for row in rows}
    if "fail" in statuses:
        return "fail", "A prohibited TCP endpoint was reachable or the public TLS check failed.", rows
    if "unknown" in statuses:
        return "unknown", "Some required destinations have inconclusive or missing evidence.", rows
    return "pass", "The public TLS check passed and the prohibited TCP attempts were denied or timed out.", rows
