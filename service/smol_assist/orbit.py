"""Satellite positions from stored records: for the visibility filter and the jump check.

Kepler (IS-GPS-200 Table 20-IV) for GPS, QZSS, Galileo and BeiDou, with
BeiDou's GEO rotation (B1I ICD Table 5-11); RK4 integration of the GLONASS
state vector with J2 and the broadcast lunisolar accelerations (GLONASS ICD
A.3.1.2). Accuracy is a few metres within the validity windows: far more than
an elevation mask or a "few kilometres" jump test needs.
"""

from __future__ import annotations

import math

from .records import BDS_GEO, Ephemeris

PI = 3.1415926535898
# (GM m^3/s^2, Earth rotation rad/s) per system's ICD
CONSTANTS = {
    "gps": (3.986005e14, 7.2921151467e-5),
    "qzss": (3.986005e14, 7.2921151467e-5),
    "gal": (3.986004418e14, 7.2921151467e-5),
    "bds": (3.986004418e14, 7.292115e-5),
}
GLO_GM, GLO_J2, GLO_AE, GLO_WE = 398600.4418e9, 1082625.75e-9, 6378136.0, 7.292115e-5
S = 2.0


def _phys(e: Ephemeris) -> dict[str, float]:
    f = e.fields
    if e.system == "bds":
        c_r, c_ang = S ** -6, S ** -31
    else:
        c_r, c_ang = S ** -5, S ** -29
    return {
        "sqrt_a": f["sqrt_a"] * S ** -19, "e": f["e"] * S ** -33,
        "m0": f["m0"] * S ** -31 * PI, "omega0": f["omega0"] * S ** -31 * PI,
        "i0": f["i0"] * S ** -31 * PI, "omega": f["omega"] * S ** -31 * PI,
        "delta_n": f["delta_n"] * S ** -43 * PI, "omega_dot": f["omega_dot"] * S ** -43 * PI,
        "idot": f["idot"] * S ** -43 * PI,
        "crs": f["crs"] * c_r, "crc": f["crc"] * c_r,
        "cuc": f["cuc"] * c_ang, "cus": f["cus"] * c_ang, "cic": f["cic"] * c_ang, "cis": f["cis"] * c_ang,
    }


def kepler(e: Ephemeris, t: float) -> tuple[float, float, float]:
    """ECEF metres at Unix time t. toe is e.ref, so tk = t - e.ref in any time scale."""
    gm, we = CONSTANTS[e.system]
    p = _phys(e)
    a = p["sqrt_a"] ** 2
    tk = t - e.ref
    n = math.sqrt(gm / a ** 3) + p["delta_n"]
    m = p["m0"] + n * tk
    ecc = p["e"]
    ea = m
    for _ in range(30):
        step = (ea - ecc * math.sin(ea) - m) / (1 - ecc * math.cos(ea))
        ea -= step
        if abs(step) < 1e-13:
            break
    nu = math.atan2(math.sqrt(1 - ecc * ecc) * math.sin(ea), math.cos(ea) - ecc)
    phi = nu + p["omega"]
    s2, c2 = math.sin(2 * phi), math.cos(2 * phi)
    u = phi + p["cus"] * s2 + p["cuc"] * c2
    r = a * (1 - ecc * math.cos(ea)) + p["crs"] * s2 + p["crc"] * c2
    inc = p["i0"] + p["idot"] * tk + p["cis"] * s2 + p["cic"] * c2
    xp, yp = r * math.cos(u), r * math.sin(u)
    toe_sow = e.fields["toe"] * 8 if e.system == "bds" else None

    if e.system == "bds" and e.sv in BDS_GEO:
        omega = p["omega0"] + p["omega_dot"] * tk - we * toe_sow
        xg = xp * math.cos(omega) - yp * math.cos(inc) * math.sin(omega)
        yg = xp * math.sin(omega) + yp * math.cos(inc) * math.cos(omega)
        zg = yp * math.sin(inc)
        f5 = math.radians(-5.0)
        y1 = math.cos(f5) * yg + math.sin(f5) * zg
        z1 = -math.sin(f5) * yg + math.cos(f5) * zg
        rot = we * tk
        return (math.cos(rot) * xg + math.sin(rot) * y1,
                -math.sin(rot) * xg + math.cos(rot) * y1, z1)

    toe_s = {"gps": 16, "qzss": 16, "gal": 60, "bds": 8}[e.system] * e.fields["toe"]
    omega = p["omega0"] + (p["omega_dot"] - we) * tk - we * toe_s
    return (xp * math.cos(omega) - yp * math.cos(inc) * math.sin(omega),
            xp * math.sin(omega) + yp * math.cos(inc) * math.cos(omega),
            yp * math.sin(inc))


def _glo_derivative(s, acc):
    x, y, z, vx, vy, vz = s
    r2 = x * x + y * y + z * z
    r = math.sqrt(r2)
    mu = GLO_GM / (r2 * r)
    c = 1.5 * GLO_J2 * GLO_GM * GLO_AE ** 2 / r2 ** 2 / r
    zz = 5 * z * z / r2
    w2 = GLO_WE ** 2
    return (vx, vy, vz,
            -mu * x - c * x * (1 - zz) + w2 * x + 2 * GLO_WE * vy + acc[0],
            -mu * y - c * y * (1 - zz) + w2 * y - 2 * GLO_WE * vx + acc[1],
            -mu * z - c * z * (3 - zz) + acc[2])


def glonass(e: Ephemeris, t: float, step: float = 60.0) -> tuple[float, float, float]:
    f = e.fields
    km, kms, kms2 = S ** -11 * 1e3, S ** -20 * 1e3, S ** -30 * 1e3
    state = [f["x"] * km, f["y"] * km, f["z"] * km, f["vx"] * kms, f["vy"] * kms, f["vz"] * kms]
    acc = (f["ax"] * kms2, f["ay"] * kms2, f["az"] * kms2)
    total = t - e.ref
    n = max(1, int(abs(total) / step))
    h = total / n
    for _ in range(n):
        k1 = _glo_derivative(state, acc)
        k2 = _glo_derivative([state[i] + h / 2 * k1[i] for i in range(6)], acc)
        k3 = _glo_derivative([state[i] + h / 2 * k2[i] for i in range(6)], acc)
        k4 = _glo_derivative([state[i] + h * k3[i] for i in range(6)], acc)
        state = [state[i] + h / 6 * (k1[i] + 2 * k2[i] + 2 * k3[i] + k4[i]) for i in range(6)]
    return state[0], state[1], state[2]


def position(e: Ephemeris, t: float) -> tuple[float, float, float]:
    return glonass(e, t) if e.system == "glo" else kepler(e, t)


def observer(lat_deg: float, lon_deg: float) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """(ECEF position on the ellipsoid at height 0, local up unit vector)."""
    a, f = 6378137.0, 1 / 298.257223563
    e2 = f * (2 - f)
    lat, lon = math.radians(lat_deg), math.radians(lon_deg)
    n = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
    pos = (n * math.cos(lat) * math.cos(lon), n * math.cos(lat) * math.sin(lon), n * (1 - e2) * math.sin(lat))
    up = (math.cos(lat) * math.cos(lon), math.cos(lat) * math.sin(lon), math.sin(lat))
    return pos, up


def elevation_deg(sat: tuple[float, float, float], obs) -> float:
    pos, up = obs
    d = [sat[i] - pos[i] for i in range(3)]
    dist = math.sqrt(sum(v * v for v in d))
    return math.degrees(math.asin(sum(d[i] * up[i] for i in range(3)) / dist))
