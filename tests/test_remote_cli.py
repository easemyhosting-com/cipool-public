import subprocess
import sys
import unittest
from unittest.mock import patch

from cipool import cli, remote


class RemoteCliTests(unittest.TestCase):
    @patch("cipool.remote.subprocess.run")
    def test_ssh_quotes_every_argument_and_passes_stdin(self, run):
        run.return_value.returncode = 7
        self.assertEqual(cli.main(["remote", "--ssh", "ops@controller", "--", "settings", "set", "a'b; touch /tmp/nope"]), 7)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:4], ["ssh", "-T", "-o", "BatchMode=yes"])
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertEqual(argv[-2], "ops@controller")
        self.assertEqual(argv[-1], "cipool settings set 'a'\"'\"'b; touch /tmp/nope'")
        self.assertNotIn("stdin", run.call_args.kwargs)  # inherited from the workstation

    @patch("cipool.remote.subprocess.run")
    def test_forwards_controller_global_options(self, run):
        run.return_value.returncode = 0
        remote.main(["--ssh", "controller", "--", "--db", "/srv/cipool.db", "status"])
        self.assertEqual(run.call_args.args[0][-1], "cipool --db /srv/cipool.db status")

    @patch("cipool.remote.subprocess.run")
    def test_kubectl_uses_argv_and_no_shell(self, run):
        run.return_value.returncode = 0
        remote.main(["--kube-context", "production", "--namespace", "cipool", "--pod", "cipool-0", "--", "status"])
        argv = run.call_args.args[0]
        self.assertEqual(argv, ["kubectl", "--context=production", "exec", "-i", "-n", "cipool",
                                "cipool-0", "-c", "cipool", "--", "cipool", "status"])

    @patch("cipool.remote.subprocess.run")
    def test_kube_context_accepts_arn_and_long_names_as_single_argv_item(self, run):
        run.return_value.returncode = 0
        for context in ("arn:aws:eks:us-east-1:123456789012:cluster/prod", "x" * 300):
            with self.subTest(context=context):
                remote.main(["--kube-context", context, "--", "status"])
                self.assertEqual(run.call_args.args[0][1], f"--context={context}")

    @patch("cipool.remote.subprocess.run")
    def test_pod_name_allows_valid_dns_subdomain_over_63_characters(self, run):
        run.return_value.returncode = 0
        pod = "a" * 64
        remote.main(["--kube-context", "production", "--pod", pod, "--", "status"])
        self.assertEqual(run.call_args.args[0][6], pod)

    @patch("cipool.remote.subprocess.run")
    def test_k3s_exec_uses_sudo_and_quotes_remote_argv(self, run):
        run.return_value.returncode = 0
        remote.main(["--k3s", "admin@k3s-host", "--", "settings", "set", "x;whoami"])
        shell = run.call_args.args[0][-1]
        self.assertEqual(shell, "sudo -n k3s kubectl exec -i -n cipool deployment/cipool -c cipool -- cipool settings set 'x;whoami'")

    def test_rejects_option_injection_and_shell_host(self):
        for args in (["--ssh", "-oProxyCommand=evil", "--", "status"],
                     ["--ssh", "host;touch /tmp/x", "--", "status"],
                     ["--kube-context", "ctx", "--pod", "pod;id", "--", "status"]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                remote.main(args)

    @patch("cipool.remote.subprocess.run")
    def test_rejects_empty_route_values_and_malformed_ipv6(self, run):
        for args in (("--ssh", "", "--", "status"), ("--k3s", "", "--", "status"),
                     ("--kube-context", "ctx", "--pod", "", "--", "status"),
                     ("--kube-context", "ctx", "--container", "", "--", "status"),
                     ("--kube-context", "ctx", "--pod", "a"*254, "--", "status"),
                     ("--kube-context", "", "--", "status"),
                     ("--kube-context", "   ", "--", "status"),
                     ("--kube-context", "ctx", "--namespace", "", "--", "status"),
                     ("--ssh", "[]", "--", "status"),
                     ("--ssh", "[not-ipv6]", "--", "status")):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                remote.main(list(args))

        run.assert_not_called()

    @patch("cipool.remote.subprocess.run")
    def test_systemd_uses_service_account_and_state(self, run):
        run.return_value.returncode = 0
        remote.main(["--ssh", "controller", "--systemd", "--", "status"])
        self.assertEqual(run.call_args.args[0][-1],
                         "sudo -n -H -u cipool -- env CIPOOL_HOME=/var/lib/cipool CIPOOL_APP_DIR=/var/lib/cipool/app "
                         "CIPOOL_TOKEN_DIR=/etc/cipool/tokens /usr/local/bin/cipool status")

    def test_ipv6_ssh_destination(self):
        with patch("cipool.remote.subprocess.run") as run:
            run.return_value.returncode = 0
            remote.main(["--ssh", "ops@[2001:db8::1]", "--", "status"])
            self.assertEqual(run.call_args.args[0][-2], "ops@2001:db8::1")
            remote.main(["--k3s", "::1", "--", "status"])
            self.assertEqual(run.call_args.args[0][-2], "::1")

    @patch("cipool.cli.DB")
    @patch("cipool.remote.subprocess.run")
    def test_dispatch_happens_before_local_database_open(self, run, db):
        run.return_value.returncode = 0
        self.assertEqual(cli.main(["remote", "--ssh", "controller", "--", "status"]), 0)
        db.assert_not_called()

    def test_workstation_import_without_unix_controller_dependencies(self):
        script = """import sys
sys.modules['fcntl'] = None
from cipool.entrypoint import main
main(['remote', '--help'])
"""
        result = subprocess.run([sys.executable, "-c", script], text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--systemd", result.stdout)

    def test_lightweight_entrypoint_dispatches_remote(self):
        from cipool import entrypoint
        with patch("cipool.remote.main", return_value=0) as remote_main:
            self.assertEqual(entrypoint.main(["remote", "--ssh", "controller", "--", "status"]), 0)
        remote_main.assert_called_once_with(["--ssh", "controller", "--", "status"])


if __name__ == "__main__":
    unittest.main()
