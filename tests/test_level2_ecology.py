from pathlib import Path
import copy
import pytest
from engine.md_loader import configure_from_md
from engine.geometry import _check_impassable
from engine.sensory import observe_contacts
from engine.webs import contacts,damage_web,repair_web,limit_movement,attach_webs
from engine.session import _build_perception
from models.space_time import Position,Polygon

ROOT = Path(__file__).resolve().parents[1]

@pytest.fixture
def world():
    config = configure_from_md(ROOT/"scenes/echoing_caverns_level2.md")
    geometry = config.scene_geometry
    positions = {cid:(p.x,p.y,geometry.zone_at(p)) for cid,p in geometry.starting_positions.items()}
    return config,geometry,positions


def test_scene_loads_every_resident_item_and_local_floor_without_warnings(world,capsys):
    config,geo,positions = world
    assert not capsys.readouterr().err
    assert len(config.characters)==10
    assert all(c.character.current_hp>0 and c.weapons for c in config.characters.values())
    assert len(config.items)==24
    assert len(geo.zones)==9
    assert geo.zones["Receiving Floor"].vertices==[(44.,45.,-55.),(82.,45.,-55.),(83.,157.,-55.),(45.,157.,-55.)]
    assert geo.zones["Fungal Stores"].vertices[0]==(83.,121.,-55.)
    assert all(geo.zone_at(Position(*p[:2])) for p in positions.values())
    assert geo.floor_z_at(Position(103,140))==-55
    assert geo.z_level==-55
    assert positions["freight_spider"][:2]==(103,140)
    assert positions["cave_rat_1"][0]<positions["freight_spider"][0]
    assert config.characters["pen_lizard_1"].character.movement_radius==5


def test_web_sense_needs_connection_and_floor_contact(world):
    c,g,p = world
    active = set(p)
    def sensed(**kwargs):
        return {v["track_id"] for v in contacts("freight_spider",g,p,active,c.characters,c.items,**kwargs)}
    assert {"cave_rat_1","cave_cricket_1"} <= sensed()
    assert "cave_cricket_2" not in sensed()  # Cistern sheet is disconnected.
    assert "cave_rat_1" not in sensed(heights={"cave_rat_1":5})
    assert not sensed(heights={"freight_spider":10})
    c.characters["cave_rat_1"].character.current_hp=0
    assert "cave_rat_1" not in sensed()


def test_destroyed_bridge_stops_contact_and_repair_restores_it(world):
    c,g,p = world
    p["freight_spider"]=(90,140,"FUNGAL STORES")
    p["cave_cricket_1"]=(116,140,"FUNGAL STORES")
    def sensed():
        return {v["track_id"] for v in contacts("freight_spider",g,p,set(p),c.characters,c.items)}
    assert "cave_cricket_1" in sensed()
    east=c.items["store_web_east"]
    damage_web(east,3,"fire")
    assert "cave_cricket_1" not in sensed()
    assert repair_web(east,5,"freight_spider")==5
    assert "cave_cricket_1" in sensed()
    with pytest.raises(ValueError):repair_web(east,1,"cave_rat_1")


def test_web_contact_does_not_disclose_identity_or_health(world):
    c,g,p = world
    signals=contacts("freight_spider",g,p,set(p),c.characters,c.items)
    assert signals
    assert set(signals[0])=={"track_id","modality","range_ft","bearing_deg","elevation_angle_deg"}
    assert all(signal["elevation_angle_deg"] is None for signal in signals)
    assert not contacts("cave_rat_1",g,p,set(p),c.characters,c.items)


def test_narrated_and_numeric_game_senses_include_web_contact(world):
    c,g,p=world
    observed=observe_contacts("freight_spider",g,p,set(p),c.characters,items=c.items)
    assert any(v["modality"]=="web" for v in observed["contacts"])
    text=_build_perception("freight_spider",g,p,set(p),c.characters,c.items)
    assert "Silk contact" in text
    assert "identity unknown" in text


def test_silk_movement_cost_and_web_walker_immunity(world):
    c,g,p=world
    rat=c.characters["cave_rat_1"].character
    spider=c.characters["freight_spider"].character
    origin=(90,140,"FUNGAL STORES");target=(110,140,"")
    assert limit_movement(rat,origin,target,10,g,c.items)[0]==pytest.approx(95)
    assert limit_movement(spider,origin,target,10,g,c.items)[0]==pytest.approx(100)
    assert limit_movement(rat,origin,target,10,g,c.items,height=5)[0]==pytest.approx(100)
    damage_web(c.items["store_web_west"],10)
    damage_web(c.items["store_web_east"],10)
    assert limit_movement(rat,origin,target,10,g,c.items)[0]==pytest.approx(100)


def test_disconnected_rooms_cannot_be_crossed_even_with_valid_endpoint():
    zones={"a":Polygon([(0,0),(10,0),(10,10),(0,10)]),"b":Polygon([(12,0),(20,0),(20,10),(12,10)])}
    allowed,_,stop=_check_impassable("test",(5,5,"a"),(15,5,"b"),[],zones)
    assert not allowed and stop[0]<10
    zones["passage"]=Polygon([(9,4),(13,4),(13,6),(9,6)])
    assert _check_impassable("test",(5,5,"a"),(15,5,"b"),[],zones)[0]


@pytest.mark.parametrize("start,end",[((64,150),(64,165)),((35,134),(60,134)),((65,135),(98,135)),((64,35),(64,60))])
def test_corrected_authored_connections_are_traversable(world,start,end):
    _,g,_=world
    assert _check_impassable("test",(*start,""),(*end,""),g.impassable,g.zones)[0]


def test_invalid_web_authorship_fails_instead_of_silently_losing_mechanics(world,tmp_path):
    c,g,_=world
    original=ROOT/"scenario/places/obelisk_reach/echoing_caverns/level-2/WEBS.md"
    path=tmp_path/"WEBS.md"
    path.write_text(original.read_text().replace('| 88 | 134 |','| nan | 134 |'))
    with pytest.raises(ValueError):attach_webs(path,c.items,g)


def test_subfoot_authored_seams_match_existing_line_of_sight_tolerance():
    zones={"a":Polygon([(0,0),(10,0),(10,10),(0,10)]),"b":Polygon([(10.25,0),(20,0),(20,10),(10.25,10)])}
    assert _check_impassable("test",(5,5,"a"),(15,5,"b"),[],zones)[0]
