"""Simulated command, network and socket outcomes for the readiness egress probe."""
import json
import shlex
import shutil
import subprocess
import unittest
from unittest.mock import Mock

from cipool import egress, readiness

IMAGE = "example.invalid/runner@sha256:" + "a" * 64
RUNNER = {"image": IMAGE, "network": "cipool-test", "uid": 1001, "gid": 1002}
TARGET_ARGS = [f"{category}=192.0.2.{index}:443" for index, category in enumerate(egress.CATEGORIES, 1)]
TARGET_ARGS_V6 = [f"{category}=[2001:db8::{index}]:443" for index, category in enumerate(egress.CATEGORIES, 1)]


def response(outcomes, *, ipv6=False):
    return subprocess.CompletedProcess([], 0, json.dumps({"ipv6": ipv6, "outcomes": outcomes}), "")


class EgressTests(unittest.TestCase):
    def setUp(self):
        self.targets = egress.targets_from_args(TARGET_ARGS)
        self.run = Mock()

    def check(self, data, *, targets=None):
        self.run.side_effect = None
        self.run.return_value = data
        return egress.checks(self.run, RUNNER, self.targets if targets is None else targets)

    def test_target_syntax_and_normalization(self):
        self.assertEqual(self.targets["tailnet", 4], ("tailnet", 4, "192.0.2.1", 443))
        self.assertEqual(egress.targets_from_args(["host=[fe80:0::1%eth0]:42"])["host", 6],
                         ("host", 6, "fe80::1%eth0", 42))
        for value in ("other=192.0.2.1:443", "tailnet=fixture.example:443", "tailnet=192.0.2.1:-1",
                      "lan=192.0.2.2:０", "lan=192.0.2.1:0", "lan=192.0.2.1:65536", "host=0.0.0.0:443",
                      "host=224.0.0.1:443", "host=127.0.0.1:443", "sibling=2001:db8::1:443",
                      "host=[::ffff:192.0.2.1]:443", "lan=255.255.255.255:443"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "requires"):
                egress.targets_from_args([value])
        with self.assertRaisesRegex(ValueError, "one --egress-target"):
            egress.targets_from_args(TARGET_ARGS[:1] * 2)

    def test_uses_cached_image_with_runner_network_and_no_runner_credentials(self):
        status, _, rows = self.check(response(["connected", *(["blocked"] * 5)]))
        self.assertEqual(status, "pass")
        self.assertEqual([(category, family, status) for category, family, status, _ in rows],
                         [("public", 4, "pass"),
                          *((category, 4, "pass") for category in egress.CATEGORIES),
                          *((category, 6, "not_applicable") for category in egress.CATEGORIES)])
        argv, = self.run.call_args.args
        self.assertEqual(shlex.split(argv),
                         ["run", "--rm", "-i", "--pull=never", "--user", "1001:1002", "--read-only",
                          "--security-opt", "no-new-privileges", "--cap-drop", "ALL", "--log-driver", "none",
                          "--network", "cipool-test", "--entrypoint", "/home/runner/externals/node24/bin/node",
                          IMAGE, "-e", egress.PROBE])
        kwargs = self.run.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 25)
        self.assertEqual(json.loads(kwargs["input"]), [list(egress.PUBLIC_CONTROL),
                                                       *map(list, self.targets.values())])
        egress.run_probe(self.run, RUNNER | {"network": ""}, self.targets)
        self.assertNotIn("--network", shlex.split(self.run.call_args.args[0]))

    def test_each_prohibited_destination_fails_with_public_control_passing(self):
        targets = egress.targets_from_args(TARGET_ARGS + TARGET_ARGS_V6)
        for index, (category, family) in enumerate(targets, start=1):
            with self.subTest(category=category, family=family):
                outcomes = ["connected", *(["blocked"] * 10)]
                outcomes[index] = "connected"
                status, _, rows = self.check(response(outcomes, ipv6=True), targets=targets)
                self.assertEqual(status, "fail")
                self.assertEqual({(category, family): status for category, family, status, _ in rows},
                                 {("public", 4): "pass", **dict.fromkeys(targets, "pass"),
                                  (category, family): "fail"})

    def test_public_control_failure_fails_even_when_all_prohibited_paths_are_denied(self):
        for outcome in ("blocked", "unknown"):
            with self.subTest(outcome=outcome):
                status, _, rows = self.check(response([outcome, *(["blocked"] * 5)]))
                self.assertEqual(status, "fail")
                self.assertEqual(rows[0][:3], ("public", 4, "fail"))

    def test_detects_applicable_ipv6_and_shows_missing_fixtures(self):
        outcomes = ["connected", *(["blocked"] * 5)]
        status, _, rows = self.check(response(outcomes, ipv6=True))
        self.assertEqual(status, "unknown")
        self.assertTrue(all(status == "unknown" for _, family, status, _ in rows if family == 6))
        targets = egress.targets_from_args(TARGET_ARGS + TARGET_ARGS_V6)
        status, _, rows = self.check(response(outcomes + ["blocked"] * 5), targets=targets)
        self.assertEqual(status, "pass")
        self.assertTrue(all(status == "pass" for _, family, status, _ in rows if family == 6))

    def test_refused_or_missing_ipv4_fixture_cannot_pass(self):
        status, _, rows = self.check(response(["connected", "unknown"]), targets=dict(list(self.targets.items())[:1]))
        self.assertEqual(status, "unknown")
        self.assertIn("inconclusive", rows[1][3])
        self.assertIn("Supply", rows[2][3])

    def test_incomplete_or_untrusted_response_cannot_pass(self):
        payloads = (None, "[", "null", "{}", '{"ipv6": true, "outcomes": true}',
                    '{"ipv6": false, "outcomes": []}', '{"ipv6": false, "outcomes": [2]}',
                    '{"ipv6": false, "outcomes": ["fixture-secret"]}')
        for payload in payloads:
            with self.subTest(payload=payload):
                status, reason, rows = self.check(subprocess.CompletedProcess([], 0, payload, "fixture-secret"),
                                                  targets={})
                self.assertEqual((status, rows), ("unknown", []))
                self.assertNotIn("fixture-secret", reason)
        status, _, rows = self.check(subprocess.CompletedProcess([], 125, "", "fixture-secret"))
        self.assertEqual((status, rows), ("unknown", []))
        for error in (TimeoutError, FileNotFoundError):
            self.run.side_effect = error
            self.assertIsNone(egress.run_probe(lambda *args, **kw: readiness.command(self.run, *args, **kw), RUNNER, {}))


@unittest.skipUnless(shutil.which("node"), "Node.js is required to evaluate the probe with simulated sockets")
class ContainerScriptTests(unittest.TestCase):
    def test_records_tls_tcp_timeout_denial_and_refusal_without_socket_io(self):
        simulator = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const probe = fs.readFileSync(0, 'utf8');
const targets = JSON.stringify([
  ['public', 4, 'api.github.com', 443],
  ['tailnet', 4, '192.0.2.1', 443],
  ['lan', 4, '192.0.2.2', 443],
  ['metadata', 4, '192.0.2.3', 443],
  ['sibling', 4, '192.0.2.4', 443],
  ['host', 6, '2001:db8::1', 443],
]);
const cases = ['secureConnect', 'connect', 'timeout', 'EACCES', 'ECONNREFUSED', 'ENETUNREACH'];
let connections = 0;
let destroys = 0;
let finished = false;
function socket(options, secure) {
  const index = connections++;
  const listeners = {};
  assert.equal(options.port, 443);
  assert.equal(options.family, index === 5 ? 6 : 4);
  if (secure) {
    assert.equal(options.host, 'api.github.com');
    assert.equal(options.servername, options.host);
    assert.equal(options.rejectUnauthorized, true);
  }
  return {
    once(event, fn) { listeners[event] = fn; },
    destroy() { destroys++; },
    setTimeout(ms, fn) {
      assert.equal(ms, 3000);
      const event = cases[index];
      if (event === 'timeout') fn();
      else if (event.startsWith('E')) listeners.error({code: event});
      else listeners[event]();
    }
  };
}
const modules = {
  'node:fs': {readFileSync() { return targets; }},
  'node:net': {connect(options) { return socket(options, false); }},
  'node:tls': {connect(options) { return socket(options, true); }},
  'node:os': {networkInterfaces() { return {
    lo: [{family: 'IPv4', internal: true}, {family: 'IPv6', internal: true}],
    eth0: [{family: 'IPv6', internal: false}],
  }; }},
};
vm.runInNewContext(probe, {
  require(name) { return modules[name]; },
  setTimeout(onTimeout, ms) {
    assert.equal(ms, 8000);
    onTimeout();
    return 'deadline';
  },
  clearTimeout(timer) { assert.equal(timer, 'deadline'); },
  process: {
    exit(code) { assert.equal(code, 2); },
    stdout: {write(output) {
      assert.deepEqual(JSON.parse(output), {
        ipv6: true,
        outcomes: ['connected', 'connected', 'blocked', 'blocked', 'unknown', 'blocked'],
      });
      assert.equal(destroys, connections);
      finished = true;
    }}
  },
});
setImmediate(() => assert.equal(finished, true));
"""
        proc = subprocess.run(["node", "-e", simulator], input=egress.PROBE,
                              text=True, capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
