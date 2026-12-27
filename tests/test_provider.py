from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import ConfigFactory
from helpers import StageProvider, StubProvider, inspection, keep_all, no_semantic_nominations
from test_decision_requests_acceptance import _create_decision_archive

import meditate.plan as plan_module
from meditate.analyst import ANALYST_PROMPT, ANALYST_SCHEMA, analyst_system_prompt, run_analysis
from meditate.config import Config, default_config_text, load_config
from meditate.decisions import resolve_decision
from meditate.models import RunUsage
from meditate.plan import PLAN_SCHEMA, SYSTEM_PROMPT, create_plan, plan_system_prompt
from meditate.provider import AnthropicProvider, effective_system_prompt
from meditate.util import MeditateError, canonical_json_bytes, sha256_text

SCHEMA: dict[str, Any] = {"type": "object", "required": ["schema_version"]}


def _with_schema(config: Config, **limits: int) -> Config:
    return replace(config, llm=replace(config.llm, schema_in_prompt=True, **limits))


def _limited(config: Config, limit: int) -> Config:
    return replace(
        config,
        llm=replace(config.llm, max_input_tokens=limit, max_total_input_tokens=limit * 2),
    )


def _added(config: Config) -> int:
    return len(plan_system_prompt(_with_schema(config)).encode("utf-8")) - len(
        SYSTEM_PROMPT.encode("utf-8")
    )


def test_the_prompt_is_unchanged_by_default(config_factory: ConfigFactory) -> None:
    config, _targets = config_factory()
    assert plan_system_prompt(config) == SYSTEM_PROMPT
    assert analyst_system_prompt(config) == ANALYST_PROMPT


def test_schema_in_prompt_ends_the_prompt_with_the_exact_schema(
    config_factory: ConfigFactory,
) -> None:
    config, _targets = config_factory()
    system = effective_system_prompt(_with_schema(config), "Consolidate the rules.", SCHEMA)
    assert system.startswith("Consolidate the rules.")
    assert json.loads(system.rsplit("\n", 1)[1]) == SCHEMA


def test_the_structured_output_request_is_sent_either_way(
    config_factory: ConfigFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-test-key")
    config, _targets = config_factory()
    requests: list[dict[str, Any]] = []

    def create(**kwargs: Any) -> SimpleNamespace:
        requests.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="{}")],
            stop_reason="end_turn",
            model="synthetic-model",
            usage=SimpleNamespace(input_tokens=1, output_tokens=1),
        )

    provider = AnthropicProvider(_with_schema(config))
    provider.client = SimpleNamespace(messages=SimpleNamespace(create=create))  # type: ignore[assignment]
    provider.complete(system="Consolidate the rules.", payload="{}", schema=SCHEMA)
    assert requests[0]["system"] == "Consolidate the rules."
    assert requests[0]["output_config"]["format"]["schema"] == SCHEMA


class _RecordingProvider(StageProvider):
    """A stage provider that keeps the system prompt each stage was sent."""

    def __init__(self) -> None:
        super().__init__(no_semantic_nominations, keep_all)
        self.systems: dict[str, str] = {}

    def complete(
        self, *, system: str, payload: str, schema: dict[str, Any]
    ) -> tuple[str, RunUsage]:
        stage = "analyst" if json.loads(payload).get("stage") == "semantic_analysis" else "plan"
        self.systems[stage] = system
        return super().complete(system=system, payload=payload, schema=schema)


@pytest.mark.parametrize("schema_in_prompt", [False, True])
def test_the_recorded_hashes_are_of_the_prompts_as_sent(
    config_factory: ConfigFactory, monkeypatch: pytest.MonkeyPatch, schema_in_prompt: bool
) -> None:
    config, _targets = config_factory()
    config = replace(config, llm=replace(config.llm, schema_in_prompt=schema_in_prompt))
    provider = _RecordingProvider()
    analysis = run_analysis(config, inspection(config, ()), {}, provider=provider)
    assert analysis.artifact["prompt_sha256"] == sha256_text(provider.systems["analyst"])
    assert (json.dumps("schema_version") in provider.systems["analyst"]) is schema_in_prompt

    stub = _RecordingProvider()
    plan = create_plan(config, provider=stub, inspection=inspection(config, ()))
    assert plan.prompt_sha256 == sha256_text(stub.systems["plan"])


def test_rewording_the_added_text_misses_the_analyst_cache_and_drifts_a_plan(
    config_factory: ConfigFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _targets = config_factory()
    config = _with_schema(config)
    provider = _RecordingProvider()
    inspected = inspection(config, ())
    run_analysis(config, inspected, {}, provider=provider)
    assert run_analysis(config, inspected, {}, provider=provider).artifact["cache_hit"] is True
    before = sha256_text(plan_system_prompt(config))

    def reworded(config: Config, prompt: str, schema: dict[str, Any]) -> str:
        return effective_system_prompt(config, prompt, schema) + "\nReturn JSON only."

    monkeypatch.setattr("meditate.analyst.effective_system_prompt", reworded)
    monkeypatch.setattr(plan_module, "effective_system_prompt", reworded)
    assert run_analysis(config, inspected, {}, provider=provider).artifact["cache_hit"] is False
    assert sha256_text(plan_system_prompt(config)) != before


def test_the_analyst_refuses_a_prompt_the_added_schema_pushes_over_budget(
    config_factory: ConfigFactory,
) -> None:
    config, _targets = config_factory()
    fits = (
        len(ANALYST_PROMPT.encode("utf-8"))
        + len(canonical_json_bytes({"stage": "semantic_analysis"}))
        + len(canonical_json_bytes(ANALYST_SCHEMA))
    )
    config = _limited(config, fits)
    provider = _RecordingProvider()
    inspected = inspection(config, ())
    with pytest.raises(MeditateError) as error:
        run_analysis(_with_schema(config), inspected, {}, provider=provider)
    assert error.value.code == "input_budget_exceeded"
    assert provider.calls == 0
    run_analysis(config, inspected, {}, provider=provider)
    assert provider.calls == 1


def test_planning_refuses_a_prompt_the_added_schema_pushes_over_budget(
    config_factory: ConfigFactory,
) -> None:
    config, _targets = config_factory()
    inspected = inspection(config, ())
    provider = StubProvider(keep_all)
    _packet, _data, _schema, fits, _dropped = plan_module._packet(inspected, config)
    # Planning adds a little context of its own, far less than the schema.
    config = _limited(config, fits + _added(config) // 2)
    with pytest.raises(MeditateError) as error:
        create_plan(_with_schema(config), provider=provider, inspection=inspected)
    assert error.value.code == "input_budget_exceeded"
    assert provider.calls == 0
    create_plan(config, provider=provider, inspection=inspected)
    assert provider.calls == 1


@pytest.mark.parametrize("schema_in_prompt", [False, True])
def test_a_replan_refuses_a_prompt_the_added_schema_pushes_over_budget(
    config_factory: ConfigFactory, schema_in_prompt: bool
) -> None:
    def factory(*args: Any, **kwargs: Any) -> tuple[Config, tuple[Path, ...]]:
        config, targets = config_factory(*args, **kwargs)
        return (_with_schema(config) if schema_in_prompt else config), targets

    archive = _create_decision_archive(factory)
    off = replace(archive.config, llm=replace(archive.config.llm, schema_in_prompt=False))
    packet = (
        archive.config.data_root / "runs" / archive.plan.run_id / "evidence.json"
    ).read_bytes()
    parent = (
        len(SYSTEM_PROMPT.encode("utf-8")) + len(packet) + len(canonical_json_bytes(PLAN_SCHEMA))
    )
    # The operator's decision adds less to the packet than the schema adds to
    # the prompt, so this limit admits the replan only without the schema.
    config = _limited(archive.config, parent + _added(off) - 1)
    provider = StubProvider(keep_all)
    provider.name = config.llm.provider
    provider.model = config.llm.model

    def replan() -> None:
        resolve_decision(
            config,
            archive.plan.run_id,
            archive.request["request_id"],
            choice="a",
            provider=provider,
        )

    if schema_in_prompt:
        with pytest.raises(MeditateError) as error:
            replan()
        assert error.value.code == "input_budget_exceeded"
        assert provider.calls == 0
    else:
        replan()
        assert provider.calls == 1


def test_each_stage_is_charged_for_its_own_added_text(config_factory: ConfigFactory) -> None:
    config, _targets = config_factory()
    inspected = inspection(config, ())
    added = {}
    for for_analyst in (True, False):
        estimates = [
            plan_module._packet(inspected, item, for_analyst=for_analyst)[3]
            for item in (config, _with_schema(config))
        ]
        added[for_analyst] = estimates[1] - estimates[0]
    assert added[False] == _added(config)
    assert added[True] == len(analyst_system_prompt(_with_schema(config)).encode("utf-8")) - len(
        ANALYST_PROMPT.encode("utf-8")
    )
    assert added[True] < added[False]


def test_schema_in_prompt_is_a_documented_boolean(tmp_path: Path) -> None:
    text = default_config_text()
    assert "schema_in_prompt = false" in text
    path = tmp_path / "meditate.toml"
    path.write_text(text.replace("schema_in_prompt = false", "schema_in_prompt = true"))
    path.chmod(0o600)
    assert load_config(path).llm.schema_in_prompt is True
    path.write_text(text.replace("schema_in_prompt = false", 'schema_in_prompt = "yes"'))
    with pytest.raises(MeditateError):
        load_config(path)
