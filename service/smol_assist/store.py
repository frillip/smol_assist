"""The store: every ephemeris and parameter set from every source, checked and merged.

One writer (the ingest service) adds records as they arrive and writes the
whole store to a snapshot file; the web service loads that snapshot into the
same class, read-only, and asks it what to serve.

The rules, in one place, because they decide what reaches a
receiver:
- A record is refused outright if its orbit is implausible (eccentricity,
  semi-major axis, GLONASS radius) or it has already expired.
- Two records with the same key (system, satellite, reference time, issue of
  data) are the same broadcast, and every delivery of one is compared with
  the record held, the same source's repeats included (fields.py says how:
  orbit and clock coefficients exactly between streams, within 1 LSB against
  RINEX; reference times, issue counters, health and the fit flag exactly,
  always). Agreement adds the source; a source of another class makes the
  record confirmed. Any disagreement makes it DISPUTED: never served, however
  the deliveries were ordered. Accuracy indices are not compared: the worse
  one is kept.
- A new record whose satellite position, at its own reference time, is more
  than JUMP_LIMIT from the previous record's is a JUMP: held back until a
  second, independent source delivers the same record. "Previous" means
  within JUMP_LOOKBACK for the system, the horizon over which an ephemeris
  extrapolates to within about 1 km (measured on day 353).
- What is served, per satellite: the newest record (latest reference time)
  that is OK and valid from now until at least `margin` from now; at equal
  reference times the confirmed one, then the one received last.
- Leap second state comes only from parameter sets accepted as the newest of
  their kind, and the leap announcement lapses with the set it came from.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import gnsstime as gt
from . import orbit
from .fields import ACCURACY, COMPARE, EXACT
from .records import GAL_ECCENTRIC, Ephemeris, Param

logger = logging.getLogger("smol_assist.store")

STORE_FILE = "store.json"
STORE_VERSION = 2              # 2: leap announcement with its own ref and expiry

JUMP_LIMIT_M = 5000.0          # real updates differ by metres; to tune on real data
# Compare with the previous record only if it is this recent: the horizon over which
# extrapolation stays under about 1 km (day 353, worst case: GPS 6 h 0.33 km,
# Galileo 6 h 0.09, BeiDou 6 h 0.17, QZSS 5 h 0.57, Galileo E14/E18 4 h 0.62,
# GLONASS 4 h 0.61), well inside JUMP_LIMIT_M.
JUMP_LOOKBACK = {"gps": 6 * 3600, "gal": 6 * 3600, "bds": 6 * 3600, "qzss": 5 * 3600, "glo": 4 * 3600}
JUMP_LOOKBACK_GAL_ECCENTRIC = 4 * 3600
RINEX_TOLERANCE_LSB = 1        # RINEX writers round the last digit their own way
KEEP_AFTER_EXPIRY = 2 * 3600   # expired records stay this long (diagnostics), then go

OK, DISPUTED, JUMP = "ok", "disputed", "jump"


def _authority(source: str) -> tuple[bool, str]:
    """Lower is preferred: a stream (exact integers) before RINEX, then by name."""
    return (source.startswith("rinex:"), source)


def _basis_key(system: str, source: str, fields: dict[str, int]) -> tuple:
    return (_authority(source), tuple(fields.get(k, 0) for k in (*EXACT[system], *COMPARE[system])),
            tuple(sorted(fields.items())))


def source_class(source: str) -> str:
    """'rinex:<file>' sources are one class; each NTRIP mountpoint is its own."""
    return "rinex" if source.startswith("rinex:") else source


@dataclass
class Variant:
    """One version of a record's content, and the sources that delivered it."""
    fields: dict[str, int]
    sources: list[str]
    basis: str = ""                # the source whose coefficients `fields` holds
    worst_acc: int | None = None   # the worst accuracy index any agreeing delivery gave
    # Each distinct (source, compared values) delivered: a delivery joins only if it
    # agrees with every one, so tolerance cannot chain (A~B, B~C, A not ~ C).
    members: list[tuple[str, dict[str, int]]] = field(default_factory=list)

    @property
    def classes(self) -> set[str]:
        return {source_class(s) for s in self.sources}


@dataclass
class Entry:
    eph: Ephemeris                 # eph.fields is the chosen variant's fields
    valid_from: int
    valid_until: int
    variants: list[Variant] = field(default_factory=list)
    status: str = OK
    note: str = ""
    jump: bool = False             # held as a jump until a second class confirms it

    @property
    def chosen(self) -> Variant:
        return next(v for v in self.variants if v.fields is self.eph.fields)

    @property
    def sources(self) -> list[str]:
        return [s for v in self.variants for s in v.sources]

    @property
    def classes(self) -> set[str]:
        """Source classes behind what is served: a dissenting source does not count."""
        return self.chosen.classes

    def to_json(self) -> dict[str, Any]:
        e = self.eph
        return {"system": e.system, "sv": e.sv, "ref": e.ref, "iod": e.iod, "received": e.received,
                "variants": [{"fields": v.fields, "sources": v.sources, "basis": v.basis,
                              "worst_acc": v.worst_acc, "members": v.members} for v in self.variants],
                "chosen": next(i for i, v in enumerate(self.variants) if v.fields is e.fields),
                "status": self.status, "note": self.note, "jump": self.jump,
                "valid_from": self.valid_from, "valid_until": self.valid_until}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Entry":
        variants = [Variant(v["fields"], list(v["sources"]), v.get("basis", ""), v.get("worst_acc"),
                            [(m[0], m[1]) for m in v.get("members", [])])
                    for v in d["variants"]]
        chosen = variants[d["chosen"]]
        e = Ephemeris(d["system"], d["sv"], d["ref"], chosen.fields, d["received"],
                      chosen.sources[0] if chosen.sources else "", d["iod"])
        return cls(e, d["valid_from"], d["valid_until"], variants, d["status"], d.get("note", ""),
                   d.get("jump", False))


def healthy(entry: "Entry") -> bool:
    """The record's own health bits say the satellite may be used (for counting,
    not for serving: unhealthy ones are served, with their health)."""
    f = entry.eph.fields
    system = entry.eph.system
    if system in ("gps", "qzss"):
        return f.get("health", 0) == 0
    if system == "gal":
        return not any(f.get(k, 0) for k in ("e1b_hs", "e1b_dvs", "e5b_hs", "e5b_dvs"))
    if system == "bds":
        return f.get("sat_h1", 0) == 0
    return not f.get("bn", 0) & 4                # GLONASS: the MSB of Bn


def plausible(e: Ephemeris) -> str | None:
    """Why a record cannot be a real orbit, or None."""
    f = e.fields
    if e.system == "glo":
        r = math.sqrt(sum((f[k] * 2.0 ** -11) ** 2 for k in ("x", "y", "z")))
        return None if 24000 <= r <= 27000 else f"GLONASS radius {r:.0f} km"
    ecc = f["e"] * 2.0 ** -33
    sqrt_a = f["sqrt_a"] * 2.0 ** -19
    if not 0 <= ecc < 0.25:
        return f"eccentricity {ecc:.4f}"
    if not 4000 <= sqrt_a <= 7000:          # MEO 5150-5450, GEO/IGSO about 6493 m^1/2
        return f"sqrt(A) {sqrt_a:.1f}"
    return None


class Store:
    def __init__(self) -> None:
        self.entries: dict[tuple, Entry] = {}
        self.by_sv: dict[tuple[str, int], set[tuple]] = {}   # (system, sv) -> entry keys
        self.params: dict[tuple[str, str], Param] = {}
        self.leap = gt.DEFAULT_LEAP_SECONDS
        # The newest complete leap announcement (GPS, Galileo or QZSS UTC set):
        # {"dt_lsf", "wn_lsf", "dn", "ref", "valid_until"}.
        self.leap_detail: dict[str, int] | None = None
        self.agreement: dict[str, dict[str, int]] = {}
        self.events: list[dict[str, Any]] = []              # recent disputes, jumps, refusals

    # --- adding ---------------------------------------------------------------------------

    def _event(self, kind: str, e: Ephemeris, detail: str) -> None:
        self.events.append({"kind": kind, "system": e.system, "sv": e.sv, "ref": e.ref,
                            "source": e.source, "detail": detail, "time": e.received})
        del self.events[:-50]
        logger.warning("%s %s %d ref %d from %s: %s", kind, e.system, e.sv, e.ref, e.source, detail)

    def _count(self, a: str, b: str, outcome: str) -> None:
        pair = "|".join(sorted((source_class(a), source_class(b))))
        counts = self.agreement.setdefault(pair, {"exact": 0, "within_1lsb": 0, "disputed": 0})
        counts[outcome] += 1

    def add_ephemeris(self, e: Ephemeris, now: int) -> str:
        why = plausible(e)
        if why:
            self._event("refused", e, why)
            return "refused"
        valid_from, valid_until = e.window()
        if valid_until < now - KEEP_AFTER_EXPIRY:
            return "old"

        existing = self.entries.get(e.key)
        if existing is not None:
            return self._merge(existing, e)

        # The store's own copy: merging changes it, and the caller's record must not change.
        e = Ephemeris(e.system, e.sv, e.ref, dict(e.fields), e.received, e.source, e.iod)
        entry = Entry(e, valid_from, valid_until,
                      [Variant(e.fields, [e.source], e.source, e.fields.get(ACCURACY[e.system]),
                               [(e.source, self._compared(e.system, e.fields))])])
        previous = self._previous(e)
        if previous is not None:
            distance = math.dist(orbit.position(previous.eph, e.ref), orbit.position(e, e.ref))
            if distance > JUMP_LIMIT_M:
                entry.jump = True
                entry.status = JUMP
                entry.note = f"{distance / 1000:.1f} km from the previous record"
                self._event(JUMP, e, entry.note)
        self._put(entry)
        return "new" if entry.status == OK else entry.status

    def _put(self, entry: Entry) -> None:
        e = entry.eph
        self.entries[e.key] = entry
        self.by_sv.setdefault((e.system, e.sv), set()).add(e.key)

    def _previous(self, e: Ephemeris) -> Entry | None:
        lookback = JUMP_LOOKBACK[e.system]
        if e.system == "gal" and e.sv in GAL_ECCENTRIC:
            lookback = JUMP_LOOKBACK_GAL_ECCENTRIC
        best = None
        for key in self.by_sv.get((e.system, e.sv), ()):
            entry = self.entries[key]
            p = entry.eph
            if entry.status != OK:
                continue
            if e.ref - lookback <= p.ref < e.ref and (best is None or p.ref > best.eph.ref):
                best = entry
        return best

    @staticmethod
    def _compared(system: str, fields: dict[str, int]) -> dict[str, int]:
        return {k: fields[k] for k in (*EXACT[system], *COMPARE[system]) if fields.get(k) is not None}

    @staticmethod
    def _difference(variant: Variant, e: Ephemeris) -> tuple[int, str | None]:
        """(largest coefficient difference in LSB, the first disagreement or None),
        against every delivery the variant holds."""
        worst = 0
        for source, held in variant.members:
            rinex = "rinex" in (source_class(source), source_class(e.source))
            tolerance = RINEX_TOLERANCE_LSB if rinex else 0
            for name in EXACT[e.system]:
                a, b = held.get(name), e.fields.get(name)
                if a is not None and b is not None and a != b:
                    return worst, f"{name}: {a} ({source}) against {b} ({e.source})"
            for name in COMPARE[e.system]:
                a, b = held.get(name), e.fields.get(name)
                if a is None or b is None:
                    continue
                worst = max(worst, abs(a - b))
                if abs(a - b) > tolerance:
                    return worst, f"{name}: {a} ({source}) against {b} ({e.source})"
        return worst, None

    def _merge(self, existing: Entry, e: Ephemeris) -> str:
        """Every delivery joins the variant it agrees with, or starts a new one; the
        outcome is then decided from all variants together, so arrival order cannot
        change it."""
        first_source = existing.variants[0].sources[0]
        for variant in existing.variants:
            worst, problem = self._difference(variant, e)
            if problem is None:
                break
        else:
            variant, worst = None, 0
        known_class = source_class(e.source) in {c for v in existing.variants for c in v.classes}
        if variant is None:
            variant = Variant(dict(e.fields), [e.source], e.source, e.fields.get(ACCURACY[e.system]),
                              [(e.source, self._compared(e.system, e.fields))])
            existing.variants.append(variant)
            self._count(first_source, e.source, "disputed")
            outcome = DISPUTED
        else:
            member = (e.source, self._compared(e.system, e.fields))
            if member not in variant.members:
                variant.members.append(member)
            # The coefficients kept are the best source's: a stream's exact integers over
            # a RINEX file's rounded ones, else the first source by name. So which of two
            # agreeing deliveries came first changes nothing.
            # (Two deliveries from one file with the same rank: the smaller values.)
            if _basis_key(e.system, e.source, e.fields) < _basis_key(e.system, variant.basis, variant.fields):
                merged = {**variant.fields, **e.fields}
                variant.fields.clear()
                variant.fields.update(merged)
                variant.basis = e.source
            else:
                # Fields one source lacks (RINEX has no GLONASS ft, m, nt...) come from the other.
                for name, value in e.fields.items():
                    variant.fields.setdefault(name, value)
            # Accuracy: the worse index of all agreeing deliveries, whichever came first.
            acc = ACCURACY[e.system]
            worst_acc = max((x for x in (variant.worst_acc, e.fields.get(acc)) if x is not None), default=None)
            if worst_acc is not None:
                variant.worst_acc = worst_acc
                variant.fields[acc] = worst_acc
            if e.source in variant.sources:
                return "duplicate"                 # NTRIP repeats records; RINEX files overlap
            new_class = source_class(e.source) not in variant.classes
            variant.sources.append(e.source)
            if new_class:
                self._count(first_source, e.source, "exact" if worst == 0 else "within_1lsb")
            outcome = "confirmed" if new_class and not known_class else "duplicate"
        before = existing.status
        self._decide(existing)
        if existing.status == DISPUTED:
            if before != DISPUTED:
                self._event(DISPUTED, e, existing.note)
            return DISPUTED
        if outcome == DISPUTED:                    # a lone dissenter, outvoted
            self._event("outvoted", e, existing.note)
            return "outvoted"
        return outcome

    def _decide(self, entry: Entry) -> None:
        """Status and served variant from all variants: one variant is served; with
        several, the one delivered by more source classes than any other, and by at
        least two, is served (the others are outvoted); otherwise the record is
        DISPUTED. A jump stays held until the served variant has two classes."""
        ranked = sorted(entry.variants, key=lambda v: (-len(v.classes),
                                                       _basis_key(entry.eph.system, v.basis, v.fields)))
        top = ranked[0]
        if len(ranked) > 1 and not (len(top.classes) >= 2 and len(top.classes) > len(ranked[1].classes)):
            entry.status = DISPUTED
            entry.eph.fields = top.fields          # not served; kept so the snapshot is order-free
            a, b = ranked[0], ranked[1]
            differing = sorted(k for k in set(a.fields) & set(b.fields) if a.fields[k] != b.fields[k])
            entry.note = (f"{len(entry.variants)} versions: {', '.join(differing[:4])} differ "
                          f"({', '.join(a.sources[:2])} against {', '.join(b.sources[:2])})")
            return
        if entry.eph.fields is not top.fields:
            entry.eph.fields = top.fields
            entry.valid_from, entry.valid_until = entry.eph.window()
        if len(ranked) > 1:
            entry.note = f"{len(ranked) - 1} other version(s) outvoted by {', '.join(sorted(top.classes))}"
        if entry.jump and len(top.classes) < 2:
            entry.status = JUMP
            return
        if entry.jump:
            entry.jump = False
            entry.note = "jump confirmed by a second source"
        entry.status = OK

    def add_param(self, p: Param, now: int) -> bool:
        if p.valid_until < now:
            return False
        key = (p.system, p.kind)
        current = self.params.get(key)
        if current is not None and (current.ref, current.received) >= (p.ref, p.received):
            return False                           # older or the same: changes nothing, leap included
        self.params[key] = p
        if p.kind == "utc":
            if p.system == "gps" and p.fields.get("dt_ls") is not None:
                self.leap = p.fields["dt_ls"]
            if p.system in ("gps", "gal", "qzss") and \
                    all(p.fields.get(k) is not None for k in ("dt_lsf", "wn_lsf", "dn")):
                held = self.leap_detail
                if held is None or p.ref >= held["ref"] or held["valid_until"] < now:
                    self.leap_detail = {**{k: p.fields[k] for k in ("dt_lsf", "wn_lsf", "dn")},
                                        "ref": p.ref, "valid_until": p.valid_until}
        return True

    def add_many(self, items: Iterable, now: int) -> dict[str, int]:
        outcomes: dict[str, int] = {}
        for item in items:
            outcome = (self.add_ephemeris(item, now) if isinstance(item, Ephemeris)
                       else ("param" if self.add_param(item, now) else "param_kept"))
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
        return outcomes

    def prune(self, now: int) -> int:
        old = [k for k, entry in self.entries.items() if entry.valid_until < now - KEEP_AFTER_EXPIRY]
        for k in old:
            del self.entries[k]
            self.by_sv[(k[0], k[1])].discard(k)
        for k in [k for k, p in self.params.items() if p.valid_until < now]:
            del self.params[k]
        if self.leap_detail is not None and self.leap_detail["valid_until"] < now:
            self.leap_detail = None
        return len(old)

    # --- serving --------------------------------------------------------------------------

    def serve(self, system: str, now: int, margin: int) -> list[Entry]:
        """Per satellite, the newest OK record valid from now to now + margin."""
        best: dict[int, Entry] = {}
        for entry in self.entries.values():
            e = entry.eph
            if e.system != system or entry.status != OK:
                continue
            if not entry.valid_from <= now <= entry.valid_until - margin:
                continue
            if e.sv not in best or self._rank(entry) > self._rank(best[e.sv]):
                best[e.sv] = entry
        return [best[sv] for sv in sorted(best)]

    @staticmethod
    def _rank(entry: Entry) -> tuple:
        """Newest reference time; then confirmed; then received last (a newer upload
        with the same toe); then the higher issue of data, so no tie is left to
        insertion order."""
        e = entry.eph
        return (e.ref, len(entry.classes) > 1, e.received, e.iod if e.iod is not None else -1)

    def param(self, system: str, kind: str, now: int, margin: int) -> Param | None:
        p = self.params.get((system, kind))
        if p is None or not p.valid_from <= now <= p.valid_until - margin:
            return None
        detail = self.leap_detail
        if kind == "utc" and p.fields.get("dt_lsf") is None and detail and detail["valid_until"] >= now \
                and system in ("gps", "gal", "qzss"):
            # RINEX 2, and many station files, carry no leap announcement: take the
            # newest complete one (GPS, Galileo and QZSS share the week and day count
            # modulo 256). With none, the fields stay None and no UTC frame is built.
            p = Param(p.system, p.kind, {**p.fields, **{k: detail[k] for k in ("dt_lsf", "wn_lsf", "dn")}},
                      p.valid_from, p.valid_until, p.received, p.source, p.ref)
        return p

    def summary(self, now: int, margin: int) -> dict[str, dict[str, Any]]:
        out = {}
        for system in ("gps", "gal", "bds", "qzss", "glo"):
            mine = [en for en in self.entries.values() if en.eph.system == system]
            served = self.serve(system, now, margin)
            out[system] = {
                "records": len(mine),
                "servable": len(served),
                "disputed": sum(en.status == DISPUTED for en in mine),
                "jump": sum(en.status == JUMP for en in mine),
                "confirmed": sum(len(en.classes) > 1 for en in served),
                "newest_ref": max((en.eph.ref for en in mine), default=None),
            }
        return out

    # --- snapshot -------------------------------------------------------------------------

    def to_json(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "version": STORE_VERSION,
            "leap": self.leap,
            "leap_detail": self.leap_detail,
            "entries": [en.to_json() for en in self.entries.values()],
            "params": [{"system": p.system, "kind": p.kind, "fields": p.fields, "valid_from": p.valid_from,
                        "valid_until": p.valid_until, "received": p.received, "source": p.source,
                        "ref": p.ref} for p in self.params.values()],
            "agreement": self.agreement,
            "events": self.events,
            **(extra or {}),
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Store":
        if d.get("version") != STORE_VERSION:
            raise ValueError("unexpected store snapshot version")
        store = cls()
        store.leap = d.get("leap", gt.DEFAULT_LEAP_SECONDS)
        store.leap_detail = d.get("leap_detail")
        for raw in d.get("entries", []):
            store._put(Entry.from_json(raw))
        for raw in d.get("params", []):
            p = Param(raw["system"], raw["kind"], raw["fields"], raw["valid_from"], raw["valid_until"],
                      raw["received"], raw["source"], raw.get("ref", 0))
            store.params[(p.system, p.kind)] = p
        store.agreement = d.get("agreement", {})
        store.events = d.get("events", [])
        return store


def snapshot_text(payload: dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def write_snapshot(data_dir: Path, payload: dict[str, Any] | str) -> None:
    """Atomic replace, as state.json: readers see the old snapshot or the new, whole.

    Pass the text (snapshot_text, made while holding the writer's lock) when other
    threads may change the store meanwhile: the dict shares the store's objects."""
    text = payload if isinstance(payload, str) else snapshot_text(payload)
    data_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".store-", dir=data_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o640)
        os.replace(tmp, data_dir / STORE_FILE)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
