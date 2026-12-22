"""Geometry tests independent of cavern fixtures and combat dice."""
import math
import pytest
from models.body_geometry import Body, Orientation, ActionSocket, body_sockets

@pytest.mark.parametrize("pose", [
    Orientation(), Orientation(roll=180), Orientation(pitch=90),
    Orientation(heading=90), Orientation(roll=35,pitch=23,heading=71),
])
def test_rotation_round_trip(pose):
    vector = (2,-3,5)
    assert pose.inverse(pose.rotate(vector)) == pytest.approx(vector)
    assert sum(v*v for v in pose.rotate(vector)) == pytest.approx(38)

def test_axis_convention():
    assert Orientation(heading=90).rotate((1,0,0)) == pytest.approx((0,1,0))
    assert Orientation(pitch=90).rotate((1,0,0)) == pytest.approx((0,0,-1))
    assert Orientation(roll=180).rotate((0,0,1)) == pytest.approx((0,0,-1))

def test_oriented_box_distance_uses_depth_and_width():
    body = Body(2,6,4,"test")
    # Long side rotates into world Y; point at Y=4 lies 1 foot past the face.
    point = body.closest_point((0,4,2),(0,0,0),Orientation(heading=90))
    assert point == pytest.approx((0,3,2))
    assert body.closest_point((0,0,2),(0,0,0),Orientation()) == pytest.approx((0,0,2))

def test_tall_player_has_reachable_body_below_high_attack_point():
    player = Body(2,1,6,"test height, not character canon")
    socket = ActionSocket((0,0,0),(0,0,-1))
    result = socket.evaluate((0,0,10),Orientation(),player,(0,0,0),Orientation())
    assert result["distance_ft"] == 4
    assert result["facing"]

def test_short_creature_is_not_in_same_reach():
    creature = Body(2,1,3,"test")
    result = ActionSocket((0,0,0),(0,0,-1)).evaluate(
        (0,0,10),Orientation(),creature,(0,0,0),Orientation())
    assert result["distance_ft"] == 7

def test_front_bite_and_rear_spinneret_are_distinct():
    sockets = body_sockets(Body(4,4,2,"test"))
    target = Body(1,1,2,"test")
    args = ((0,0,0),Orientation(),target,(-6,0,0),Orientation())
    assert not sockets["bite"].evaluate(*args)["facing"]
    assert sockets["spinneret"].evaluate(*args)["facing"]

def test_pitch_aims_bite_downward():
    body = Body(4,4,2,"test")
    result = body_sockets(body)["bite"].evaluate(
        (0,0,10),Orientation(roll=180,pitch=90),
        Body(2,1,6,"test"),(0,0,0),Orientation())
    assert result["facing"]
    assert result["distance_ft"] < 5

@pytest.mark.parametrize("dimensions", [(0,1,1),(1,-1,1),(1,1,float("nan"))])
def test_invalid_dimensions_rejected(dimensions):
    with pytest.raises(ValueError):
        Body(*dimensions,"test")

def test_invalid_orientation_rejected():
    with pytest.raises(ValueError):
        Orientation(heading=float("inf"))


def test_identity_dimensions_and_missing_profile_fallback():
    from models.body_geometry import body_from_identity
    fallback = Body(1,1,1,"fallback")
    assert body_from_identity("Race: Wood Elf",fallback) is fallback
    identity = """## Physical Dimensions
- **width_ft:** 2
- **depth_ft:** 1
- **height_ft:** 5.5
- **dimension_source:** provisional test
## Combat Statistics
"""
    body = body_from_identity(identity,fallback)
    assert body.height == 5.5
    assert "IDENTITY.md" in body.source
    with pytest.raises(ValueError):
        body_from_identity(identity.replace("- **depth_ft:** 1",""),fallback)


@pytest.mark.parametrize("heading", [0,45,90,180,270])
def test_roll_is_about_pitched_heading_axis(heading):
    # Rolling must leave the current forward direction unchanged.
    reference = Orientation(pitch=25,heading=heading)
    rolled = Orientation(roll=73,pitch=25,heading=heading)
    assert rolled.rotate((1,0,0)) == pytest.approx(reference.rotate((1,0,0)))
    forward = rolled.rotate((1,0,0))
    up = rolled.rotate((0,0,1))
    assert sum(a*b for a,b in zip(forward,up)) == pytest.approx(0,abs=1e-12)

@pytest.mark.parametrize("heading", [0,45,90,180,270])
def test_pitch_is_about_heading_relative_lateral_axis(heading):
    # Pitch preserves the lateral axis and tilts forward toward world -Z.
    radians = math.radians(heading)
    pose = Orientation(pitch=30,heading=heading)
    lateral = (-math.sin(radians),math.cos(radians),0)
    assert pose.rotate((0,1,0)) == pytest.approx(lateral)
    expected_forward = (
        math.cos(radians)*math.cos(math.radians(30)),
        math.sin(radians)*math.cos(math.radians(30)),
        -0.5,
    )
    assert pose.rotate((1,0,0)) == pytest.approx(expected_forward)

@pytest.mark.parametrize("heading", [0,45,90,180,270])
def test_attack_geometry_rotates_with_heading(heading):
    # Rotate the entire encounter; its reach/facing result must not change.
    body = Body(4,4,2,"test")
    target = Body(2,1,5.5,"test")
    socket = body_sockets(body)["bite"]
    base = socket.evaluate((0,0,0),Orientation(),target,(6,0,0),Orientation())
    pose = Orientation(heading=heading)
    turned = socket.evaluate(
        (0,0,0),pose,target,pose.rotate((6,0,0)),pose,
    )
    assert turned["distance_ft"] == pytest.approx(base["distance_ft"])
    assert turned["facing"] == base["facing"]
    assert turned["direction_xyz"] == pytest.approx(pose.rotate((1,0,0)))


def test_scenario_identities_have_one_explicit_body_box():
    from pathlib import Path
    from models.body_geometry import body_from_identity

    scenario = Path(__file__).resolve().parents[1] / "scenario"
    identities = sorted(scenario.rglob("IDENTITY.md"))
    assert identities
    for path in identities:
        text = path.read_text(encoding="utf-8")
        assert text.splitlines().count("## Physical Dimensions") == 1, path
        body = body_from_identity(text, None)
        assert body is not None and body.source.startswith("IDENTITY.md:"), path
        if path.parent.name == "giant_spider":
            assert (body.width, body.depth, body.height) == (4, 4, 2)
