"""Experimental oriented boxes and action sockets, in feet and degrees.

Local +x is forward (depth), +y is left (width), +z is up (height).
The anchor is the center of the local support face z=0. Rotation is
Rz(heading) Ry(pitch) Rx(roll), right-handed, applied to local vectors.
Equivalently: establish heading about scene +Z, pitch about the resulting
local lateral (+Y) axis, then roll about the resulting forward (+X) axis.
Positive heading turns +X toward +Y; positive pitch tilts forward downward;
positive roll turns local left toward local up. These are absolute pose
angles, not commands to rotate around fixed world X/Y axes. At pitch +/-90
heading and roll are coupled (Euler singularity); transforms still work.
Floor-relative anchor height is converted by the caller.
"""
from dataclasses import dataclass
from math import cos, sin, radians, sqrt, isfinite


def add(a, b):
    return tuple(x+y for x,y in zip(a,b))


def subtract(a, b):
    return tuple(x-y for x,y in zip(a,b))


def norm(a):
    return sqrt(sum(x*x for x in a))


@dataclass(frozen=True)
class Orientation:
    """Heading establishes the horizontal frame; pitch/roll use body axes."""
    roll: float = 0
    pitch: float = 0
    heading: float = 0

    def __post_init__(self):
        if not all(isfinite(v) for v in (self.roll, self.pitch, self.heading)):
            raise ValueError("Orientation angles must be finite")

    def rotate(self, vector):
        x,y,z = vector
        r,p,a = map(radians, (self.roll, self.pitch, self.heading))
        y,z = cos(r)*y-sin(r)*z, sin(r)*y+cos(r)*z
        x,z = cos(p)*x+sin(p)*z, -sin(p)*x+cos(p)*z
        return (cos(a)*x-sin(a)*y, sin(a)*x+cos(a)*y, z)

    def inverse(self, vector):
        # Inverse rotation is the transpose of the orthonormal matrix.
        axes = [self.rotate(axis) for axis in ((1,0,0),(0,1,0),(0,0,1))]
        return tuple(sum(v*a for v,a in zip(vector, axis)) for axis in axes)


@dataclass(frozen=True)
class Body:
    width: float
    depth: float
    height: float
    source: str

    def __post_init__(self):
        if not all(isfinite(v) and v > 0 for v in (self.width,self.depth,self.height)):
            raise ValueError("Body dimensions must be finite and positive")
        if not self.source:
            raise ValueError("Dimension provenance is required")

    def closest_point(self, point, anchor, orientation):
        local = orientation.inverse(subtract(point,anchor))
        bounds = ((-self.depth/2,self.depth/2),(-self.width/2,self.width/2),(0,self.height))
        nearest = tuple(max(lo,min(hi,v)) for v,(lo,hi) in zip(local,bounds))
        return add(anchor,orientation.rotate(nearest))


@dataclass(frozen=True)
class ActionSocket:
    origin: tuple[float,float,float]
    direction: tuple[float,float,float]
    half_angle_deg: float = 60

    def __post_init__(self):
        if (len(self.origin) != 3 or len(self.direction) != 3
            or not all(isfinite(v) for v in self.origin+self.direction)
            or norm(self.direction) == 0
            or not isfinite(self.half_angle_deg) or not 0 < self.half_angle_deg <= 90):
            raise ValueError("Invalid action socket")

    def evaluate(self, anchor, orientation, target_body, target_anchor, target_orientation):
        """Aim at the target box's closest point, then test the aiming cone.

        This is a conservative nearest-point aim rule, not an exact
        intersection solver for a cone and a box. Detailed attack shapes can
        replace this without changing pose/body storage.
        """
        origin = add(anchor,orientation.rotate(self.origin))
        direction = orientation.rotate(self.direction)
        aim = target_body.closest_point(origin,target_anchor,target_orientation)
        delta = subtract(aim,origin)
        distance = norm(delta)
        facing = distance < 1e-9 or (
            sum(a*b for a,b in zip(delta,direction)) / (distance*norm(direction))
            >= cos(radians(self.half_angle_deg))-1e-9
        )
        return {"distance_ft": distance, "facing": facing,
                "origin_xyz": list(origin), "aim_xyz": list(aim),
                "direction_xyz": list(direction)}


def body_sockets(body):
    """Explicit experimental sockets, not inferred biological measurements."""
    return {
        "bite": ActionSocket((body.depth/2,0,body.height/2),(1,0,0)),
        "spinneret": ActionSocket((-body.depth/2,0,body.height/2),(-1,0,0)),
    }


def body_from_identity(identity, fallback):
    """Read a complete dimensional block; never infer dimensions from race."""
    import re
    match = re.search(r"^## Physical Dimensions\s*$(.*?)(?=^## |\Z)", identity,
                      re.MULTILINE | re.DOTALL)
    if not match:
        return fallback
    block = match.group(1)
    dimensions = {}
    for key in ("width_ft","depth_ft","height_ft"):
        found = re.search(r"^- \*\*"+key+r":\*\*\s*(\S+)",block,re.MULTILINE)
        if not found:
            raise ValueError(f"Incomplete physical dimensions: missing {key}")
        dimensions[key] = float(found.group(1))
    source = re.search(r"^- \*\*dimension_source:\*\*\s*(.+)",block,re.MULTILINE)
    return Body(dimensions["width_ft"], dimensions["depth_ft"], dimensions["height_ft"],
                "IDENTITY.md: "+(source.group(1).strip() if source else "authored dimensions"))
