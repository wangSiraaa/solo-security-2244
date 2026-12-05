"""Tool-room / dispatch issuance desk.

The repair booking desk only decides *when* a measurement may happen.  This
module is the desk that decides *with what*: it custodies the physical clamps
(检修夹) kept in maintenance cabinets and only lets one out against a
**dispatch allowance** that combines

1. a *real* appointment -- a booking that actually exists in the
   :class:`~privacy_desk.booking.BookingDesk` and is `booked`;
2. an *approved task* -- the work order carries ``task_approved``;
3. an *exact receipt* -- a signed-out exact count, never a range.

Three things the prose cares about are modelled explicitly:

**Calibration, not a hard-coded cabinet number.**
    An item is usable only when a calibration valid *for this measurement,
    this range and this date* is attached to it.  A cabinet may hold one
    currently-valid *complete-set* calibration (``成套检定``), or it may be split
    open and each item carry its own *single-item* calibration (``单件检定``).
    Selection searches every item in the store by measurement range and
    appearance -- never by a pre-written cabinet id -- so a brand-new suitable
    item can go through the same draw/return flow.

**A per-order trace.**
    Every issue records which cabinet it came from (``出柜``), the calibration
    boundary *as it stood at issue time* (so it can be recalled later even after
    the calibration lapses or changes), then installation (``安装``), start of
    work (``安装后开工``), return (``归还``) and re-verification (``复验``).

**Two selectable service policies.**  Both can physically issue items:

``policy="fullset"`` ("完整配合能力先作承诺")
    Promise the complete matched capability up front: only issue a whole,
    intact matched set under its *complete-set* calibration.  A second item is
    not separately drawn; the set is re-closed when everything is returned and
    re-verified.

``policy="component"`` ("按分件的现时可验证状态接单")
    Accept orders component-by-component on each item's current verifiable
    state: split the set apart and issue a single item only while *its own*
    calibration is currently valid.  Later, when every item is back and
    re-verified, the set can be re-closed.

A permit that is kept while an *uncalibrated* replacement clamp is swapped in
must never be treated as "work started": installation re-checks the effective
item's calibration at the current time and refuses if it does not hold.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .booking import BookingDesk
from .ledger import Ledger


class ToolRoomError(Exception):
    """Raised when a physical draw / install / return cannot be carried out."""


# ---------------------------------------------------------------------------
# calibration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Calibration:
    """A calibration certificate.

    ``kind`` is ``"set"`` (成套检定, valid for the whole matched set) or
    ``"item"`` (单件检定, valid for one item even after the set is split).
    ``measures`` are the measurement kinds covered (e.g. ``("pressure",)``,
    ``("depth",)`` or both).  ``[lo, hi]`` is the range boundary and
    ``valid_from``/``valid_to`` are ISO dates compared lexicographically.
    """

    cert_id: str
    kind: str
    measures: Tuple[str, ...]
    lo: float
    hi: float
    valid_from: str
    valid_to: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "measures", tuple(self.measures))
        if self.kind not in ("set", "item"):
            raise ToolRoomError(f"unknown calibration kind {self.kind!r}")
        if not self.measures:
            raise ToolRoomError("calibration must cover at least one measurement")
        if self.lo > self.hi:
            raise ToolRoomError("calibration range has lo > hi")
        if self.valid_from > self.valid_to:
            raise ToolRoomError("calibration valid_from > valid_to")

    def valid_on(self, when: str) -> bool:
        return self.valid_from <= when <= self.valid_to

    def fits(self, measure: str, lo: float, hi: float, when: str) -> bool:
        return (
            measure in self.measures
            and self.lo <= lo
            and hi <= self.hi
            and self.valid_on(when)
        )

    def boundary(self) -> dict:
        """The calibration boundary *snapshot* recorded at issue time."""
        return {
            "cert_id": self.cert_id,
            "kind": self.kind,
            "measures": list(self.measures),
            "lo": self.lo,
            "hi": self.hi,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
        }


# ---------------------------------------------------------------------------
# physical stock
# ---------------------------------------------------------------------------
@dataclass
class ClampItem:
    """One physical clamp in the store."""

    item_id: str
    measure: str  # "pressure" | "depth" | ...
    range_lo: float
    range_hi: float
    cabinet: str
    appearance_ok: bool = True
    paired_with: Optional[str] = None
    item_calibration: Optional[Calibration] = None  # 单件检定
    state: str = "in_store"  # in_store | issued | installed | working | returned
    location: Optional[str] = None

    def __post_init__(self) -> None:
        if self.range_lo > self.range_hi:
            raise ToolRoomError("item range has lo > hi")
        if self.appearance_ok not in (True, False):
            raise ToolRoomError("appearance_ok must be boolean")

    def suitable_for(self, measure: str, lo: float, hi: float, need_appearance: bool) -> bool:
        if self.measure != measure:
            return False
        if not (self.range_lo <= lo and hi <= self.range_hi):
            return False
        if need_appearance and not self.appearance_ok:
            return False
        return True


@dataclass
class Cabinet:
    """A maintenance cabinet holding a matched set and/or item calibrations."""

    cabinet_id: str
    set_calibration: Optional[Calibration] = None  # 成套检定
    intact: bool = True      # matched pair environment intact?
    split: bool = False      # broken apart by a component draw?
    recalibration_required: bool = False


# ---------------------------------------------------------------------------
# dispatch records
# ---------------------------------------------------------------------------
@dataclass
class Recipient:
    """A person on the tool room's roster authorised to take a clamp for use."""

    name: str
    measures: Tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "measures", tuple(self.measures))
        if not self.measures:
            raise ToolRoomError("a recipient must be authorised for at least one measure")


@dataclass
class WorkOrder:
    """An approved maintenance task that may request an allowance to draw.

    ``recipient`` names the roster member who will take the clamp for use.
    ``station`` is the bench/station; the prose's "换空台" is a switch to an
    empty station, handled by :meth:`ToolRoom.switch_to_empty_station`.
    """

    order_id: str
    measure: str
    range_lo: float
    range_hi: float
    site: str
    window_start: str
    window_end: str
    booking_id: str = ""
    receipt_id: str = ""
    task_approved: bool = False
    require_appearance: bool = True
    recipient: str = ""
    station: str = ""
    status: str = "draft"  # draft | allowed | issued | installed | started | ...
    history: List[dict] = field(default_factory=list)

    def slip(self) -> dict:
        """The dispatch slip (联) as it currently stands -- site + time range."""
        return {
            "order_id": self.order_id,
            "site": self.site,
            "station": self.station,
            "window_start": self.window_start,
            "window_end": self.window_end,
        }


@dataclass
class IssueRecord:
    """A draw of a physical clamp for one work order (one trace line)."""

    issuance_id: str
    order_id: str
    item_id: str
    cabinet: str
    boundary: Optional[dict]  # calibration boundary frozen at issue time
    issued_at: str
    set_draw_id: Optional[str] = None
    installed_at: Optional[str] = None
    started_at: Optional[str] = None
    returned_at: Optional[str] = None
    reverified_at: Optional[str] = None
    status: str = "issued"  # issued | installed | working | returned | reverified
    notes: List[str] = field(default_factory=list)

    @property
    def started(self) -> bool:
        return self.started_at is not None

    def to_dict(self) -> dict:
        return {
            "issuance_id": self.issuance_id,
            "order_id": self.order_id,
            "item_id": self.item_id,
            "cabinet": self.cabinet,
            "boundary": self.boundary,
            "issued_at": self.issued_at,
            "set_draw_id": self.set_draw_id,
            "installed_at": self.installed_at,
            "started_at": self.started_at,
            "returned_at": self.returned_at,
            "reverified_at": self.reverified_at,
            "status": self.status,
            "started": self.started,
            "notes": list(self.notes),
        }


@dataclass
class AllowanceBasis:
    """Why the dispatch office may (or may not) let this order draw a clamp."""

    order_id: str
    booking_id: str
    receipt_id: str
    ok: bool
    reasons: Tuple[str, ...] = ()
    permit_id: Optional[str] = None


@dataclass
class AnomalyReturn:
    """A complete-set anomaly return slip (成套异常回单)."""

    slip_id: str
    cabinet: str
    measure: str
    lo: float
    hi: float
    stage: str = "received"  # received | onsite_recheck | calibrator_confirmed
    implicated: Tuple[str, ...] = ()    # may start with one range, escalate to items
    left_pair_env: Tuple[str, ...] = ()
    suspected_unreturned: Tuple[str, ...] = ()
    notice: str = ""

    def to_dict(self) -> dict:
        return {
            "slip_id": self.slip_id,
            "cabinet": self.cabinet,
            "measure": self.measure,
            "lo": self.lo,
            "hi": self.hi,
            "stage": self.stage,
            "implicated": list(self.implicated),
            "left_pair_env": list(self.left_pair_env),
            "suspected_unreturned": list(self.suspected_unreturned),
            "notice": self.notice,
        }


# ---------------------------------------------------------------------------
# the desk
# ---------------------------------------------------------------------------
class ToolRoom:
    def __init__(
        self,
        bookings: BookingDesk,
        ledger: Ledger,
        *,
        policy: str = "component",
        now: str = "2026-12-05",
    ) -> None:
        if policy not in ("fullset", "component"):
            raise ToolRoomError(f"unknown service policy {policy!r}")
        self.bookings = bookings
        self.ledger = ledger
        self.policy = policy
        self.now = now

        self._cabinets: Dict[str, Cabinet] = {}
        self._items: Dict[str, ClampItem] = {}
        self._orders: Dict[str, WorkOrder] = {}
        self._issuances: Dict[str, IssueRecord] = {}
        self._anomalies: Dict[str, AnomalyReturn] = {}
        self._recipients: Dict[str, Recipient] = {}
        self._stations: Dict[str, str] = {}  # station -> holder order id
        self._iss_counter = 0
        self._permit_counter = 0
        self._slip_counter = 0

    # -- roster & stations -------------------------------------------------
    def add_recipient(self, recipient: Recipient) -> Recipient:
        self._recipients[recipient.name] = recipient
        return recipient

    def add_station(self, name: str) -> None:
        self._stations.setdefault(name, "")

    def station_holders(self) -> Dict[str, str]:
        return {s: h for s, h in self._stations.items() if h}

    def switch_to_empty_station(self, order: WorkOrder, station: str) -> WorkOrder:
        """Swap the order onto an empty bench station ("换空台").

        Only an unused station may be taken; if the named station is occupied
        the switch is refused.  The order keeps its permit and drawn item.
        """
        if station not in self._stations:
            raise ToolRoomError(f"unknown station {station!r}")
        if self._stations[station]:
            raise ToolRoomError(
                f"station {station!r} is occupied by order {self._stations[station]!r}"
            )
        if order.station and self._stations.get(order.station) == order.order_id:
            self._stations[order.station] = ""
        self._stations[station] = order.order_id
        order.history.append(
            {"event": "switch_station", "station": station, "at": self.now}
        )
        order.station = station
        return order

    # -- stock administration --------------------------------------------
    def add_cabinet(self, cabinet: Cabinet) -> Cabinet:
        self._cabinets[cabinet.cabinet_id] = cabinet
        return cabinet

    def add_item(self, item: ClampItem) -> ClampItem:
        if item.cabinet not in self._cabinets:
            self.add_cabinet(Cabinet(cabinet_id=item.cabinet))
        self._items[item.item_id] = item
        return item

    def add_order(self, order: WorkOrder) -> WorkOrder:
        if not (0 <= order.range_lo <= order.range_hi):
            raise ToolRoomError("work order range invalid")
        self._orders[order.order_id] = order
        return order

    def item(self, item_id: str) -> ClampItem:
        if item_id not in self._items:
            raise ToolRoomError(f"unknown item {item_id!r}")
        return self._items[item_id]

    def cabinet(self, cabinet_id: str) -> Cabinet:
        if cabinet_id not in self._cabinets:
            raise ToolRoomError(f"unknown cabinet {cabinet_id!r}")
        return self._cabinets[cabinet_id]

    def items_in(self, cabinet_id: str) -> List[ClampItem]:
        return [i for i in self._items.values() if i.cabinet == cabinet_id]

    def set_now(self, when: str) -> None:
        self.now = when

    # -- allowance basis (真实预约 + 获批任务 + 确数回执) -----------------
    def allowance_basis(self, order: WorkOrder) -> AllowanceBasis:
        reasons: List[str] = []

        if not order.task_approved:
            reasons.append("task is not approved")

        real_booking = next(
            (b for b in self.bookings.bookings()
             if b.booking_id == order.booking_id and b.status == "booked"),
            None,
        )
        if real_booking is None:
            reasons.append(
                f"no real booked appointment {order.booking_id!r} on the desk"
            )

        receipt = None
        try:
            receipt = self.ledger.get(order.receipt_id)
        except Exception:
            reasons.append(f"unknown receipt {order.receipt_id!r}")
        if receipt is not None and not receipt.bookable:
            reasons.append(
                f"receipt {order.receipt_id!r} is not an exact signed-out count"
            )

        # The named recipient must be on the roster and authorised for this
        # measurement; else the tool room may not let the clamp go.
        if order.recipient:
            recip = self._recipients.get(order.recipient)
            if recip is None:
                reasons.append(
                    f"recipient {order.recipient!r} is not on the tool-room roster"
                )
            elif order.measure not in recip.measures:
                reasons.append(
                    f"recipient {order.recipient!r} is not authorised for "
                    f"measurement {order.measure!r}"
                )
        else:
            reasons.append("no named recipient on the work order")

        return AllowanceBasis(
            order_id=order.order_id,
            booking_id=order.booking_id,
            receipt_id=order.receipt_id,
            ok=not reasons,
            reasons=tuple(reasons),
        )

    def grant_permit(self, order: WorkOrder) -> str:
        """Issue the allowance-to-draw basis (允领依据) for a work order."""
        basis = self.allowance_basis(order)
        if not basis.ok:
            raise ToolRoomError(
                f"cannot grant permit for {order.order_id}: " + "; ".join(basis.reasons)
            )
        self._permit_counter += 1
        permit_id = f"PERMIT-{self._permit_counter:03d}"
        order.status = "allowed"
        order.history.append(
            {"event": "permit", "permit_id": permit_id, "at": self.now}
        )
        return permit_id

    # -- calibration lookup ----------------------------------------------
    def _valid_calibration(
        self, item: ClampItem, measure: str, lo: float, hi: float, when: str
    ) -> Optional[Calibration]:
        """A calibration currently usable for ``item`` for this measurement.

        Prefers the item's own single-item calibration; otherwise, if the
        cabinet's matched environment is intact, the complete-set calibration.
        """
        if item.item_calibration and item.item_calibration.fits(measure, lo, hi, when):
            return item.item_calibration
        cab = self.cabinet(item.cabinet)
        if (
            cab.intact
            and not cab.recalibration_required
            and cab.set_calibration
            and cab.set_calibration.fits(measure, lo, hi, when)
        ):
            return cab.set_calibration
        return None

    # -- selection (by range + appearance, never by a fixed cabinet id) ---
    def select_single_item(self, order: WorkOrder) -> Tuple[ClampItem, Calibration]:
        """Find an in-store clamp matching the task by range and appearance.

        Under the component policy an item may be drawn while *either* its own
        single-item calibration is valid, *or* -- if the matched set is still
        intact -- the cabinet's complete-set calibration covers it.  Nothing is
        pinned to a pre-written cabinet number; a brand-new suitable item is
        found the same way as any other.
        """
        for item in sorted(self._items.values(), key=lambda i: i.item_id):
            if item.state != "in_store":
                continue
            if not item.suitable_for(
                order.measure, order.range_lo, order.range_hi, order.require_appearance
            ):
                continue
            cal = self._valid_calibration(
                item, order.measure, order.range_lo, order.range_hi, self.now
            )
            if cal is not None:
                return item, cal
        raise ToolRoomError(
            f"no in-store clamp with a currently valid calibration matches "
            f"measurement {order.measure!r} range [{order.range_lo},{order.range_hi}]"
        )

    def _select_fullset(self, order: WorkOrder) -> Tuple[Cabinet, Calibration]:
        need_app = order.require_appearance
        for cab in sorted(self._cabinets.values(), key=lambda c: c.cabinet_id):
            cal = cab.set_calibration
            if (
                cal is None
                or not cab.intact
                or cab.recalibration_required
                or not cal.valid_on(self.now)
                or order.measure not in cal.measures
                or not (cal.lo <= order.range_lo and order.range_hi <= cal.hi)
            ):
                continue
            members = self.items_in(cab.cabinet_id)
            if not any(
                m.suitable_for(order.measure, order.range_lo, order.range_hi, need_app)
                for m in members
            ):
                continue
            return cab, cal
        raise ToolRoomError(
            "no intact matched set with a valid complete-set calibration covers "
            f"measurement {order.measure!r} range [{order.range_lo},{order.range_hi}]"
        )

    # -- issuing ----------------------------------------------------------
    def issue(self, order: WorkOrder) -> IssueRecord:
        """Draw the clamp(s) for ``order`` and freeze the calibration boundary."""
        if order.status not in ("allowed",):
            raise ToolRoomError(
                f"order {order.order_id!r} has no allowance-to-draw basis "
                f"(status={order.status!r})"
            )
        if self.now > order.window_end:
            raise ToolRoomError(
                f"order {order.order_id!r} window expired at {order.window_end}; "
                "an expired session cannot draw a clamp"
            )
        if self.now < order.window_start:
            raise ToolRoomError(
                f"order {order.order_id!r} window opens at {order.window_start}"
            )

        if self.policy == "component":
            item, cal = self.select_single_item(order)
            return self._draw_component(order, item, cal)

        cab, cal = self._select_fullset(order)
        return self._draw_fullset(order, cab, cal)

    def _draw_component(
        self, order: WorkOrder, item: ClampItem, cal: Calibration
    ) -> IssueRecord:
        cab = self.cabinet(item.cabinet)
        item.state = "issued"
        item.location = order.site
        # Taking *any* member out of a cabinet that holds a complete-set
        # calibration dissolves the matched environment, whether the draw
        # was justified by the set certificate or the item's own one.  Only
        # a purely single-item cabinet is left un-split.
        if cab.set_calibration is not None:
            cab.intact = False
            cab.split = True
        rec = self._new_issuance(order, item, cab.cabinet_id, cal, set_draw_id=None)
        order.status = "issued"
        order.history.append({"event": "draw", "issuance_id": rec.issuance_id, "at": self.now})
        return rec

    def _draw_fullset(
        self, order: WorkOrder, cab: Cabinet, cal: Calibration
    ) -> IssueRecord:
        """Deploy the *whole* matched set together under its set calibration.

        The full-set policy promises the complete matching capability up front,
        so it may only issue when every member is still in store.  There is no
        separate "second item" draw; the set is re-closed only after everything
        comes back and re-verifies.
        """
        members = self.items_in(cab.cabinet_id)
        out = [m.item_id for m in members if m.state != "in_store"]
        if out:
            raise ToolRoomError(
                "full matched set cannot be completed; still out: " + ", ".join(out)
            )
        set_draw_id = f"SET-{cab.cabinet_id}-{self.now}"
        target: Optional[IssueRecord] = None
        for item in sorted(members, key=lambda i: i.item_id):
            item.state = "issued"
            item.location = order.site
            rec = self._new_issuance(order, item, cab.cabinet_id, cal, set_draw_id=set_draw_id)
            if (
                target is None
                and item.suitable_for(
                    order.measure, order.range_lo, order.range_hi, order.require_appearance
                )
            ):
                target = rec
        if target is None:
            # nothing fit: roll the draw back so the set is not left half out
            for item in members:
                item.state = "in_store"
                item.location = cab.cabinet_id
            for rec_id in [r.issuance_id for r in reversed(list(self._issuances.values()))
                           if r.set_draw_id == set_draw_id]:
                del self._issuances[rec_id]
            raise ToolRoomError(
                f"no member of set {cab.cabinet_id!r} fits measurement "
                f"{order.measure!r} range [{order.range_lo},{order.range_hi}]"
            )
        # the whole set is deployed together, so the matched environment stays
        # intact; the set calibration remains the frozen boundary for all items.
        order.status = "issued"
        order.history.append(
            {"event": "draw_set", "cabinet": cab.cabinet_id, "set_draw_id": set_draw_id,
             "at": self.now}
        )
        return target

    def _new_issuance(
        self,
        order: WorkOrder,
        item: ClampItem,
        cabinet_id: str,
        cal: Optional[Calibration],
        *,
        set_draw_id: Optional[str],
    ) -> IssueRecord:
        self._iss_counter += 1
        rec = IssueRecord(
            issuance_id=f"IS-{self._iss_counter:03d}",
            order_id=order.order_id,
            item_id=item.item_id,
            cabinet=cabinet_id,
            boundary=cal.boundary() if cal else None,
            issued_at=self.now,
            set_draw_id=set_draw_id,
            status="issued",
        )
        self._issuances[rec.issuance_id] = rec
        return rec

    # -- recall the boundary it had *when* it was issued ------------------
    def recall_calibration_boundary(self, issuance_id: str) -> Optional[dict]:
        rec = self._issuance(issuance_id)
        # Deliberately return the frozen snapshot, not today's calibration.
        return dict(rec.boundary) if rec.boundary is not None else None

    # -- install / start / return / reverify ------------------------------
    def _issuance(self, issuance_id: str) -> IssueRecord:
        if issuance_id not in self._issuances:
            raise ToolRoomError(f"unknown issuance {issuance_id!r}")
        return self._issuances[issuance_id]

    def _unit(self, rec: IssueRecord) -> List[IssueRecord]:
        """The physical unit a draw belongs to.

        A full-set draw deploys the whole matched set as one unit, so operating
        on any member cascades to its siblings.  A component draw is a single
        item.  Each step below guards on the sibling's own timestamps so the
        cascade is idempotent.
        """
        if self.policy == "fullset" and rec.set_draw_id is not None:
            return [
                r for r in self._issuances.values()
                if r.set_draw_id == rec.set_draw_id
            ]
        return [rec]

    def install(self, issuance_id: str, *, item_id: Optional[str] = None) -> IssueRecord:
        """Install the drawn clamp.

        The *originally drawn* item is validated against the calibration
        boundary frozen when it was issued -- so an item drawn while a matched
        set was intact keeps the legitimacy it had at draw time even though the
        split itself dissolved the set calibration.  A *substituted* item is a
        new physical article and must have a calibration valid **now**; a
        retained permit with an uncalibrated replacement swapped in is refused
        here and therefore can never be marked as work started.
        """
        rec = self._issuance(issuance_id)
        if rec.status != "issued":
            raise ToolRoomError(f"issuance {issuance_id!r} is {rec.status!r}, not issuable")
        order = self._orders[rec.order_id]

        if item_id and item_id != rec.item_id:
            # A substituted article must carry a calibration valid right now.
            substitute = self.item(item_id)
            cal = self._valid_calibration(
                substitute, order.measure, order.range_lo, order.range_hi, self.now
            )
            if cal is None:
                rec.notes.append(
                    f"install refused: substituted item {item_id!r} has no current "
                    "calibration for this measurement"
                )
                raise ToolRoomError(
                    f"cannot install substituted item {item_id!r}: not calibrated for "
                    f"{order.measure!r} [{order.range_lo},{order.range_hi}] on {self.now}"
                )
            old = self.item(rec.item_id)
            if old.state == "issued":
                old.state = "in_store"
                old.location = old.cabinet
            rec.item_id = substitute.item_id
            rec.boundary = cal.boundary()
            rec.notes.append(f"substituted calibrated item {substitute.item_id}")
        elif not self._boundary_covers(rec.boundary, order, at=rec.issued_at):
            rec.notes.append(
                "install refused: the drawn item's calibration boundary does not "
                "cover this task"
            )
            raise ToolRoomError(
                f"cannot install item {rec.item_id!r}: its calibration boundary "
                "does not cover this task"
            )

        for target in self._unit(rec):
            item = self.item(target.item_id)
            item.state = "installed"
            item.location = order.site
            target.installed_at = self.now
            target.status = "installed"
        order.status = "installed"
        order.history.append({"event": "install", "issuance_id": issuance_id, "at": self.now})
        return rec

    @staticmethod
    def _boundary_covers(
        boundary: Optional[dict], order: WorkOrder, *, at: str
    ) -> bool:
        if boundary is None:
            return False
        return (
            order.measure in boundary["measures"]
            and boundary["lo"] <= order.range_lo
            and order.range_hi <= boundary["hi"]
            and boundary["valid_from"] <= at <= boundary["valid_to"]
        )

    def start_work(self, issuance_id: str) -> IssueRecord:
        """Mark work started -- only after a calibrated installation."""
        rec = self._issuance(issuance_id)
        if rec.installed_at is None:
            raise ToolRoomError(
                f"issuance {issuance_id!r} is not installed; work cannot start"
            )
        if rec.boundary is None:
            raise ToolRoomError(
                f"issuance {issuance_id!r} was installed without a valid "
                "calibration boundary; must not be counted as started"
            )
        order = self._orders[rec.order_id]
        # Re-verify the frozen boundary is still valid for today's measurement.
        if not (
            order.measure in rec.boundary["measures"]
            and rec.boundary["lo"] <= order.range_lo
            and order.range_hi <= rec.boundary["hi"]
            and rec.boundary["valid_from"] <= self.now <= rec.boundary["valid_to"]
        ):
            raise ToolRoomError(
                f"issuance {issuance_id!r} boundary no longer covers this task on {self.now}"
            )
        for target in self._unit(rec):
            if target.installed_at is None:
                continue
            target.started_at = self.now
            target.status = "working"
            self.item(target.item_id).state = "working"
        order.status = "started"
        order.history.append({"event": "start", "issuance_id": issuance_id, "at": self.now})
        return rec

    def return_item(self, issuance_id: str) -> IssueRecord:
        rec = self._issuance(issuance_id)
        if rec.started_at is None:
            raise ToolRoomError(
                f"issuance {issuance_id!r} was never started; it cannot be returned"
            )
        if rec.returned_at is not None:
            raise ToolRoomError(f"issuance {issuance_id!r} is already returned")
        for target in self._unit(rec):
            if target.started_at is None:
                continue
            item = self.item(target.item_id)
            item.state = "returned"
            item.location = target.cabinet
            target.returned_at = self.now
            target.status = "returned"
        self._orders[rec.order_id].history.append(
            {"event": "return", "issuance_id": issuance_id, "at": self.now}
        )
        return rec

    def reverify(self, issuance_id: str, *, passed: bool = True) -> IssueRecord:
        """Re-verify a returned clamp; only a passing one goes back to stock."""
        rec = self._issuance(issuance_id)
        if rec.returned_at is None:
            raise ToolRoomError(
                f"issuance {issuance_id!r} has not been returned; nothing to re-verify"
            )
        for target in self._unit(rec):
            if target.returned_at is None:
                continue
            item = self.item(target.item_id)
            if not passed:
                item.state = "quarantine"
                target.status = "failed_reverify"
                target.notes.append("re-verification failed")
                continue
            item.state = "in_store"
            item.location = target.cabinet
            target.reverified_at = self.now
            target.status = "reverified"
            target.notes.append("re-verified")
        self._orders[rec.order_id].history.append(
            {"event": "reverify", "issuance_id": issuance_id, "at": self.now}
        )
        self._maybe_reclose(rec.cabinet)
        return rec

    # -- second item / re-close the set -----------------------------------
    def next_step(self, cabinet_id: str) -> dict:
        """After one item is out, say when the second may go or the set closes.

        * ``component``: a second item may be issued as soon as its own
          single-item calibration is currently valid (even while the set is
          split); the set re-closes when every item is back and re-verified.
        * ``fullset``: the whole set went out together, so there is no separate
          second draw; the set re-closes only after everything returns and
          re-verifies.
        """
        cab = self.cabinet(cabinet_id)
        members = self.items_in(cabinet_id)

        if self.policy == "component":
            if cab.split and not cab.recalibration_required:
                candidates = []
                for m in sorted(members, key=lambda i: i.item_id):
                    if m.state != "in_store":
                        continue
                    cal = m.item_calibration
                    if cal and cal.valid_on(self.now):
                        candidates.append(m.item_id)
                if candidates:
                    return {
                        "can_issue_next": True,
                        "can_reclose_set": False,
                        "detail": (
                            "second item(s) with valid single-item calibration: "
                            + ", ".join(candidates)
                        ),
                    }
            if cab.split and cab.recalibration_required:
                return {
                    "can_issue_next": False,
                    "can_reclose_set": False,
                    "detail": "set requires recalibration before it can be used again",
                }

        # re-close check (component after all back, or fullset after all back)
        all_back = all(m.state == "in_store" for m in members) and members
        if all_back:
            return {
                "can_issue_next": True,
                "can_reclose_set": True,
                "detail": "every item is back and re-verified; the set can be re-closed",
            }
        waiting = [m.item_id for m in members if m.state != "in_store"]
        return {
            "can_issue_next": False,
            "can_reclose_set": False,
            "detail": "waiting on items: " + ", ".join(waiting),
        }

    def reclose_set(self, cabinet_id: str) -> Cabinet:
        """Re-close the matched set once everything is back and re-verified."""
        cab = self.cabinet(cabinet_id)
        members = self.items_in(cabinet_id)
        if not members:
            raise ToolRoomError(f"cabinet {cabinet_id!r} has no items")
        not_back = [m.item_id for m in members if m.state != "in_store"]
        if not_back:
            raise ToolRoomError(
                "cannot re-close the set; still out: " + ", ".join(not_back)
            )
        if cab.recalibration_required:
            raise ToolRoomError(
                f"cabinet {cabinet_id!r} requires recalibration before re-closing"
            )
        cab.intact = True
        cab.split = False
        return cab

    def _maybe_reclose(self, cabinet_id: str) -> None:
        cab = self._cabinets.get(cabinet_id)
        if cab is None:
            return
        members = self.items_in(cabinet_id)
        if not members:
            return
        if all(m.state == "in_store" for m in members) and not cab.recalibration_required:
            cab.intact = True
            cab.split = False

    def recertify_set(self, cabinet_id: str, calibration: Calibration) -> Cabinet:
        """Install a fresh complete-set calibration and allow re-closing."""
        cab = self.cabinet(cabinet_id)
        if calibration.kind != "set":
            raise ToolRoomError("a set recertification must be a 'set' calibration")
        cab.set_calibration = calibration
        cab.recalibration_required = False
        return cab

    # -- venue change ------------------------------------------------------
    def reroute(
        self,
        order: WorkOrder,
        *,
        new_site: str,
        window_start: str,
        window_end: str,
    ) -> WorkOrder:
        """Move dispatch to another site; the old slip's time range changes.

        The permit is retained; only the slip (site + window) changes.  No new
        item is drawn here, so substituting an uncalibrated clamp remains
        blocked at installation.
        """
        if window_start > window_end:
            raise ToolRoomError("reroute window has start > end")
        order.history.append(
            {
                "event": "reroute",
                "from_site": order.site,
                "from_window": (order.window_start, order.window_end),
                "to_site": new_site,
                "to_window": (window_start, window_end),
                "at": self.now,
            }
        )
        order.site = new_site
        order.window_start = window_start
        order.window_end = window_end
        # reflect the new venue on any clamp that is already out for this order
        for rec in self._issuances.values():
            if rec.order_id == order.order_id and rec.status in ("issued", "installed", "working"):
                self.item(rec.item_id).location = new_site
        return order

    # -- anomaly return slips ---------------------------------------------
    def receive_set_anomaly(
        self, cabinet_id: str, *, measure: str, lo: float, hi: float, notice: str = ""
    ) -> AnomalyReturn:
        """Record a complete-set anomaly return slip naming *one range*.

        A previously-issued clamp may still be out, so it is flagged as
        suspected-unreturned.  The slip starts by implicating no items beyond
        that one range.
        """
        self.cabinet(cabinet_id)
        self._slip_counter += 1
        slip_id = f"AR-{self._slip_counter:03d}"
        out_items = tuple(
            r.item_id for r in self._issuances.values()
            if r.item_id in {i.item_id for i in self.items_in(cabinet_id)}
            and r.status in ("issued", "installed", "working")
        )
        slip = AnomalyReturn(
            slip_id=slip_id,
            cabinet=cabinet_id,
            measure=measure,
            lo=lo,
            hi=hi,
            stage="received",
            implicated=(),
            suspected_unreturned=out_items,
            notice=notice,
        )
        self._anomalies[slip_id] = slip
        return slip

    def onsite_recheck(self, slip_id: str, implied_items: Sequence[str] = ()) -> AnomalyReturn:
        """The on-site re-check arrives first; it only narrows the suspicion."""
        slip = self._anomaly(slip_id)
        if slip.stage != "received":
            raise ToolRoomError(f"slip {slip_id!r} is already at stage {slip.stage!r}")
        slip.stage = "onsite_recheck"
        slip.implicated = tuple(implied_items) if implied_items else slip.implicated
        return slip

    def escalate_anomaly(self, slip_id: str, extra_items: Sequence[str]) -> AnomalyReturn:
        """One range's new situation is later judged to cover a group of items."""
        slip = self._anomaly(slip_id)
        if slip.stage == "calibrator_confirmed":
            raise ToolRoomError("cannot escalate an already-confirmed anomaly")
        merged = tuple(sorted(set(slip.implicated) | set(extra_items)))
        slip.implicated = merged
        slip.notice = (slip.notice + " | escalated to a set of new items").strip(" |")
        return slip

    def calibrator_confirm(
        self, slip_id: str, left_pair_env: Sequence[str]
    ) -> AnomalyReturn:
        """The calibrator confirms which items left the matched environment.

        The on-site re-check arrives first; the calibrator may only confirm
        *after* it.  Reaching this stage is what finally establishes that some
        items left the paired environment and the matched set must be re-made.
        """
        slip = self._anomaly(slip_id)
        if slip.stage == "calibrator_confirmed":
            raise ToolRoomError(f"slip {slip_id!r} is already confirmed")
        if slip.stage != "onsite_recheck":
            raise ToolRoomError(
                f"slip {slip_id!r} is still at stage {slip.stage!r}; the on-site "
                "re-check must arrive before the calibrator confirms"
            )
        slip.stage = "calibrator_confirmed"
        slip.left_pair_env = tuple(left_pair_env)
        cab = self.cabinet(slip.cabinet)
        # Any item that left the paired environment breaks the matched set.
        if slip.left_pair_env:
            cab.intact = False
            cab.recalibration_required = True
        return slip

    def _anomaly(self, slip_id: str) -> AnomalyReturn:
        if slip_id not in self._anomalies:
            raise ToolRoomError(f"unknown anomaly slip {slip_id!r}")
        return self._anomalies[slip_id]

    # -- tracing -----------------------------------------------------------
    def trace(self, order_id: str) -> dict:
        """Per-order trace: cabinet drawn from, install, start, return, reverify."""
        recs = [r for r in self._issuances.values() if r.order_id == order_id]
        if not recs:
            raise ToolRoomError(f"no issuance recorded for order {order_id!r}")
        return {
            "order_id": order_id,
            "issuances": [r.to_dict() for r in recs],
        }

    def order(self, order_id: str) -> WorkOrder:
        if order_id not in self._orders:
            raise ToolRoomError(f"unknown order {order_id!r}")
        return self._orders[order_id]

    # -- serialisation -----------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "policy": self.policy,
            "now": self.now,
            "cabinets": [
                {
                    "cabinet_id": c.cabinet_id,
                    "set_calibration": (
                        c.set_calibration.boundary() if c.set_calibration else None
                    ),
                    "intact": c.intact,
                    "split": c.split,
                    "recalibration_required": c.recalibration_required,
                }
                for c in self._cabinets.values()
            ],
            "items": [
                {
                    "item_id": i.item_id,
                    "measure": i.measure,
                    "range_lo": i.range_lo,
                    "range_hi": i.range_hi,
                    "cabinet": i.cabinet,
                    "appearance_ok": i.appearance_ok,
                    "paired_with": i.paired_with,
                    "item_calibration": (
                        i.item_calibration.boundary() if i.item_calibration else None
                    ),
                    "state": i.state,
                    "location": i.location,
                }
                for i in self._items.values()
            ],
            "orders": [
                {
                    "order_id": o.order_id,
                    "measure": o.measure,
                    "range_lo": o.range_lo,
                    "range_hi": o.range_hi,
                    "site": o.site,
                    "window_start": o.window_start,
                    "window_end": o.window_end,
                    "booking_id": o.booking_id,
                    "receipt_id": o.receipt_id,
                    "task_approved": o.task_approved,
                    "require_appearance": o.require_appearance,
                    "recipient": o.recipient,
                    "station": o.station,
                    "status": o.status,
                    "history": list(o.history),
                }
                for o in self._orders.values()
            ],
            "issuances": [r.to_dict() for r in self._issuances.values()],
            "anomalies": [a.to_dict() for a in self._anomalies.values()],
            "recipients": [
                {"name": r.name, "measures": list(r.measures)}
                for r in self._recipients.values()
            ],
            "stations": dict(self._stations),
        }

    @classmethod
    def from_dict(
        cls,
        bookings: BookingDesk,
        ledger: Ledger,
        obj: Mapping,
    ) -> "ToolRoom":
        room = cls(
            bookings,
            ledger,
            policy=obj.get("policy", "component"),
            now=obj.get("now", "2026-12-05"),
        )
        for c in obj.get("cabinets", []):
            room.add_cabinet(
                Cabinet(
                    cabinet_id=c["cabinet_id"],
                    set_calibration=(
                        calibration_from_boundary(c["set_calibration"])
                        if c.get("set_calibration")
                        else None
                    ),
                    intact=c.get("intact", True),
                    split=c.get("split", False),
                    recalibration_required=c.get("recalibration_required", False),
                )
            )
        for i in obj.get("items", []):
            room.add_item(
                ClampItem(
                    item_id=i["item_id"],
                    measure=i["measure"],
                    range_lo=i["range_lo"],
                    range_hi=i["range_hi"],
                    cabinet=i["cabinet"],
                    appearance_ok=i.get("appearance_ok", True),
                    paired_with=i.get("paired_with"),
                    item_calibration=(
                        calibration_from_boundary(i["item_calibration"])
                        if i.get("item_calibration")
                        else None
                    ),
                    state=i.get("state", "in_store"),
                    location=i.get("location"),
                )
            )
        for o in obj.get("orders", []):
            room.add_order(
                WorkOrder(
                    order_id=o["order_id"],
                    measure=o["measure"],
                    range_lo=o["range_lo"],
                    range_hi=o["range_hi"],
                    site=o["site"],
                    window_start=o["window_start"],
                    window_end=o["window_end"],
                    booking_id=o.get("booking_id", ""),
                    receipt_id=o.get("receipt_id", ""),
                    task_approved=o.get("task_approved", False),
                    require_appearance=o.get("require_appearance", True),
                    recipient=o.get("recipient", ""),
                    station=o.get("station", ""),
                    status=o.get("status", "draft"),
                    history=list(o.get("history", [])),
                )
            )
        for r in obj.get("issuances", []):
            room._issuances[r["issuance_id"]] = IssueRecord(
                issuance_id=r["issuance_id"],
                order_id=r["order_id"],
                item_id=r["item_id"],
                cabinet=r["cabinet"],
                boundary=r.get("boundary"),
                issued_at=r.get("issued_at"),
                set_draw_id=r.get("set_draw_id"),
                installed_at=r.get("installed_at"),
                started_at=r.get("started_at"),
                returned_at=r.get("returned_at"),
                reverified_at=r.get("reverified_at"),
                status=r.get("status", "issued"),
                notes=list(r.get("notes", [])),
            )
        room._iss_counter = len(obj.get("issuances", []))
        for a in obj.get("anomalies", []):
            room._anomalies[a["slip_id"]] = AnomalyReturn(
                slip_id=a["slip_id"],
                cabinet=a["cabinet"],
                measure=a["measure"],
                lo=a["lo"],
                hi=a["hi"],
                stage=a.get("stage", "received"),
                implicated=tuple(a.get("implicated", [])),
                left_pair_env=tuple(a.get("left_pair_env", [])),
                suspected_unreturned=tuple(a.get("suspected_unreturned", [])),
                notice=a.get("notice", ""),
            )
        room._permit_counter = sum(
            1 for o in room._orders.values()
            for h in o.history if h.get("event") == "permit"
        )
        room._slip_counter = len(obj.get("anomalies", []))
        for r in obj.get("recipients", []):
            room.add_recipient(Recipient(r["name"], tuple(r["measures"])))
        for name, holder in obj.get("stations", {}).items():
            room._stations[name] = holder
        return room


def calibration_from_boundary(boundary: Mapping) -> Calibration:
    """Rebuild a :class:`Calibration` from a recorded boundary snapshot."""
    return Calibration(
        cert_id=boundary["cert_id"],
        kind=boundary["kind"],
        measures=tuple(boundary["measures"]),
        lo=boundary["lo"],
        hi=boundary["hi"],
        valid_from=boundary["valid_from"],
        valid_to=boundary["valid_to"],
    )
