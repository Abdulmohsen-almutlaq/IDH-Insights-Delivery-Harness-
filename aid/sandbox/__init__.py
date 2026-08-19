"""Sandboxed execution of model-written analysis code."""

from pathlib import Path

from aid.sandbox.docker import (
    DEFAULT_IMAGE,
    DockerSandbox,
    SandboxLimits,
    UnsafeLocalSandbox,
    build_image,
    docker_available,
    image_exists,
)
from aid.sandbox.remote import (
    RemoteSandbox,
    SandboxUnreachable,
    remote_health,
    remote_url,
)

__all__ = [
    "DEFAULT_IMAGE",
    "DockerSandbox",
    "RemoteSandbox",
    "SandboxLimits",
    "SandboxUnreachable",
    "UnsafeLocalSandbox",
    "build_image",
    "docker_available",
    "image_exists",
    "make_sandbox",
    "remote_health",
    "remote_url",
    "sandbox_preflight",
]


def make_sandbox(extract_path: Path, scripts_dir: Path, artifacts_dir: Path):
    """The sandbox a run should use.

    `AID_SANDBOX_URL` sends execution to a remote executor; unset, it is local
    Docker. Deliberately a single switch and not a merge: "where does
    model-written code run" has exactly one answer per run, and a fallback from
    an unreachable executor to local Docker would silently move company data
    onto a machine the operator chose to keep it off.
    """
    if remote_url():
        return RemoteSandbox(extract_path=extract_path, scripts_dir=scripts_dir,
                             artifacts_dir=artifacts_dir)
    return DockerSandbox(extract_path=extract_path, scripts_dir=scripts_dir,
                         artifacts_dir=artifacts_dir)


def sandbox_preflight() -> list[str]:
    """Why a run would fail before it starts. Empty means go.

    One function so `aid check`, the run preflight and the setup screen cannot
    drift into disagreeing about whether execution is available — a screen that
    says ready while `aid run` refuses is worse than no screen.
    """
    url = remote_url()
    if url:
        try:
            reply = remote_health()
        except (SandboxUnreachable, ValueError) as exc:
            return [f"the sandbox executor at {url} did not answer: {exc}"]
        if not reply.get("ok", True):
            detail = reply.get("detail") or reply
            return [f"the sandbox executor at {url} reports it is not ready: {detail}"]
        return []

    if not docker_available():
        return [("the Docker daemon is not reachable — start Docker Desktop, or point "
                 "AID_SANDBOX_URL at a remote executor")]
    if not image_exists(DEFAULT_IMAGE):
        return [f"the sandbox image {DEFAULT_IMAGE} is missing — build it with `aid build`"]
    return []
