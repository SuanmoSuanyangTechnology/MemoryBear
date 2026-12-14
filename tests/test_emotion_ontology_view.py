"""Ontology-facing primary/leaf adapters over the leaf-keyed taxonomy."""

import pytest
from redbear_model.emotion.contracts import LEAF_TO_PRIMARY, PRIMARY_TO_LEAVES
from redbear_model.emotion.ontology_view import (
    PRIMARY_ORDER,
    EmotionCodeError,
    StrategySubmission,
    plan_strategy_writes,
    expand_strategy_inputs,
    group_leaf_codes,
    is_primary,
    primary_policy,
    resolve_row_policy,
)

PRIMARY = "conflict_repair"
OTHER_PRIMARY = "emotional_support"


def test_the_taxonomy_has_seven_primaries_and_thirty_leaves():
    assert PRIMARY_ORDER == tuple(PRIMARY_TO_LEAVES)
    assert len(PRIMARY_ORDER) == 7
    assert sum(len(leaves) for leaves in PRIMARY_TO_LEAVES.values()) == 30
    assert len(LEAF_TO_PRIMARY) == 30


def test_primary_and_leaf_codes_are_told_apart():
    assert is_primary(PRIMARY)
    assert not is_primary("impatience")
    assert not is_primary("unknown")
    # neutral names a primary and its only leaf; the primary reading covers both.
    assert is_primary("neutral")
    assert PRIMARY_TO_LEAVES["neutral"] == ("neutral",)


@pytest.mark.parametrize("primary", PRIMARY_ORDER)
def test_every_primary_answers_with_its_static_default(primary):
    polarity, tone, do_list, avoid_list = primary_policy(primary)
    assert polarity in {"positive", "negative", "neutral"}
    assert tone.strip()
    assert do_list and avoid_list


def test_an_omitted_selection_covers_every_leaf_of_the_primary():
    assert expand_strategy_inputs([(PRIMARY, None)]) == ((PRIMARY, PRIMARY_TO_LEAVES[PRIMARY]),)


def test_a_selection_covers_only_the_ticked_leaves_in_taxonomy_order():
    domain = PRIMARY_TO_LEAVES[PRIMARY]
    ticked = (domain[2], domain[0])

    assert expand_strategy_inputs([(PRIMARY, ticked)]) == ((PRIMARY, (domain[0], domain[2])),)


def test_a_leaf_row_covers_itself():
    assert expand_strategy_inputs([("impatience", None)]) == (("impatience", ("impatience",)),)


def test_a_legacy_leaf_alias_normalizes_to_its_current_leaf():
    assert expand_strategy_inputs([("fear", None)]) == (("fear", ("anxiety",)),)
    assert expand_strategy_inputs([("surprise", None)]) == (("surprise", ("neutral",)),)


def test_an_unknown_code_is_rejected():
    with pytest.raises(EmotionCodeError, match="无效的 emotion_code：unknown"):
        expand_strategy_inputs([("unknown", None)])


def test_an_empty_selection_is_rejected():
    with pytest.raises(EmotionCodeError, match="至少选择 1 个二级情绪"):
        expand_strategy_inputs([(PRIMARY, ())])


def test_a_leaf_outside_the_rows_own_primary_is_rejected():
    foreign = PRIMARY_TO_LEAVES[OTHER_PRIMARY][0]

    with pytest.raises(EmotionCodeError, match=f"无效的 selected_secondary_codes：{foreign}"):
        expand_strategy_inputs([(PRIMARY, (foreign,))])


def test_a_leaf_is_claimed_only_once_across_rows():
    leaf = PRIMARY_TO_LEAVES[PRIMARY][0]

    with pytest.raises(EmotionCodeError, match=f"emotion_code 不可重复：{leaf}"):
        expand_strategy_inputs([(PRIMARY, (leaf,)), (PRIMARY, None)])


def test_a_leaf_row_rejects_a_secondary_selection():
    with pytest.raises(EmotionCodeError, match="叶子情绪不接受二级选择：impatience"):
        expand_strategy_inputs([("impatience", ("impatience",))])


def test_two_primaries_expand_to_disjoint_leaf_sets():
    expanded = expand_strategy_inputs([(PRIMARY, None), (OTHER_PRIMARY, None)])

    assert [code for code, _ in expanded] == [PRIMARY, OTHER_PRIMARY]
    assert not set(expanded[0][1]) & set(expanded[1][1])
    assert expanded[0][1] == PRIMARY_TO_LEAVES[PRIMARY]
    assert expanded[1][1] == PRIMARY_TO_LEAVES[OTHER_PRIMARY]


def test_stored_leaves_group_back_under_their_primary():
    domain = PRIMARY_TO_LEAVES[PRIMARY]

    assert group_leaf_codes([domain[2], domain[0]]) == ((PRIMARY, (domain[0], domain[2])),)


def test_grouping_keeps_taxonomy_order_and_drops_duplicates_and_unknown_codes():
    domain = PRIMARY_TO_LEAVES[OTHER_PRIMARY]

    grouped = group_leaf_codes([domain[1], "legacy_unknown", domain[0], domain[1]])

    assert grouped == ((OTHER_PRIMARY, (domain[0], domain[1])),)
    assert group_leaf_codes([]) == ()


def test_expansion_and_grouping_round_trip_a_ticked_selection():
    domain = PRIMARY_TO_LEAVES[PRIMARY]
    ticked = (domain[1], domain[3])

    expanded = expand_strategy_inputs([(PRIMARY, ticked)])
    leaves = [leaf for _code, covered in expanded for leaf in covered]

    assert group_leaf_codes(leaves) == ((PRIMARY, ticked),)


def test_omitted_fields_on_a_primary_row_fall_back_to_the_primary_default():
    _polarity, tone, do_list, avoid_list = primary_policy(PRIMARY)

    assert resolve_row_policy(PRIMARY, None, None, None) == (tone, do_list, avoid_list)
    assert resolve_row_policy(PRIMARY, "t", None, None) == ("t", do_list, avoid_list)
    assert resolve_row_policy(PRIMARY, "t", ("d",), ("a",)) == ("t", ("d",), ("a",))


def test_omitted_fields_on_a_leaf_row_stay_empty_for_the_catalog_fallback():
    assert resolve_row_policy("impatience", None, None, None) == (None, None, None)


ANGER = ("anger-tone", ("anger-do",), ("anger-avoid",))
FRUSTRATION = ("frustration-tone", ("frustration-do",), ("frustration-avoid",))


def _historic_group():
    return {"anger": ANGER, "frustration": FRUSTRATION}


def _primary(tone, do_list, avoid_list, selected=("anger", "frustration")):
    return StrategySubmission(PRIMARY, tone, do_list, avoid_list, selected)


def test_an_unchanged_primary_preserves_every_stored_leaf_as_is():
    plan = plan_strategy_writes([_primary(*ANGER)], _historic_group())

    assert plan.writes == ()
    assert plan.deletes == ()


def test_the_unchanged_check_compares_the_first_configured_leaf_only():
    """兄弟叶子的值不参与判断：拿 frustration 的值回传就算改动，要整组重写。"""
    plan = plan_strategy_writes([_primary(*FRUSTRATION)], _historic_group())

    assert [(w.emotion_code, w.tone) for w in plan.writes] == [
        ("anger", "frustration-tone"), ("frustration", "frustration-tone"),
    ]


def test_a_changed_policy_writes_the_selection_uniformly():
    plan = plan_strategy_writes([_primary("new-tone", *ANGER[1:])], _historic_group())

    assert [(write.emotion_code, write.tone) for write in plan.writes] == [
        ("anger", "new-tone"),
        ("frustration", "new-tone"),
    ]


def test_a_selection_change_writes_the_new_selection_and_deletes_dropped_leaves():
    plan = plan_strategy_writes(
        [_primary(*ANGER, selected=("frustration", "impatience"))], _historic_group(),
    )

    assert [write.emotion_code for write in plan.writes] == ["frustration", "impatience"]
    assert plan.deletes == ("anger",)


def test_an_omitted_selection_covers_every_leaf_and_writes_them_all():
    plan = plan_strategy_writes(
        [StrategySubmission(PRIMARY, *ANGER, None)], _historic_group(),
    )

    assert [write.emotion_code for write in plan.writes] == list(PRIMARY_TO_LEAVES[PRIMARY])


def test_a_leaf_row_is_always_written_and_never_preserved():
    plan = plan_strategy_writes(
        [StrategySubmission("anger", *ANGER)], _historic_group(),
    )

    assert [write.emotion_code for write in plan.writes] == ["anger"]


def test_stored_rows_with_an_unknown_code_are_never_deleted():
    stored = {**_historic_group(), "legacy_unknown": ("x", (), ())}

    plan = plan_strategy_writes(
        [_primary(*ANGER, selected=("frustration",))], stored,
    )

    assert plan.deletes == ("anger",)


def test_a_primary_without_stored_rows_is_written_not_preserved():
    plan = plan_strategy_writes([_primary(*ANGER, selected=("impatience",))], {})

    assert [write.emotion_code for write in plan.writes] == ["impatience"]


def test_a_legacy_alias_claims_the_leaf_it_now_names():
    stored = {"anxiety": ("a", ("a-do",), ("a-avoid",))}

    plan = plan_strategy_writes([StrategySubmission("fear", None, None, None)], stored)

    assert plan.writes[0].emotion_code == "anxiety"
    assert plan.deletes == ()


def test_an_invalid_submission_still_raises():
    with pytest.raises(EmotionCodeError, match="无效的 emotion_code：unknown"):
        plan_strategy_writes([StrategySubmission("unknown")], {})
