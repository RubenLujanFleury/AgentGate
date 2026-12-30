"""Static checks on the Tempo stack: compose profiles, pinned images, and the two Tempo configs.

The live round trip (write, read, restart, retention delete) is in tests/integration/test_tempo.py
and runs only when TEMPO_URL is set.
"""

from pathlib import Path
from typing import Any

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
