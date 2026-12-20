from types import SimpleNamespace

import pytest

from engine.effects import apply_thing_effects
from engine.needs import advance_needs
from models.condition import CharacterCondition
from models.thing import Thing


def test_need_rates_and_damage_are_based_on_elapsed_minutes():
    condition = CharacterCondition("gil", "Gil")
    assert advance_needs(condition, 720) == {}
    assert condition.extensions == pytest.approx({"hunger": 1 / 6, "thirst": 1 / 2})
    assert advance_needs(condition, 720) == {}
    assert advance_needs(condition, 59) == {}
    assert advance_needs(condition, 1) == {"thirst": 1}
    assert condition.extensions["thirst"] == 1


def test_eating_and_drinking_reset_exposure_even_without_authored_effects():
    condition = CharacterCondition("gil", "Gil", extensions={"hunger": 1, "thirst": 1})
    assert advance_needs(condition, 59) == {}
    cs = SimpleNamespace(condition=condition)
    apply_thing_effects(cs, Thing("ale"), consume_verb="drink")
    apply_thing_effects(cs, Thing("bread"), consume_verb="eat")
    assert condition.extensions == {"hunger": 0.75, "thirst": 0.75}
    assert not condition.need_damage_minutes

    condition.extensions.update(hunger=1.0, thirst=1.0)
    assert advance_needs(condition, 360) == {"hunger": 1, "thirst": 6}
