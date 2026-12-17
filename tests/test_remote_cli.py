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
    def test_pod_name_allows_valid_dns_subdomain_over_63_characters(self, run):
        run.return_value.returncode = 0
        pod = "cipool." + "a" * 60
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

    @patch("cipool.cli.DB")
    @patch("cipool.remote.subprocess.run")
    def test_dispatch_happens_before_local_database_open(self, run, db):
        run.return_value.returncode = 0
        self.assertEqual(cli.main(["remote", "--ssh", "controller", "--", "status"]), 0)
        db.assert_not_called()


if __name__ == "__main__":
    unittest.main()
