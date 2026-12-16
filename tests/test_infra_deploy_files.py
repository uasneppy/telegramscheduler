"""The deployment files say what the README promises (read as text: CI has no YAML parser).

- The image runs docker_entrypoint.py (fixes ./data, drops root) and has a health check
  on bot/heartbeat.py; every file it copies exists.
- Every Compose service caps its json-file log.
- Images are published to ghcr.io on pushes to main and version tags, never on PRs.
- Dependabot watches pip, GitHub Actions and the Docker base image.
"""

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def _instructions(dockerfile):
    """Dockerfile instructions with continuation lines joined, comments dropped."""
    text = re.sub(r"\\\n\s*", " ", dockerfile)
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def test_dockerfile_runs_the_entrypoint_with_a_heartbeat_health_check():
    lines = _instructions(_read("Dockerfile"))
    entry = [line for line in lines if line.startswith("ENTRYPOINT")]
    assert entry == ['ENTRYPOINT ["python", "-I", "/app/docker_entrypoint.py"]']
    assert [line for line in lines if line.startswith("CMD")] == ['CMD ["python", "main.py"]']
    health = [line for line in lines if line.startswith("HEALTHCHECK")]
    assert len(health) == 1 and '"/app/bot/heartbeat.py"' in health[0]
    # The entrypoint needs root to fix ./data; it drops root itself
    assert not [line for line in lines if line.startswith("USER")]
    assert any("useradd" in line and " app" in line for line in lines)


def test_dockerfile_copies_files_that_exist():
    copies = [line.split()[1:-1] for line in _instructions(_read("Dockerfile")) if line.startswith("COPY")]
    sources = [src for group in copies for src in group]
    assert "docker_entrypoint.py" in sources
    for src in sources:
        assert os.path.exists(os.path.join(ROOT, src)), src
    assert os.path.exists(os.path.join(ROOT, "bot", "heartbeat.py"))


def test_build_context_leaves_out_the_data_folder():
    ignored = _read(".dockerignore").split()
    assert "data" in ignored


def _services(compose):
    """{service name: its block of text} for the top-level services: mapping."""
    blocks, name = {}, None
    in_services = False
    for line in compose.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" "):
            in_services = line.startswith("services:")
            name = None
            continue
        if in_services and re.match(r"^  [A-Za-z0-9_.-]+:\s*$", line):
            name = line.strip()[:-1]
            blocks[name] = ""
        elif in_services and name:
            blocks[name] += line + "\n"
    return blocks


def test_every_compose_service_caps_its_log():
    for filename in ("docker-compose.yml", "docker-compose.web.yml"):
        services = _services(_read(filename))
        assert services, filename
        for name, block in services.items():
            assert "logging:" in block, (filename, name)
            assert "driver: json-file" in block, (filename, name)
            assert re.search(r'max-size: "\d+m"', block), (filename, name)
            assert re.search(r'max-file: "\d+"', block), (filename, name)


def test_compose_still_builds_locally_and_names_the_published_image():
    compose = _read("docker-compose.yml")
    assert re.search(r"^    build: \.$", compose, re.M)
    assert re.search(r"^\s*#\s+image: ghcr\.io/uasneppy/telegramscheduler:latest$", compose, re.M)


def test_image_is_published_on_main_and_version_tags_only():
    publish = _read(".github", "workflows", "publish.yml")
    trigger = publish[publish.index("\non:"):publish.index("\npermissions:")]
    assert "pull_request" not in trigger
    assert "branches: [main]" in trigger
    assert 'tags: ["v*.*.*"]' in trigger
    assert "packages: write" in publish
    assert "images: ghcr.io/${{ github.repository }}" in publish
    assert "password: ${{ secrets.GITHUB_TOKEN }}" in publish
    assert "needs: ci" in publish and "uses: ./.github/workflows/ci.yml" in publish
    assert "workflow_call:" in _read(".github", "workflows", "ci.yml")


def test_dependabot_watches_pip_actions_and_docker():
    config = _read(".github", "dependabot.yml")
    ecosystems = re.findall(r"package-ecosystem: (\S+)", config)
    assert sorted(ecosystems) == ["docker", "github-actions", "pip"]
