"""Offline contracts for dependency hashes and immutable Docker inputs."""

from pathlib import Path
import re
import tomllib
import shlex
import unittest

import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


ROOT = Path(__file__).resolve().parents[1]


def requirement_lines(path):
    for line in path.read_text().replace("\\\n", " ").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            yield line.strip()


def direct_requirements():
    """Canonical names of the project's direct dependencies, read from pyproject."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    return {canonicalize_name(Requirement(dep).name) for dep in project["dependencies"]}


class BuildLockTests(unittest.TestCase):
    def _checked_pins(self, filename):
        locked = set()
        for line in requirement_lines(ROOT / filename):
            requirement, *hashes = re.split(r"\s+--hash=", line)
            parsed = Requirement(requirement)
            with self.subTest(package=parsed.name):
                self.assertIsNone(parsed.url)
                pins = list(parsed.specifier)
                self.assertEqual(len(pins), 1)
                self.assertEqual(pins[0].operator, "==")
                self.assertNotIn("*", pins[0].version)
                self.assertTrue(hashes)
                for digest in hashes:
                    self.assertRegex(digest.strip(), r"^sha256:[0-9a-f]{64}$")
                locked.add(canonicalize_name(parsed.name))
        return locked

    def test_every_resolved_dependency_has_an_exact_version_and_sha256(self):
        runtime = self._checked_pins("requirements.txt")
        tools = self._checked_pins("requirements-typecheck.txt")
        direct = direct_requirements()
        self.assertTrue(direct)
        self.assertTrue(direct <= runtime)
        self.assertEqual(tools, {"basedpyright", "nodejs-wheel-binaries", "ruff"})
        self.assertTrue(runtime.isdisjoint(tools))

    def test_uv_metadata_and_exported_locks_stay_consistent(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        self.assertEqual(project["version"], (ROOT / "VERSION").read_text().strip())
        self.assertEqual(direct_requirements(), {canonicalize_name(Requirement(dep).name)
                                                 for dep in project["dependencies"]})
        lock = tomllib.loads((ROOT / "uv.lock").read_text())
        packages = {p["name"]: p for p in lock["package"] if p["name"] != project["name"]}
        runtime = self._check_lock("requirements.txt", packages)
        tools = self._check_lock("requirements-typecheck.txt", packages)
        self.assertEqual(runtime | tools, set(packages))

    def _check_lock(self, filename, packages):
        exported = set()
        for line in requirement_lines(ROOT / filename):
            requirement, *hashes = re.split(r"\s+--hash=", line)
            parsed = Requirement(requirement)
            package = packages[canonicalize_name(parsed.name)]
            self.assertIn(package["version"], parsed.specifier)
            locked_hashes = {wheel["hash"] for wheel in package.get("wheels", [])}
            if package.get("sdist"):
                locked_hashes.add(package["sdist"]["hash"])
            self.assertTrue({value.strip() for value in hashes} <= locked_hashes)
            exported.add(canonicalize_name(parsed.name))
        return exported

    def test_external_images_and_build_frontend_are_pinned(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        self.assertRegex(dockerfile.splitlines()[0], r"^# syntax=docker/dockerfile:[^@]+@sha256:[0-9a-f]{64}$")
        stages = set()
        external = []
        for line in dockerfile.splitlines():
            parts = shlex.split(line)
            if not parts or parts[0] != "FROM":
                continue
            image = next(part for part in parts[1:] if not part.startswith("--"))
            if "${BUILDARCH}" in image:
                for arch in ("amd64", "arm64"):
                    self.assertIn(image.replace("${BUILDARCH}", arch), stages)
            elif image != "scratch" and image not in stages:
                self.assertRegex(image, r"@sha256:[0-9a-f]{64}$")
                external.append(image)
            if "AS" in parts:
                stages.add(parts[parts.index("AS") + 1])
        self.assertTrue(any(image.startswith("node:") for image in external))
        self.assertTrue(any(image.startswith("python:") for image in external))

    def test_ci_workflow_parses_and_keeps_install_flags_in_the_run_string(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/docker.yml").read_text())
        for job, filename in (("test", "requirements.txt"), ("web", "requirements.txt"),
                              ("test", "requirements-typecheck.txt")):
            install = next(step["run"] for step in workflow["jobs"][job]["steps"]
                           if f"-r {filename}" in step.get("run", ""))
            self.assertEqual(shlex.split(install), ["python", "-m", "pip", "install",
                             "--require-hashes", "--only-binary=:all:", "-r", filename])


    def test_published_image_tags_are_version_edge_and_latest(self):
        """Only the release version, edge for main and latest for releases are published."""
        workflow = yaml.safe_load((ROOT / ".github/workflows/docker.yml").read_text())
        step = next(step for step in workflow["jobs"]["image"]["steps"]
                    if str(step.get("uses", "")).startswith("docker/metadata-action"))
        tags = [line.strip() for line in step["with"]["tags"].splitlines() if line.strip()]
        self.assertEqual(tags, [
            "type=semver,pattern={{version}}",
            "type=raw,value=edge,enable=${{ github.ref == 'refs/heads/main' }}",
            "type=raw,value=latest,enable=${{ startsWith(github.ref, 'refs/tags/v') }}",
        ])
        self.assertNotIn("flavor", step["with"])

    def test_pull_requests_only_test_and_the_image_reuses_the_tested_webui(self):
        """Tests run in sequence; the image is built after merge from the WebUI artifact."""
        workflow = yaml.safe_load((ROOT / ".github/workflows/docker.yml").read_text())
        # Documentation-only changes skip the pipeline; YAML 1.1 parses the "on" key as True.
        docs = ["**.md", "docs/**", "examples/**", "LICENSE"]
        for event in ("pull_request", "push"):
            self.assertEqual(workflow[True][event]["paths-ignore"], docs)
        jobs = workflow["jobs"]
        self.assertEqual(jobs["web"]["needs"], ["test"])
        self.assertEqual(jobs["image"]["if"], "github.event_name != 'pull_request'")
        steps = jobs["image"]["steps"]
        download = next(step for step in steps if str(step.get("uses", "")).startswith("actions/download-artifact"))
        self.assertEqual(download["with"], {"name": "web-dist", "path": "web/dist"})
        build = next(step for step in steps if str(step.get("uses", "")).startswith("docker/build-push-action"))
        self.assertEqual(build["with"]["build-contexts"], "webui=web/dist")
        dockerfile = (ROOT / "Dockerfile").read_text()
        self.assertIn("FROM scratch AS webui", dockerfile)
        self.assertIn("COPY --from=webui / ./web/dist/", dockerfile)

    def test_release_job_detects_an_existing_release(self):
        """gh release view rejects --verify-tag, which sent every tag down the create branch."""
        steps = yaml.safe_load((ROOT / ".github/workflows/docker.yml").read_text())["jobs"]["release"]["steps"]
        script = next(step["run"] for step in steps if "gh release upload" in step.get("run", ""))
        view = next(line for line in script.splitlines() if "gh release view" in line)
        self.assertNotIn("--verify-tag", view)
        self.assertNotIn("2>&1", view)

    def test_ci_and_container_installs_require_verified_wheels(self):
        installs = []
        for path in (ROOT / "Dockerfile", ROOT / ".github/workflows/docker.yml"):
            for line in path.read_text().splitlines():
                if "install" in line and "-r requirements.txt" in line:
                    installs.append(line)
                    self.assertIn("--require-hashes", line)
                    self.assertIn("--only-binary=:all:", line)
        self.assertGreaterEqual(len(installs), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
