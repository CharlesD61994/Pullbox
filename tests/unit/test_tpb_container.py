"""Guard the opt-in TPB channel independently from upstream release automation."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("publish", [False, True])
def test_manual_tpb_channel(publish: bool) -> None:
    workflow = "docker-release" if publish else "docker-validate"
    jobs = yaml.safe_load((ROOT / f".github/workflows/{workflow}.yml").read_text())["jobs"]
    job = jobs["tpb-image"]
    gate = job["if"]
    assert gate.split(" && ") == [
        "github.event_name == 'workflow_dispatch'",
        "github.ref == 'refs/heads/feature/tpb-assembly'",
        "github.repository == 'CharlesD61994/Pullbox'",
    ]
    assert f"!({gate})" in jobs["build" if publish else "full_ci_check"]["if"]
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["env"]["TPB_BASE"] == "${{ vars.TPB_BASE || 'public' }}"
    checkout, dhi, build, scan, *publication = job["steps"]
    assert checkout["with"]["persist-credentials"] is False
    assert dhi["if"] == "env.TPB_BASE == 'dhi'"
    assert build["run"] == "bash scripts/build_tpb_image.sh"
    assert scan["with"]["image"] == "pullbox:${{ steps.image.outputs.tag }}"
    assert scan["with"]["fail-build"] is True
    assert scan["with"]["severity-cutoff"] == "high"
    assert scan["with"].get("only-fixed", False) is False
    assert scan["with"]["config"] == ".grype.yaml"
    assert all("continue-on-error" not in step for step in job["steps"])
    if publish:
        assert job["permissions"] == {"contents": "read", "packages": "write"}
        login, push = publication
        assert login["with"]["registry"] == "ghcr.io"
        assert login["with"]["password"] == "${{ secrets.GITHUB_TOKEN }}"
        assert push["env"]["PACKAGE"] == "ghcr.io/charlesd61994/pullbox-tpb"
        assert 'docker push "$PACKAGE:$TAG"' in push["run"]
        assert "latest" not in push["run"]
    else:
        assert job["permissions"] == {"contents": "read"}
        assert not publication


def test_public_image_preserves_production_entrypoint_and_dependencies() -> None:
    upstream = (ROOT / "docker/Dockerfile").read_text()
    public = (ROOT / "docker/Dockerfile.public").read_text()
    assert "dhi.io/" in upstream and "dhi.io/" not in public
    assert "FROM python:3.14-alpine3.25@sha256:" in public
    assert "apk upgrade --no-cache" in public
    for floor in (
        "busybox>=1.38.0-r13",
        "sqlite-libs>=3.54.1-r1",
        "libcurl>=8.24.0",
        "7zip>=26.06",
    ):
        assert floor in public
    assert public.partition("VOLUME /data")[2] == upstream.partition("VOLUME /data")[2]
    for line in upstream.splitlines():
        if line.startswith(("ARG MEGA_SDK_SOURCE_", "    PULLBOX_DB_URL=")):
            assert line in public
    assert 'pip install --no-cache-dir --no-compile ".[prod]"' in public
    assert public.count("sha256sum -c -") == 2
    for required in ("7zip", "poppler-utils", "unrar", "pullbox-mega-bridge", "alembic/"):
        assert required in public


def test_public_migrations_are_searchable_and_root_owned_on_docker_28() -> None:
    runtime = (ROOT / "docker/Dockerfile.public").read_text().split("AS runtime\n", 1)[1]
    # The old builder interprets u=rwX,go=rX as 0644 even on directories.
    copy = runtime.index("COPY --chown=0:0 alembic/ /app/alembic/")
    permissions = runtime[copy : runtime.index("USER 65532:65532")]
    assert "find /app/alembic -type d -exec chmod 0755" in permissions
    assert "find /app/alembic -type f -exec chmod 0644" in permissions
    assert "--chmod=" not in permissions


def test_grype_alpine_rules_are_limited_to_the_signed_busybox_backport() -> None:
    config = yaml.safe_load((ROOT / ".grype.yaml").read_text())
    assert config["show-suppressed"] is True
    rules = [
        rule
        for rule in config["ignore"]
        if rule["vulnerability"] == "CVE-2026-38755" or rule.get("package", {}).get("type") == "apk"
    ]
    assert rules == [
        {
            "vulnerability": "CVE-2026-38755",
            "package": {"name": package, "version": "1.38.0-r13", "type": "apk"},
        }
        for package in ("busybox", "busybox-binsh", "ssl_client")
    ]
