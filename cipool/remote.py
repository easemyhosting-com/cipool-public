"""Run the installed CIPool CLI on an existing controller over SSH or kubectl."""
import argparse
import ipaddress
import re
import shlex
import subprocess

_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?\Z")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?\Z")
_SSH_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z")
_SSH_OPTIONS = ("-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no")


def _validate(value, pattern, label):
    if not isinstance(value, str) or not value or not pattern.fullmatch(value) or value.startswith("-"):
        raise SystemExit(f"cipool remote: invalid {label}: {value!r}")
    return value


def _pod_name(value):
    if (not isinstance(value, str) or len(value) > 253
            or any(not _DNS_LABEL.fullmatch(part) for part in value.split("."))):
        raise SystemExit(f"cipool remote: invalid Kubernetes pod name: {value!r}")
    return value


def _kube_context(value):
    # Context names come from kubeconfig and may be ARNs or longer than DNS
    # names. They are passed as one argv item, so only reject unusable values.
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise SystemExit(f"cipool remote: invalid Kubernetes context: {value!r}")
    return value


def _parser():
    p = argparse.ArgumentParser(prog="cipool remote", description="Run cipool on an existing controller")
    route = p.add_mutually_exclusive_group(required=True)
    route.add_argument("--ssh", metavar="[USER@]HOST", help="OpenSSH target; uses your SSH config and known_hosts")
    route.add_argument("--kube-context", metavar="CONTEXT", help="Use local kubectl exec with this context")
    route.add_argument("--k3s", metavar="[USER@]HOST", help="SSH to a K3s host and run sudo -n k3s kubectl exec")
    p.add_argument("--systemd", action="store_true", help="Use the shipped host service account and paths with --ssh")
    p.add_argument("--namespace", default="cipool", help="Kubernetes namespace (default: cipool)")
    p.add_argument("--pod", help="Controller pod name (defaults to deployment/cipool)")
    p.add_argument("--container", default="cipool", help="Controller container (default: cipool)")
    p.add_argument("command", nargs=argparse.REMAINDER, help="cipool command and arguments, after --")
    return p


def _ssh_target(target):
    if not isinstance(target, str) or target.startswith("-") or target.count("@") > 1:
        raise SystemExit("cipool remote: invalid SSH target")
    if "@" in target:
        user, host = target.split("@", 1)
        _validate(user, re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*\Z"), "SSH user")
    else:
        host = target
    if ":" in host:
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        try:
            if "%" in host:
                raise ValueError
            ipaddress.IPv6Address(host)
        except ValueError:
            raise SystemExit("cipool remote: invalid SSH IPv6 host") from None
    else:
        _validate(host, _SSH_HOST, "SSH host")
    return f"{user}@{host}" if "@" in target else host


def main(argv=None):
    a = _parser().parse_args(argv)
    command = a.command
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise SystemExit("cipool remote: provide a cipool command after --")
    controller = ["cipool", *command]
    if a.systemd:
        if a.ssh is None:
            raise SystemExit("cipool remote: --systemd requires --ssh")
        controller = ["sudo", "-n", "-H", "-u", "cipool", "--", "env",
                      "CIPOOL_HOME=/var/lib/cipool", "CIPOOL_APP_DIR=/var/lib/cipool/app",
                      "CIPOOL_TOKEN_DIR=/etc/cipool/tokens", "/usr/local/bin/cipool", *command]
    if a.ssh is not None:
        argv = ["ssh", *_SSH_OPTIONS, _ssh_target(a.ssh), shlex.join(controller)]
    else:
        if a.kube_context is not None:
            _kube_context(a.kube_context)
        _validate(a.namespace, _NAME, "Kubernetes namespace")
        _validate(a.container, _NAME, "Kubernetes container")
        resource = _pod_name(a.pod) if a.pod is not None else "deployment/cipool"
        execute = ["exec", "-i", "-n", a.namespace, resource, "-c", a.container, "--", *controller]
        if a.k3s is not None:
            remote = ["sudo", "-n", "k3s", "kubectl", *execute]
            argv = ["ssh", *_SSH_OPTIONS, _ssh_target(a.k3s), shlex.join(remote)]
        else:
            argv = ["kubectl", f"--context={a.kube_context}", *execute]
    try:
        returncode = subprocess.run(argv, check=False).returncode
        return returncode if returncode >= 0 else 128 - returncode
    except FileNotFoundError as exc:
        raise SystemExit(f"cipool remote: required executable not found: {exc.filename}")
