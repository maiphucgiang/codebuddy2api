"""Test deployment templates, Docker runtime files and Python 3.12 syntax offline."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Allow direct execution.

import ast
import pathlib
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from textwrap import dedent


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DEFAULTS = {
    "max_images": 16, "image_policy": "truncate",
    "max_request_bytes": 33554432, "log_body_limit": 65536,
    "admin_csrf": True, "keep_tool_metadata": False,
    "responses_projection_mode": "balanced", "responses_projection_max_bytes": 40000,
}
API_ENDPOINTS = {
    "chat/completions": "POST", "responses": "POST", "messages": "POST",
    "messages/count_tokens": "POST", "models": "GET",
}


def docker_sources():
    """Inspect local runtime-stage COPY sources, excluding frontend build artifacts."""
    files = set()
    runtime = False
    for line in (ROOT / "Dockerfile").read_text().splitlines():
        parts = shlex.split(line)
        if parts and parts[0] == "FROM":
            runtime = parts[-1] == "runtime" or parts[1].startswith("python:")
        if not runtime or not parts or parts[0] != "COPY" or any(p.startswith("--from=") for p in parts):
            continue
        for source in parts[1:-1]:
            path = ROOT / source
            if source.endswith("/"):
                for pattern in ("*.py", "adapters/*.py"):
                    files.update(str(item.relative_to(ROOT)) for item in path.glob(pattern))
            elif path.is_dir():
                files.update(str(item.relative_to(ROOT)) for item in path.rglob("*.py"))
            else:
                files.add(source)
    return files


def _local_dependency(source: str, module: str) -> str | None:
    """Resolve repository runtime imports, returning None for external dependencies."""
    if module.startswith("."):  # Resolve package-relative imports from the source directory.
        base = pathlib.PurePosixPath(source).parent
        candidate = (base / module.lstrip(".").replace(".", "/")).with_suffix(".py")
        return str(candidate) if (ROOT / str(candidate)).is_file() else None
    if not module.startswith("app."):  # Validate only repository runtime modules.
        return None
    candidate = pathlib.PurePosixPath(module.replace(".", "/")).with_suffix(".py")
    if (ROOT / str(candidate)).is_file():
        return str(candidate)
    package = pathlib.PurePosixPath(module.replace(".", "/")) / "__init__.py"
    return str(package) if (ROOT / str(package)).is_file() else None


class DeploymentTests(unittest.TestCase):
    def test_env_template_matches_runtime_defaults_and_contains_no_shared_key(self):
        values = {}
        for line in (ROOT / ".env.example").read_text().splitlines():
            if line and not line.startswith("#"):
                key, value = line.split("=", 1)
                values[key] = value
        for env_key, config_key in (("MAX_IMAGES", "max_images"), ("IMAGE_POLICY", "image_policy"),
                                    ("MAX_REQUEST_BYTES", "max_request_bytes"), ("LOG_BODY_LIMIT", "log_body_limit")):
            self.assertEqual(values["CODEBUDDY2API_" + env_key], str(RUNTIME_DEFAULTS[config_key]))
        self.assertEqual(values["CODEBUDDY2API_KEY"], "")
        self.assertEqual(values["CODEBUDDY2API_BIND"], "127.0.0.1")
        # The template leaves the image commented so Compose falls back to the published latest tag.
        self.assertNotIn("CODEBUDDY2API_IMAGE", values)
        self.assertEqual(values["CODEBUDDY2API_AUTH_PATH"], "./auth")
        self.assertNotIn("CODEBUDDY2API_AUTO_TRIAL", values)
        self.assertNotIn("CODEBUDDY2API_AUTO_TRIAL", (ROOT / "docker-compose.yml").read_text())
        self.assertEqual(values["CODEBUDDY2API_ADMIN_CSRF"], str(RUNTIME_DEFAULTS["admin_csrf"]).lower())
        self.assertNotIn("CODEBUDDY2API_ADMIN_ORIGINS", values)
        self.assertNotIn("CODEBUDDY2API_KEEP_TOOL_METADATA", values)
        self.assertNotIn("CODEBUDDY2API_RESPONSES_PROJECTION_MODE", values)
        self.assertNotIn("CODEBUDDY2API_RESPONSES_PROJECTION_MAX_BYTES", values)

    def test_tool_metadata_and_origins_stay_optional_through_dotenv(self):
        compose = (ROOT / "docker-compose.yml").read_text()
        example = (ROOT / ".env.example").read_text()
        self.assertIn("env_file:", compose)
        for key in ("CODEBUDDY2API_KEEP_TOOL_METADATA", "CODEBUDDY2API_ADMIN_ORIGINS"):
            with self.subTest(key=key):
                # .env decides these; leaving them out keeps the WebUI authoritative.
                self.assertNotIn(key + ":", compose)
                self.assertRegex(example, rf"(?m)^# {key}=")

    def test_responses_projection_stays_optional_through_dotenv(self):
        compose = (ROOT / "docker-compose.yml").read_text()
        example = (ROOT / ".env.example").read_text()
        for key in ("CODEBUDDY2API_RESPONSES_PROJECTION_MODE",
                    "CODEBUDDY2API_RESPONSES_PROJECTION_MAX_BYTES"):
            self.assertNotIn(key + ":", compose)
            self.assertRegex(example, rf"(?m)^# {key}=")

    def test_docker_copies_and_allows_all_local_runtime_imports(self):
        files = docker_sources()
        self.assertTrue({"app/client_profiles.py", "app/site_routing.py", "app/trial_rewards.py"} <= files)
        self.assertTrue({"app/adapters/anthropic_adapter.py", "app/adapters/responses_adapter.py",
                         "app/adapters/responses_projection.py"} <= files)
        ignore = (ROOT / ".dockerignore").read_text().splitlines()
        self.assertEqual(ignore[1], "**")
        for filename in files:
            self.assertTrue((ROOT / filename).is_file(), filename)
            if not filename.endswith(".py"):
                continue
            self.assertTrue(any(line == "!" + filename or pathlib.PurePosixPath(filename).match(line[1:])
                                for line in ignore if line.startswith("!")), filename)
            tree = ast.parse((ROOT / filename).read_text(), filename, feature_version=(3, 12))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [f"{'.' * node.level}{node.module or ''}"]
                else:
                    continue
                for module in modules:
                    dependency = _local_dependency(filename, module)
                    if dependency is not None:
                        self.assertIn(dependency, files, f"{filename} imports missing {dependency}")
        self.assertNotIn(".env", files)
        self.assertNotIn(".env.example", files)

    def test_docker_runtime_file_set_imports_in_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            for filename in docker_sources():
                target = Path(directory) / filename
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / filename, target)
            # Isolate imports and block network or credential access with a temporary HOME and audit hooks.
            command = dedent("""\
                import os
                import sys
                from pathlib import Path

                def deny_external_access(event, args):
                    if event.startswith("socket.") or event in {"subprocess.Popen", "os.system"}:
                        raise RuntimeError("External access is forbidden in deployment tests")
                    if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
                        path = Path(os.fsdecode(args[0]))
                        if (path.name == ".env" or path.suffix == ".info"
                                or "auth" in path.parts or ".codebuddy" in path.parts):
                            raise RuntimeError("Credential access is forbidden in deployment tests")

                sys.addaudithook(deny_external_access)
                import converter
                from app import client_profiles
                from app import site_routing

                version = Path("VERSION").read_text(encoding="utf-8").strip()
                assert converter.APP_VERSION == version
                assert converter.app.version == version
                assert converter.app.openapi()["info"]["version"] == version
                assert converter.health() == {"status": "ok"}
                routes = {(route.path, method) for route in converter.app.routes
                          for method in getattr(route, "methods", ())}
                """)
            command += f"\nexpected_defaults = {RUNTIME_DEFAULTS!r}\n"
            command += "assert {key: converter.CONFIG[key] for key in expected_defaults} == expected_defaults\n"
            command += f"endpoints = {API_ENDPOINTS!r}\n"
            command += dedent("""\
                for suffix, method in endpoints.items():
                    assert ("/v1/" + suffix, method) in routes
                    for prefix in ("/cn/v1", "/intl/v1"):
                        assert (prefix + "/" + suffix, method) not in routes
                """)
            result = subprocess.run([sys.executable, "-B", "-c", command], cwd=directory,
                                    env={"PATH": os.defpath, "PYTHONPATH": directory, "HOME": directory,
                                         "XDG_CONFIG_HOME": directory, "XDG_CACHE_HOME": directory,
                                         "CODEBUDDY_AUTH_DIR": str(Path(directory) / "auth")},
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
