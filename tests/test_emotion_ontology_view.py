"""Ontology-facing primary/leaf selection and write-plan contracts."""

import pytest
from redbear_model.emotion.contracts import LEAF_TO_PRIMARY, PRIMARY_TO_LEAVES
from redbear_model.emotion.ontology_view import (
    PRIMARY_ORDER, EmotionCodeError, StrategySubmission, expand_strategy_inputs,
    plan_strategy_writes,
)

PRIMARY = "conflict_repair"
OTHER = "emotional_support"
POLICY = ("已编辑", ("先确认",), ("避免猜测",))


def test_taxonomy_has_seven_primaries_and_thirty_leaves():
    assert PRIMARY_ORDER == tuple(PRIMARY_TO_LEAVES)
    assert len(PRIMARY_ORDER) == 7
    assert len(LEAF_TO_PRIMARY) == 30


def test_omitted_selection_means_all_and_empty_means_none():
    assert expand_strategy_inputs([(PRIMARY, None)]) == ((PRIMARY, PRIMARY_TO_LEAVES[PRIMARY]),)
    assert expand_strategy_inputs([(PRIMARY, ())]) == ((PRIMARY, ()),)


def test_selection_is_normalized_to_taxonomy_order():
    leaves = PRIMARY_TO_LEAVES[PRIMARY]
    assert expand_strategy_inputs([(PRIMARY, (leaves[2], leaves[0], leaves[2]))]) == (
        (PRIMARY, (leaves[0], leaves[2])),
    )


@pytest.mark.parametrize("alias,leaf", [("fear", "anxiety"), ("surprise", "neutral")])
def test_legacy_leaf_alias_maps_to_its_primary(alias, leaf):
    assert expand_strategy_inputs([(alias, None)]) == ((LEAF_TO_PRIMARY[leaf], (leaf,)),)


def test_legacy_siblings_merge_in_taxonomy_order():
    plan = plan_strategy_writes([
        StrategySubmission("frustration", "ignored", (), ()),
        StrategySubmission("anger", "leaf policy", ("d",), ("a",)),
    ], {})
    (write,) = plan.writes
    assert write.emotion_code == PRIMARY
    assert write.selected_secondary_codes == ("anger", "frustration")
    assert (write.tone, write.do_list, write.avoid_list) == ("leaf policy", ("d",), ("a",))


def test_new_or_existing_group_saves_an_empty_selection():
    for stored in ({}, {PRIMARY: (*POLICY, ("anger", "frustration"))}):
        plan = plan_strategy_writes([StrategySubmission(PRIMARY, *POLICY, ())], stored)
        (write,) = plan.writes
        assert write.emotion_code == PRIMARY
        assert write.selected_secondary_codes == ()
        assert (write.tone, write.do_list, write.avoid_list) == POLICY
        assert plan.deletes == ()


def test_unchanged_empty_policy_is_a_noop():
    assert plan_strategy_writes(
        [StrategySubmission(PRIMARY, *POLICY, ())], {PRIMARY: (*POLICY, ())},
    ).writes == ()


def test_omitted_primary_rows_are_deleted_and_minimum_one_is_required():
    plan = plan_strategy_writes(
        [StrategySubmission(OTHER, *POLICY, ())],
        {PRIMARY: (*POLICY, ()), OTHER: (*POLICY, ())},
    )
    assert plan.deletes == (PRIMARY,)
    with pytest.raises(EmotionCodeError, match="至少 1 条"):
        plan_strategy_writes([], {})


def test_neutral_has_a_single_leaf_and_empty_selection_is_allowed():
    plan = plan_strategy_writes([StrategySubmission("neutral", *POLICY, ())], {})
    assert plan.writes[0].selected_secondary_codes == ()


@pytest.mark.parametrize("rows", [
    [(PRIMARY, ("joy",))],
    [("unknown", None)],
    [("anger", ("anger",))],
])
def test_invalid_selections_are_rejected(rows):
    with pytest.raises(EmotionCodeError):
        expand_strategy_inputs(rows)


def test_duplicate_primary_or_leaf_is_rejected():
    with pytest.raises(EmotionCodeError, match="不可重复"):
        expand_strategy_inputs([(PRIMARY, ()), ("anger", None)])
    with pytest.raises(EmotionCodeError, match="不可重复"):
        expand_strategy_inputs([(PRIMARY, ("anger",)), ("anger", None)])


@pytest.mark.parametrize("primary", PRIMARY_ORDER)
def test_omitting_selection_writes_the_full_group(primary):
    plan = plan_strategy_writes([StrategySubmission(primary)], {})
    (write,) = plan.writes
    assert write.emotion_code == primary
    assert write.selected_secondary_codes == PRIMARY_TO_LEAVES[primary]


@pytest.mark.parametrize("other", [(PRIMARY, ()), ("anger", None), (PRIMARY, ("anger",))])
def test_collision_with_empty_group_rejected_in_either_order(other):
    for rows in ([(PRIMARY, ()), other], [other, (PRIMARY, ())]):
        with pytest.raises(EmotionCodeError, match="不可重复"):
            expand_strategy_inputs(rows)
