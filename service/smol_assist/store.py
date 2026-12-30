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
  always). Every distinct delivery is kept, and the record's versions are
  worked out from all of them together, in a fixed order, so the outcome does
  not depend on the order they came in (`_reconcile`). A delivery that agrees
  with two versions that disagree with each other (a RINEX record within
  1 LSB of two streams 2 LSB apart) votes for neither. One version: served,
  confirmed once a source of another class delivered it. Several: the one
  delivered by more source classes than any other, and by at least two, is
  served; otherwise the record is DISPUTED, never served. Accuracy indices are
  not compared: the worse one is kept. The validity window is always the
  served version's own.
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
STORE_VERSION = 3              # 2: leap announcement with its own ref and expiry; 3: deliveries kept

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
    variants: list[Variant] = field(default_factory=list)   # worked out from deliveries
    status: str = OK
    note: str = ""
    jump: bool = False             # held as a jump until a second class confirms it
    # Every distinct (source, fields) delivered, in arrival order (order matters to nothing).
    deliveries: list[tuple[str, dict[str, int]]] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)      # sources that voted for no version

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
                "deliveries": [[s, f] for s, f in self.deliveries],
                "variants": [{"sources": v.sources, "basis": v.basis} for v in self.variants],
                "ambiguous": self.ambiguous,
                "status": self.status, "note": self.note, "jump": self.jump}

    @classmethod
    def from_json(cls, d: dict[str, Any], version: int = STORE_VERSION) -> "Entry":
        if version == 2:
            # Version 2 kept each variant's merged fields and, per delivery, only the
            # compared ones: each delivery is its variant's fields with its own compared
            # values over them.
            deliveries = []
            for v in d["variants"]:
                members = v.get("members") or [(s, {}) for s in v["sources"]]
                for source, compared in members:
                    deliveries.append((source, {**v["fields"], **compared}))
        else:
            deliveries = [(s, dict(f)) for s, f in d["deliveries"]]
        first = deliveries[0][1]
        e = Ephemeris(d["system"], d["sv"], d["ref"], dict(first), d["received"], deliveries[0][0], d["iod"])
        entry = cls(e, 0, 0, [], OK, d.get("note", ""), d.get("jump", False), deliveries)
        Store._reconcile(entry)
        Store._decide(entry)
        return entry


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
        entry = Entry(e, valid_from, valid_until, deliveries=[(e.source, dict(e.fields))])
        self._reconcile(entry)
        previous = self._previous(e)
        if previous is not None:
            distance = math.dist(orbit.position(previous.eph, e.ref), orbit.position(e, e.ref))
            if distance > JUMP_LIMIT_M:
                entry.jump = True
                entry.status = JUMP
                entry.note = f"{distance / 1000:.1f} km from the previous record"
                self._event(JUMP, e, entry.note)
        self._decide(entry)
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
    def _agree(system: str, a: tuple[str, dict[str, int]], b: tuple[str, dict[str, int]]) -> tuple[int, str | None]:
        """(largest coefficient difference in LSB, the first disagreement or None) between
        two deliveries: discrete fields exactly, coefficients exactly between streams and
        within RINEX_TOLERANCE_LSB where either is a RINEX file."""
        (sa, fa), (sb, fb) = a, b
        tolerance = RINEX_TOLERANCE_LSB if "rinex" in (source_class(sa), source_class(sb)) else 0
        for name in EXACT[system]:
            x, y = fa.get(name), fb.get(name)
            if x is not None and y is not None and x != y:
                return 0, f"{name}: {x} ({sa}) against {y} ({sb})"
        worst = 0
        for name in COMPARE[system]:
            x, y = fa.get(name), fb.get(name)
            if x is None or y is None:
                continue
            worst = max(worst, abs(x - y))
            if abs(x - y) > tolerance:
                return worst, f"{name}: {x} ({sa}) against {y} ({sb})"
        return worst, None

    @classmethod
    def _reconcile(cls, entry: Entry) -> None:
        """The versions of a record, from all its deliveries, the same whatever order they
        came in. Deliveries are taken best first (a stream's exact integers before a
        RINEX file's rounded ones, then by name and values); each joins the first version
        it agrees with in full (every delivery in it), so tolerance cannot chain, or
        starts a new one. Then any delivery that also agrees in full with another
        version sits between two that disagree: it votes for neither (entry.ambiguous).
        Each version's fields are its best delivery's, with fields that delivery lacks
        (RINEX has no GLONASS ft, m, nt) from the others, and the worst accuracy index."""
        system = entry.eph.system
        ordered = sorted(entry.deliveries, key=lambda d: _basis_key(system, d[0], d[1]))
        groups: list[list[tuple[str, dict[str, int]]]] = []
        for d in ordered:
            for g in groups:
                if all(cls._agree(system, m, d)[1] is None for m in g):
                    g.append(d)
                    break
            else:
                groups.append([d])
        voting, ambiguous = [], []
        for i, g in enumerate(groups):
            keep = []
            for d in g:
                if any(all(cls._agree(system, m, d)[1] is None for m in h) for j, h in enumerate(groups) if j != i):
                    ambiguous.append(d[0])
                else:
                    keep.append(d)
            voting.append(keep)
        if not any(voting):                        # nothing left to vote: keep the groups as found
            voting, ambiguous = groups, []
        acc = ACCURACY[system]
        variants = []
        for g in voting:
            if not g:
                continue
            basis_source, basis_fields = g[0]
            fields = dict(basis_fields)
            for _, f in g[1:]:
                for name, value in f.items():
                    fields.setdefault(name, value)
            worst_acc = max((f.get(acc) for _, f in g if f.get(acc) is not None), default=None)
            if worst_acc is not None:
                fields[acc] = worst_acc
            sources = list(dict.fromkeys(s for s, _ in g))
            variants.append(Variant(fields, sources, basis_source, worst_acc,
                                    [(s, cls._compared(system, f)) for s, f in g]))
        entry.variants = variants
        entry.ambiguous = sorted(set(ambiguous))

    def _merge(self, existing: Entry, e: Ephemeris) -> str:
        """A delivery is kept (unless the same source sent the same values before), the
        versions worked out again from all deliveries, and the outcome decided from all
        of them together, so arrival order cannot change it."""
        delivery = (e.source, dict(e.fields))
        compared = self._compared(e.system, e.fields)
        if any(s == e.source and self._compared(e.system, f) == compared for s, f in existing.deliveries):
            return "duplicate"                     # NTRIP repeats records; RINEX files overlap
        first_source = existing.deliveries[0][0]
        top_before = existing.chosen
        classes_before = set(top_before.classes) if existing.status == OK else set()
        known_class = source_class(e.source) in {source_class(s) for s, _ in existing.deliveries}
        existing.deliveries.append(delivery)
        self._reconcile(existing)
        before = existing.status
        self._decide(existing)

        mine = next((v for v in existing.variants if e.source in v.sources and
                     any(s == e.source and m == compared for s, m in v.members)), None)
        if mine is None:                           # between two versions: votes for neither
            self._count(first_source, e.source, "disputed")
            outcome = "ambiguous"
        elif len(existing.variants) > 1 and mine is not existing.chosen:
            self._count(first_source, e.source, "disputed")
            outcome = "outvoted"
        else:
            worst = max((self._agree(e.system, (s, m), (e.source, compared))[0] for s, m in mine.members), default=0)
            new_class = source_class(e.source) not in classes_before
            if new_class:
                self._count(first_source, e.source, "exact" if worst == 0 else "within_1lsb")
            outcome = "confirmed" if new_class and not known_class else "duplicate"
        if existing.status == DISPUTED:
            if before != DISPUTED:
                self._event(DISPUTED, e, existing.note)
            return DISPUTED
        if outcome == "outvoted":
            self._event("outvoted", e, existing.note)
        return outcome

    @staticmethod
    def _decide(entry: Entry) -> None:
        """Status and served variant from all variants: one variant is served; with
        several, the one delivered by more source classes than any other, and by at
        least two, is served (the others are outvoted); otherwise the record is
        DISPUTED. A jump stays held until the served variant has two classes. The
        window is always worked out from the variant held (TRUST: a window kept from
        another variant once served a record an hour past its fit interval)."""
        ranked = sorted(entry.variants, key=lambda v: (-len(v.classes),
                                                       _basis_key(entry.eph.system, v.basis, v.fields)))
        top = ranked[0]
        entry.eph.fields = top.fields
        entry.eph.source = top.basis
        entry.valid_from, entry.valid_until = entry.eph.window()
        if len(ranked) > 1 and not (len(top.classes) >= 2 and len(top.classes) > len(ranked[1].classes)):
            entry.status = DISPUTED                # not served; kept so the snapshot is order-free
            a, b = ranked[0], ranked[1]
            differing = sorted(k for k in set(a.fields) & set(b.fields) if a.fields[k] != b.fields[k])
            entry.note = (f"{len(entry.variants)} versions: {', '.join(differing[:4])} differ "
                          f"({', '.join(a.sources[:2])} against {', '.join(b.sources[:2])})")
            return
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
        if kind == "utc" and p.fields.get("dt_lsf") is None and detail \
                and now <= detail["valid_until"] - margin and system in ("gps", "gal", "qzss"):
            # RINEX 2, and many station files, carry no leap announcement: take the
            # newest complete one (GPS, Galileo and QZSS share the week and day count
            # modulo 256), only while it has the margin itself, and serve the set no
            # longer than the announcement lasts (TRUST: a borrowed part must not
            # outlive its own window). With none, the fields stay None and no UTC frame
            # is built.
            p = Param(p.system, p.kind, {**p.fields, **{k: detail[k] for k in ("dt_lsf", "wn_lsf", "dn")}},
                      p.valid_from, min(p.valid_until, detail["valid_until"]), p.received, p.source, p.ref)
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
        if d.get("version") not in (2, STORE_VERSION):    # 2: read, and written back as 3
            raise ValueError("unexpected store snapshot version")
        store = cls()
        store.leap = d.get("leap", gt.DEFAULT_LEAP_SECONDS)
        store.leap_detail = d.get("leap_detail")
        for raw in d.get("entries", []):
            store._put(Entry.from_json(raw, d["version"]))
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
