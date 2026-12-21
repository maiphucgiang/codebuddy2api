"""Export compatibility dependency files from the locked uv project."""
from pathlib import Path
import subprocess
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def main():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    if project["version"] != (ROOT / "VERSION").read_text().strip():
        raise SystemExit("pyproject.toml version must match VERSION")
    for output, options in (
        ("requirements.txt", ["--no-dev", "--no-emit-project"]),
        ("requirements-typecheck.txt", ["--only-group", "typecheck"]),
    ):
        subprocess.run(["uv", "export", "--locked", *options, "--format", "requirements-txt",
                        "--output-file", output], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
