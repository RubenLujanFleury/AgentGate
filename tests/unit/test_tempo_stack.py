"""Static checks on the Tempo stack: compose profiles, pinned images, the two Tempo configs, and
the make target's TEMPO_MODE handling.

The live write-and-read round trip is in tests/integration/test_tempo.py and runs only when
TEMPO_URL is set. Restart and retention-delete checks are not automated yet (retention is #54).
"""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SERVICES: dict[str, Any] = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf8"))[
    "services"
]
MONOLITHIC: dict[str, Any] = yaml.safe_load(
    (ROOT / "deploy/tempo/monolithic.yaml").read_text(encoding="utf8")
)
DISTRIBUTED: dict[str, Any] = yaml.safe_load(
    (ROOT / "deploy/tempo/distributed.yaml").read_text(encoding="utf8")
)


def _tempo_services(profile: str) -> dict[str, Any]:
    return {name: s for name, s in SERVICES.items() if profile in s.get("profiles", [])}


def _find_key(node: Any, key: str) -> list[Any]:
    """Every value stored under `key` anywhere in a nested mapping or list."""
    found: list[Any] = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                found.append(v)
            found.extend(_find_key(v, key))
    elif isinstance(node, list):
        for item in node:
            found.extend(_find_key(item, key))
    return found


def test_tempo_rustfs_and_kafka_images_are_pinned() -> None:
    images = [s.get("image", "") for s in SERVICES.values()]
    for repo in ("grafana/tempo", "rustfs/rustfs", "apache/kafka"):
        matching = [image for image in images if image.startswith(repo + ":")]
        assert matching, f"compose.yaml has no pinned {repo} image"
        for image in matching:
            assert not image.endswith(":latest"), f"{image} must be pinned, not latest"


def test_monolithic_mode_is_one_tempo_process_with_no_kafka() -> None:
    mono = _tempo_services("tempo-monolithic")
    assert list(mono) == ["tempo"]
    assert all(
        "apache/kafka" not in s.get("image", "") for s in mono.values()
    ), "monolithic mode must not start Kafka"
    assert "-target=all" in mono["tempo"]["command"]
    assert _find_key(MONOLITHIC, "ingest") == [], "monolithic config must not set ingest"


def test_distributed_mode_starts_kafka_and_each_component() -> None:
    dist = _tempo_services("tempo-distributed")
    images = {s.get("image", "") for s in dist.values()}
    assert any(image.startswith("apache/kafka:") for image in images)
    targets = {
        flag.removeprefix("-target=")
        for s in dist.values()
        if "grafana/tempo" in s.get("image", "")
        for flag in s["command"]
        if flag.startswith("-target=")
    }
    assert targets == {
        "distributor",
        "live-store",
        "block-builder",
        "backend-scheduler",
        "backend-worker",
        "querier",
        "query-frontend",
    }
    assert _find_key(DISTRIBUTED, "ingest") != [], "distributed config must set ingest.kafka"


def test_both_modes_read_and_write_the_same_rustfs_bucket() -> None:
    mono = MONOLITHIC["storage"]["trace"]
    dist = DISTRIBUTED["storage"]["trace"]
    assert mono["backend"] == dist["backend"] == "s3"
    assert mono["s3"]["bucket"] == dist["s3"]["bucket"] == "tempo"
    assert mono["s3"]["endpoint"] == dist["s3"]["endpoint"] == "rustfs:9000"


def test_both_modes_apply_trace_retention_from_the_environment() -> None:
    for config in (MONOLITHIC, DISTRIBUTED):
        values = _find_key(config, "block_retention")
        assert values, "no block_retention key in the config"
        assert all(value == "${TRACE_RETENTION}" for value in values)


def test_observability_profile_holds_rustfs_and_its_bucket_init() -> None:
    observability = _tempo_services("observability")
    assert "rustfs" in observability
    assert "rustfs-init" in observability
    assert "rustfs/rustfs:" in observability["rustfs"]["image"]


def test_worker_dials_the_scheduler_on_its_grpc_port() -> None:
    # Tempo's scheduler serves gRPC on 9095 (the default grpc_listen_port). Port 3200 is HTTP, and
    # a gRPC client that dials it fails with "http2: frame too large".
    assert DISTRIBUTED["backend_worker"]["backend_scheduler_addr"] == "backend-scheduler:9095"


def test_kafka_writes_its_logs_to_the_mounted_volume() -> None:
    kafka = SERVICES["kafka"]
    log_dirs = kafka["environment"]["KAFKA_LOG_DIRS"]
    mounts = [volume.split(":")[1] for volume in kafka["volumes"]]
    assert log_dirs in mounts, "KAFKA_LOG_DIRS must point at the kafka-data volume's mount path"


def test_live_store_joins_a_seed_other_than_itself() -> None:
    # A restarted live-store that only joins itself never rejoins the ring, so the distributor
    # reports "InstancesCount <= 0" and writes fail until the whole stack restarts.
    seeds = DISTRIBUTED["memberlist"]["join_members"]
    assert any(not seed.startswith("live-store:") for seed in seeds), seeds


@pytest.mark.skipif(shutil.which("make") is None, reason="needs make")
@pytest.mark.parametrize(
    ("env_file_mode", "env_mode", "expected_profile"),
    [
        ("distributed", None, "tempo-distributed"),  # .env is honoured
        ("distributed", "monolithic", "tempo-monolithic"),  # the shell wins over .env
        (None, None, "tempo-monolithic"),  # neither set: monolithic default
    ],
)
def test_make_observability_up_reads_tempo_mode_from_env_file(
    tmp_path: Path, env_file_mode: str | None, env_mode: str | None, expected_profile: str
) -> None:
    # `make -n` prints the docker command without running it. The .env lives in tmp_path, so the
    # real .env is never read.
    shutil.copy(ROOT / "Makefile", tmp_path / "Makefile")
    if env_file_mode is not None:
        (tmp_path / ".env").write_text(f"TEMPO_MODE={env_file_mode}\n", encoding="utf8")
    env = {k: v for k, v in os.environ.items() if k != "TEMPO_MODE"}
    if env_mode is not None:
        env["TEMPO_MODE"] = env_mode
    result = subprocess.run(
        ["make", "-n", "observability-up"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert f"--profile {expected_profile}" in result.stdout, result.stdout


@pytest.mark.skipif(shutil.which("make") is None, reason="needs make")
@pytest.mark.parametrize(
    ("tempo_mode", "query_url", "otlp_endpoint"),
    [
        ("distributed", "http://query-frontend:3200", "distributor:4318"),
        ("monolithic", "http://tempo:3200", "tempo:4318"),
    ],
)
def test_make_sets_tempo_addresses_for_each_mode(
    tmp_path: Path, tempo_mode: str, query_url: str, otlp_endpoint: str
) -> None:
    # Grafana reads TEMPO_QUERY_URL and the Collector reads TEMPO_OTLP_ENDPOINT. Each mode names
    # different services, so the Makefile sets both. `make -n` only prints the command. The .env
    # lives in tmp_path, so the real .env is never read.
    shutil.copy(ROOT / "Makefile", tmp_path / "Makefile")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("TEMPO_MODE", "TEMPO_QUERY_URL", "TEMPO_OTLP_ENDPOINT")
    }
    env["TEMPO_MODE"] = tempo_mode
    result = subprocess.run(
        ["make", "-n", "observability-up"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert f"TEMPO_QUERY_URL={query_url}" in result.stdout, result.stdout
    assert f"TEMPO_OTLP_ENDPOINT={otlp_endpoint}" in result.stdout, result.stdout


def test_integration_test_variables_never_share_a_name_with_make_variables() -> None:
    # TEMPO_QUERY_URL is an in-network address for the Makefile (Compose), but the integration
    # test needs a host address. The test reads TEMPO_TEST_* names, which the Makefile never sets
    # or passes to Compose.
    integration = (ROOT / "tests/integration/test_tempo.py").read_text(encoding="utf8")
    makefile = (ROOT / "Makefile").read_text(encoding="utf8")
    assert 'os.environ.get("TEMPO_TEST_QUERY_URL")' in integration
    assert 'os.environ.get("TEMPO_QUERY_URL")' not in integration
    assert "TEMPO_TEST_" not in makefile
