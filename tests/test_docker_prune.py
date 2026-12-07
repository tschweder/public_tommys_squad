"""scripts/docker_prune.py: only dangling/unused-anonymous things, never named volumes."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import docker_prune  # noqa: E402


def test_prune_verbs_never_name_a_volume_or_use_all():
    flat = [" ".join(argv) for argv in docker_prune.prune_commands(5)]
    assert flat[0] == "docker image prune -f"
    assert all("--all" not in line and " -a" not in line for line in flat)
    assert "docker volume prune -f" in flat  # anonymous only on Docker >= 23
    assert "--keep-storage 5GB" in flat[1]


def test_only_the_newest_overlay_of_each_project_is_kept():
    listing = ("tomsquad-worker-click:bbb\ntomsquad-worker-click:aaa\n"
               "tomsquad-worker-pluggy:ccc\ntomsquad-worker-base:1\n"
               "tomsquad-app:latest\npostgres:17-alpine\n")
    assert docker_prune.superseded_overlays(listing) == ["tomsquad-worker-click:aaa"]


def test_gate_hook_is_opt_out(monkeypatch):
    called = []
    monkeypatch.setattr(docker_prune, "run", lambda *a, **k: called.append(1))
    monkeypatch.delenv("TOMSQUAD_DOCKER", raising=False)
    docker_prune.after_gate()
    monkeypatch.setenv("TOMSQUAD_DOCKER", "1")
    monkeypatch.setenv("DOCKER_PRUNE", "0")
    docker_prune.after_gate()
    assert not called
    monkeypatch.delenv("DOCKER_PRUNE")
    docker_prune.after_gate()
    assert called == [1]


def test_the_base_images_tags_are_never_swept():
    """The base image is not a project overlay: every one of its tags stays.

    ``superseded_overlays`` matches the ``tomsquad-worker-`` prefix, and the base's
    repository (``tomsquad-worker-base``) starts with it too. A rule that keeps
    only the newest tag per repository therefore deletes the base between gate
    runs; the next gate rebuilds it, and that rebuild is what races (measured
    2026-11-08). Only a project's overlays are pruned.
    """
    listing = ("tomsquad-worker-base:1\n"
               "tomsquad-worker-base:1-aaaa\n"
               "tomsquad-worker-base:1-bbbb\n"
               "tomsquad-worker-pluggy:ccc\n"
               "tomsquad-worker-pluggy:aaa\n")

    removal = docker_prune.superseded_overlays(listing)

    swept_base = [ref for ref in removal
                  if ref.rsplit(":", 1)[0] == "tomsquad-worker-base"]
    assert swept_base == [], f"the base image's own tags were swept: {swept_base}"
    assert "tomsquad-worker-pluggy:aaa" in removal, removal
