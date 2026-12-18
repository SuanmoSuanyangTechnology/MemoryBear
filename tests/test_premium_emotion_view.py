"""Monolith-side (premium) emotion view adapters: 4.1, 4.2 and the strategy rows.

Storage is JSONB, so these tests drive the services with an in-memory repository
instead of a database. What they pin is the API contract: the catalog answers one
group per primary, a primary answers its own defaults, and a submitted primary row
lands on all of its leaves with one shared policy.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from redbear_model.emotion.contracts import (
    LEAF_NAMES,
    PRIMARY_NAMES,
    PRIMARY_TO_LEAVES,
)
from redbear_model.emotion.taxonomy import PRIMARY_DEFAULT_POLICIES

# `premium` lives at the repository root, `app` inside core/api.
for _parent in (
    Path(__file__).resolve().parents[1] / "api",
    Path(__file__).resolve().parents[2],
):
    sys.path.insert(0, str(_parent))


def _row(code: str) -> SimpleNamespace:
    _polarity, tone, do_list, avoid_list = PRIMARY_DEFAULT_POLICIES[code]
    return SimpleNamespace(
        emotion_code=code,
        emotion_label=PRIMARY_NAMES[code][0],
        polarity=_polarity,
        default_tone=tone,
        default_do_list=list(do_list),
        default_avoid_list=list(avoid_list),
    )


CATALOG = {code: _row(code) for code in PRIMARY_TO_LEAVES}


class FakeEmotionRepository:
    """Same filter the SQL repository applies: code / label / default tone."""

    def __init__(self, rows):
        self.rows = rows

    async def list_all(self, keyword=None, polarity=None):
        needle = (keyword or "").strip().casefold()
        return [
            row
            for row in self.rows.values()
            if not needle
            or any(
                needle in value.casefold()
                for value in (row.emotion_code, row.emotion_label, row.default_tone or "")
            )
        ]

    async def get_by_code(self, code):
        return self.rows.get(code)


def _emotion_service():
    from premium.memory.ontology.services.emotion_service import EmotionService

    service = EmotionService(SimpleNamespace())
    service.repo = FakeEmotionRepository(CATALOG)
    return service


@pytest.mark.asyncio
async def test_catalog_answers_one_group_per_primary_with_all_its_leaves():
    data = await _emotion_service().list_emotions()

    assert data.total == 7
    assert [item.emotion_code for item in data.items] == list(PRIMARY_TO_LEAVES)
    assert [child.emotion_code for item in data.items for child in item.children] == [leaf for leaves in PRIMARY_TO_LEAVES.values() for leaf in leaves]
    for item in data.items:
        primary = item.emotion_code
        assert item.emotion_label == PRIMARY_NAMES[primary][0]
        assert item.polarity == PRIMARY_DEFAULT_POLICIES[primary][0]
        assert item.parent_emotion_code is None
        assert [child.emotion_label for child in item.children] == [
            LEAF_NAMES[code][0] for code in PRIMARY_TO_LEAVES[primary]
        ]


@pytest.mark.asyncio
async def test_a_keyword_hit_keeps_the_whole_group_for_the_tick_list():
    data = await _emotion_service().list_emotions(keyword="impatience")

    (group,) = data.items
    assert group.emotion_code == "conflict_repair"
    assert [child.emotion_code for child in group.children] == list(
        PRIMARY_TO_LEAVES["conflict_repair"]
    )
    assert data.polarity_counts.all == 1


@pytest.mark.asyncio
async def test_polarity_filters_groups_not_leaves():
    data = await _emotion_service().list_emotions(polarity="neutral")

    assert [item.emotion_code for item in data.items] == [
        primary
        for primary in PRIMARY_TO_LEAVES
        if PRIMARY_DEFAULT_POLICIES[primary][0] == "neutral"
    ]


@pytest.mark.asyncio
async def test_a_primary_detail_answers_its_static_default_and_has_no_parent():
    detail = await _emotion_service().get_emotion("conflict_repair")

    assert detail.parent_emotion_code is None
    assert detail.emotion_code == "conflict_repair"
    assert detail.default_tone == PRIMARY_DEFAULT_POLICIES["conflict_repair"][1]
    assert detail.default_do_list == list(PRIMARY_DEFAULT_POLICIES["conflict_repair"][2])


@pytest.mark.asyncio
async def test_a_leaf_detail_answers_its_primary_policy_and_own_criteria():
    detail = await _emotion_service().get_emotion("frustration")

    assert detail.parent_emotion_code == "conflict_repair"
    assert detail.default_tone == PRIMARY_DEFAULT_POLICIES["conflict_repair"][1]
    assert detail.decision_criteria


def test_expanding_a_primary_row_stores_policy_and_selection_together():
    from premium.memory.ontology.schemas import EmotionStrategyInput
    from premium.memory.ontology.services.ontology_service import OntologyService

    plan = OntologyService._plan_strategies(
        [EmotionStrategyInput(emotion_code="conflict_repair", tone="t", selected_secondary_codes=[])], {},
    )
    (row,) = plan.writes
    assert row.emotion_code == "conflict_repair"
    assert row.selected_secondary_codes == ()
    assert row.tone == "t"


def test_detail_returns_the_persisted_empty_selection_and_policy():
    from premium.memory.ontology.services.ontology_service import OntologyService

    row = SimpleNamespace(
        emotion_code="conflict_repair", tone="saved", do_list=["d"], avoid_list=[],
        selected_secondary_codes=[],
    )
    (item,) = OntologyService._primary_strategies([(row, "冲突", "negative")])
    assert item.emotion_code == "conflict_repair"
    assert item.selected_secondary_codes == []
    assert (item.tone, item.do_list, item.avoid_list) == ("saved", ["d"], [])


@pytest.mark.asyncio
async def test_custom_policy_uses_exact_leaf_even_when_default_has_the_missing_leaf():
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from premium.memory.ontology.services.emotion_reply_policy_service import (
        EmotionReplyPolicyProvider,
    )

    app, tenant, custom, default = (uuid4() for _ in range(4))
    custom_rows = {
        'anger': {'tone': 'calm', 'do_list': ['listen'], 'avoid_list': ['argue']},
        'frustration': {'tone': 'help', 'do_list': ['solve'], 'avoid_list': ['dismiss']},
    }
    repo = AsyncMock()
    repo.app_tenant_id.return_value = tenant
    repo.bound_ontology.return_value = SimpleNamespace(
        ontology_id=custom, tenant_id=tenant, is_system_default=False,
    )
    repo.default_ontology.return_value = SimpleNamespace(ontology_id=default)
    repo.strategies.side_effect = {
        custom: custom_rows,
        default: {'impatience': {'tone': 'default', 'do_list': [], 'avoid_list': []}},
    }.__getitem__
    cache = AsyncMock()
    cached = {}
    cache.get.side_effect = cached.get
    cache.set.side_effect = lambda key, value, **kwargs: cached.update({key: value})
    provider = EmotionReplyPolicyProvider(
        session_factory=MagicMock(), repository_factory=lambda db: repo,
        redis_factory=lambda: cache,
    )
    for leaf in ('frustration', 'anger'):
        strategy = await provider.get_strategy(app, tenant, leaf)
        assert strategy == {
            'ontology_id': str(custom), 'ontology_source': 'custom',
            'emotion_code': leaf, **custom_rows[leaf],
        }
    assert await provider.get_strategy(app, tenant, 'impatience') is None
    assert await provider.get_strategy(app, tenant, 'conflict_repair') is None


def test_partial_selection_and_omitted_policy_fields_use_primary_catalog():
    from premium.memory.ontology.schemas import EmotionStrategyInput
    from premium.memory.ontology.services.ontology_service import OntologyService

    primary = "conflict_repair"
    edit = EmotionStrategyInput(
        emotion_code=primary, tone="t", avoid_list=[],
        selected_secondary_codes=["impatience", "frustration"],
    )
    (row,) = OntologyService._plan_strategies([edit], {}).writes
    assert row.selected_secondary_codes == ("frustration", "impatience")
    assert OntologyService._merged_strategy_values(row, CATALOG[primary]) == (
        "t", CATALOG[primary].default_do_list, [],
    )


def test_invalid_selection_is_reported_as_a_parameter_error():
    from premium.memory.ontology.errors import OntologyError
    from premium.memory.ontology.schemas import EmotionStrategyInput
    from premium.memory.ontology.services.ontology_service import OntologyService

    with pytest.raises(OntologyError, match="selected_secondary_codes"):
        OntologyService._plan_strategies([
            EmotionStrategyInput(emotion_code="conflict_repair", selected_secondary_codes=["joy"])
        ], {})


@pytest.mark.asyncio
async def test_runtime_projects_only_selected_leaves_and_skips_empty_neutral():
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from premium.memory.ontology.repositories.emotion_reply_policy_repository import (
        EmotionReplyPolicyRepository,
    )

    db = AsyncMock()
    result = db.execute.return_value = MagicMock()
    result.scalars.return_value.all.return_value = [
        SimpleNamespace(emotion_code="neutral", selected_secondary_codes=[]),
        SimpleNamespace(emotion_code="conflict_repair", selected_secondary_codes=["anger"],
                        tone="edited", do_list=[], avoid_list=[]),
    ]
    assert await EmotionReplyPolicyRepository(db).strategies(uuid4()) == {
        "anger": {"tone": "edited", "do_list": [], "avoid_list": []},
    }
