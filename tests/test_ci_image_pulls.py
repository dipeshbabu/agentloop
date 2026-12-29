"""Exercise the same registry fallback that runs before kind cluster creation."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/pull-official-image.sh"
NODE = "kindest/node:v1.37.0@sha256:" + "a" * 64


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="Linux CI helper")
@pytest.mark.parametrize(
    ("image", "registries"),
    [
        (NODE, ["mirror.gcr.io", "docker.io"]),
        ("postgres:16-alpine", ["public.ecr.aws/docker/library", "mirror.gcr.io/library"]),
    ],
)
def test_pull_falls_back_without_changing_namespace_or_digest(tmp_path, image, registries):
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'test "$1" = pull && test "$2" = --quiet || exit 2\n'
        'echo "$3" >> attempts\n'
        'test "$3" = "$EXPECTED"\n',
        encoding="utf-8",
    )
    docker.chmod(0o700)
    expected = [f"{registry}/{image}" for registry in registries]
    result = subprocess.run(
        ["bash", str(SCRIPT), image],
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "EXPECTED": expected[-1],
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert (tmp_path / "attempts").read_text(encoding="utf-8").splitlines() == expected
    assert result.stdout.strip() == expected[-1]
