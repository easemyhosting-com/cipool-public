"""Controller image workflow and the Compose override that uses a published image. Static checks; no Docker needed.

deploy/docker/smoke.sh runs the image itself; CI runs it per platform.
"""
import os
import re
import stat
import subprocess
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
TRIGGERS = ("Dockerfile", ".dockerignore", "pyproject.toml", "cipool/**", "web/**", "deploy/container-ssh.conf",
            "deploy/docker/smoke.sh")


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as file:
        return file.read()


def service_block(compose, name):
    match = re.search(rf"^  {name}:\n(.*?)(?=^  [a-z][a-z-]*:\n|^[a-z]|\Z)", compose, re.M | re.S)
    assert match, f"service {name} not found"
    return match.group(1)


class Workflow(unittest.TestCase):
    def setUp(self):
        self.workflow = read(".github", "workflows", "controller-image.yml")

    def test_pins_actions_and_limits_permissions(self):
        uses = re.findall(r"uses:\s*(\S+)", self.workflow)
        self.assertTrue(uses)
        for ref in uses:
            self.assertRegex(ref, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$", f"{ref} is not pinned to a commit")
        self.assertRegex(self.workflow, r"(?m)^permissions:\n  contents: read\n")
        self.assertEqual(self.workflow.count("packages: write"), 1)
        self.assertNotIn("persist-credentials: true", self.workflow)
        self.assertIn("REPOSITORY: ${{ github.repository }}", self.workflow)
        self.assertIn('image="ghcr.io/$(printf \'%s\' "$REPOSITORY" | tr \'[:upper:]\' \'[:lower:]\')"', self.workflow)
        self.assertNotRegex(self.workflow, r"ghcr\.io/(?!\$\(printf '%s' \"\$REPOSITORY\"|<repository owner>/)",
                            "push only to the source repository's package")

    def test_smoke_tests_before_publishing_and_never_tags_latest(self):
        self.assertIn("sh deploy/docker/smoke.sh cipool:ci", self.workflow)
        self.assertIn("needs: build", self.workflow)
        self.assertIn("provenance: mode=max", self.workflow)
        self.assertIn("sbom: true", self.workflow)
        self.assertNotIn(":latest", self.workflow)
        self.assertIn('echo "tags=$image:$version-${SHA::12},$image:main"', self.workflow)

    def test_rebuilds_when_any_image_input_changes(self):
        for path in TRIGGERS:
            self.assertEqual(self.workflow.count(f"      - {path}\n"), 2, f"{path} must trigger on PRs and main")
        prefixes = tuple(path.rstrip("*") for path in TRIGGERS)
        for source in re.findall(r"(?m)^COPY (?:--chmod=\S+ )?(?!--from)(\S+)", read("Dockerfile")):
            self.assertTrue(source.startswith(prefixes), f"{source} is in the image but does not trigger a rebuild")

    def test_smoke_script_is_executable_and_offline(self):
        self.assertTrue(os.stat(os.path.join(ROOT, "deploy", "docker", "smoke.sh")).st_mode & stat.S_IXUSR)
        smoke = read("deploy", "docker", "smoke.sh")
        self.assertIn("--network none", smoke)
        self.assertIn("--read-only --cap-drop ALL", smoke)
        self.assertIn("mode: dry run", smoke)
        result = subprocess.run(["sh", "-n", os.path.join(ROOT, "deploy", "docker", "smoke.sh")], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class ComposeOverride(unittest.TestCase):
    def test_default_compose_still_builds_locally(self):
        cipool = service_block(read("deploy", "docker", "compose.yaml"), "cipool")
        self.assertIn("build: ../..", cipool)
        self.assertIn("image: cipool:local", cipool)

    def test_override_drops_the_build_and_requires_an_image(self):
        override = read("deploy", "docker", "compose.image.yaml")
        cipool = service_block(override, "cipool")
        self.assertIn("build: !reset null", cipool)
        self.assertRegex(cipool, r"image: \$\{CIPOOL_IMAGE:\?[^}]+\}")
        self.assertIn("CIPOOL_IMAGE=ghcr.io/<owner>/<repository>@sha256:<digest>", override)
        self.assertEqual(set(re.findall(r"(?m)^  ([a-z][\w-]*):$", override)), {"cipool"},
                         "the override changes only the controller's image")


if __name__ == "__main__":
    unittest.main()
