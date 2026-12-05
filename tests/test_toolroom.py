"""Tests for the tool-room / dispatch issuance desk."""

import json

import pytest

from privacy_desk.booking import BookingDesk
from privacy_desk.ledger import Ledger
from privacy_desk.model import Constraint, WeekConfig
from privacy_desk.toolroom import (
    AnomalyReturn,
    Calibration,
    Cabinet,
    ClampItem,
    Recipient,
    ToolRoom,
    ToolRoomError,
    WorkOrder,
)


def _week():
    """A live week with a booked appointment and its exact signed-out receipt."""
    cfg = WeekConfig(
        week_id="W1",
        households=("甲", "乙", "丙"),
        groups={"北翼": ("甲", "乙"), "整层": ("甲", "乙", "丙")},
        protected=("甲", "乙", "丙"),
    )
    led = Ledger()
    receipt = led.record(
        week="W1", group="北翼", constraint=Constraint.exact(("甲", "乙"), 1),
        origin="published",
    )
    desk = BookingDesk(led, cfg)
    bk = desk.book(receipt_id=receipt.receipt_id, requester="甲",
                   slot="入户时段-上午", week="W1", all_slots={"入户时段-上午"})
    return cfg, led, desk, receipt, bk


def _fixture(policy="component"):
    cfg, led, desk, receipt, bk = _week()
    room = ToolRoom(desk, led, policy=policy, now="2026-12-05")
    room.add_cabinet(
        Cabinet(
            "CAB-A",
            set_calibration=Calibration(
                "CAL-SET-1", "set", ("pressure", "depth"),
                0, 50, "2026-01-01", "2026-12-31",
            ),
        )
    )
    room.add_item(ClampItem("P1", "pressure", 0, 10, "CAB-A", paired_with="D1"))
    room.add_item(
        ClampItem(
            "D1", "depth", 0, 50, "CAB-A", paired_with="P1",
            item_calibration=Calibration(
                "CAL-D1", "item", ("depth",), 0, 50,
                "2026-01-01", "2026-12-31",
            ),
        )
    )
    room.add_recipient(Recipient("检定员甲", ("pressure", "depth")))
    return cfg, led, desk, receipt, bk, room


def _order(room, bk, receipt, *, oid="WO", measure="pressure", lo=0, hi=6,
           approved=True, recipient="检定员甲", start="2026-12-05",
           end="2026-12-06", site="入户-甲"):
    o = WorkOrder(
        oid, measure, lo, hi, site, start, end,
        booking_id=bk.booking_id, receipt_id=receipt.receipt_id,
        task_approved=approved, recipient=recipient,
    )
    room.add_order(o)
    return o


# ---------------------------------------------------------------------------
# allowance basis: real appointment + approved task + exact receipt
# ---------------------------------------------------------------------------
def test_allowance_requires_all_three():
    cfg, led, desk, receipt, bk, room = _fixture()
    good = _order(room, bk, receipt)
    assert room.allowance_basis(good).ok is True

    bad = _order(room, bk, receipt, oid="WO2", approved=False)
    assert room.allowance_basis(bad).ok is False
    assert any("not approved" in r for r in room.allowance_basis(bad).reasons)


def test_allowance_rejects_non_exact_receipt():
    cfg, led, desk, receipt, bk, room = _fixture()
    rng = led.record(week="W1", group="整层",
                     constraint=Constraint.range(("甲", "乙", "丙"), 1, 2),
                     origin="published")
    o = _order(room, bk, rng, oid="WO-R")
    basis = room.allowance_basis(o)
    assert not basis.ok and any("not an exact" in r for r in basis.reasons)


def test_allowance_rejects_unknown_booking():
    cfg, led, desk, receipt, bk, room = _fixture()
    o = _order(room, bk, receipt, oid="WO-U")
    o.booking_id = "BK-999"
    assert not room.allowance_basis(o).ok


def test_allowance_rejects_unrostered_recipient():
    cfg, led, desk, receipt, bk, room = _fixture()
    o = _order(room, bk, receipt, oid="WO-NR", recipient="无此人")
    assert not room.allowance_basis(o).ok
    o2 = _order(room, bk, receipt, oid="WO-None", recipient="")
    assert any("no named recipient" in r for r in room.allowance_basis(o2).reasons)


def test_issue_needs_permit():
    cfg, led, desk, receipt, bk, room = _fixture()
    o = _order(room, bk, receipt)
    with pytest.raises(ToolRoomError):
        room.issue(o)
    room.grant_permit(o)
    assert room.issue(o).item_id == "P1"


def test_expired_window_cannot_draw():
    cfg, led, desk, receipt, bk, room = _fixture()
    o = _order(room, bk, receipt, start="2026-11-01", end="2026-11-02")
    room.grant_permit(o)
    with pytest.raises(ToolRoomError):
        room.issue(o)


# ---------------------------------------------------------------------------
# component policy: single-clamp lifecycle and trace
# ---------------------------------------------------------------------------
def test_component_cycle_traces_and_recloses():
    cfg, led, desk, receipt, bk, room = _fixture("component")
    o = _order(room, bk, receipt)
    room.grant_permit(o)
    iss = room.issue(o)
    assert iss.item_id == "P1" and iss.cabinet == "CAB-A"
    assert room.cabinet("CAB-A").split is True

    room.install(iss.issuance_id)
    assert room.item("P1").state == "installed"
    room.start_work(iss.issuance_id)
    assert room.item("P1").state == "working"
    room.return_item(iss.issuance_id)
    room.reverify(iss.issuance_id)
    assert room.item("P1").state == "in_store"
    assert room.cabinet("CAB-A").intact is True

    tr = room.trace(o.order_id)
    rec = tr["issuances"][0]
    assert rec["status"] == "reverified"
    assert rec["installed_at"] and rec["started_at"] and rec["returned_at"]
    assert rec["reverified_at"]


def test_component_second_item_gated_by_own_calibration():
    cfg, led, desk, receipt, bk, room = _fixture("component")
    o = _order(room, bk, receipt, oid="WO-P")
    room.grant_permit(o)
    room.issue(o)  # takes P1, breaks the set
    # D1 has its own single-item calibration, so a second depth order may draw
    o2 = _order(room, bk, receipt, oid="WO-D", measure="depth", lo=0, hi=40, site="入户-乙")
    room.grant_permit(o2)
    iss2 = room.issue(o2)
    assert iss2.item_id == "D1"
    # a pressure-only P2 with no own calibration would be refused while split
    room.add_item(ClampItem("P2", "pressure", 0, 10, "CAB-A"))
    o3 = _order(room, bk, receipt, oid="WO-P2", measure="pressure", lo=0, hi=6)
    room.grant_permit(o3)
    with pytest.raises(ToolRoomError):
        room.issue(o3)


def test_install_refuses_uncalibrated_substitution():
    cfg, led, desk, receipt, bk, room = _fixture("component")
    o = _order(room, bk, receipt)
    room.grant_permit(o)
    iss = room.issue(o)
    room.add_item(ClampItem("P_NEW", "pressure", 0, 10, "CAB-B", appearance_ok=True))
    with pytest.raises(ToolRoomError):
        room.install(iss.issuance_id, item_id="P_NEW")
    # the permit is retained but nothing was installed / started
    assert iss.installed_at is None and iss.started_at is None
    with pytest.raises(ToolRoomError):
        room.start_work(iss.issuance_id)


def test_install_accepts_calibrated_substitution():
    cfg, led, desk, receipt, bk, room = _fixture("component")
    o = _order(room, bk, receipt)
    room.grant_permit(o)
    iss = room.issue(o)
    room.add_item(
        ClampItem("P_OK", "pressure", 0, 12, "CAB-B",
                 item_calibration=Calibration("CAL-POK", "item", ("pressure",),
                                              0, 15, "2026-06-01", "2027-06-01"))
    )
    rec = room.install(iss.issuance_id, item_id="P_OK")
    assert rec.item_id == "P_OK" and rec.installed_at is not None
    room.start_work(iss.issuance_id)
    assert rec.started is True


def test_boundary_recalled_after_calibration_lapses():
    cfg, led, desk, receipt, bk, room = _fixture("component")
    o = _order(room, bk, receipt)
    room.grant_permit(o)
    iss = room.issue(o)
    room.set_now("2027-06-01")  # CAL-SET-1 expired at 2026-12-31
    boundary = room.recall_calibration_boundary(iss.issuance_id)
    assert boundary["cert_id"] == "CAL-SET-1"
    assert boundary["valid_to"] == "2026-12-31"  # frozen, not today's view


# ---------------------------------------------------------------------------
# full-set policy
# ---------------------------------------------------------------------------
def test_fullset_deploys_whole_set_and_recloses_on_return():
    cfg, led, desk, receipt, bk, room = _fixture("fullset")
    o = _order(room, bk, receipt)
    room.grant_permit(o)
    iss = room.issue(o)
    deployed = sorted(r.item_id for r in room._issuances.values())
    assert deployed == ["D1", "P1"]
    assert room.next_step("CAB-A")["can_issue_next"] is False

    room.install(iss.issuance_id)
    room.start_work(iss.issuance_id)
    assert room.item("P1").state == "working"
    assert room.item("D1").state == "working"
    room.return_item(iss.issuance_id)
    room.reverify(iss.issuance_id)
    assert room.item("P1").state == "in_store"
    assert room.item("D1").state == "in_store"
    assert room.next_step("CAB-A")["can_reclose_set"] is True


def test_fullset_refuses_when_a_member_is_out():
    cfg, led, desk, receipt, bk, room = _fixture("fullset")
    # component-style draw first using a separate desk to leave one out? simpler:
    room._items["P1"].state = "issued"  # simulate P1 already out
    o = _order(room, bk, receipt)
    room.grant_permit(o)
    with pytest.raises(ToolRoomError):
        room.issue(o)


# ---------------------------------------------------------------------------
# reroute / station / anomaly
# ---------------------------------------------------------------------------
def test_reroute_changes_slip_window_and_keeps_permit():
    cfg, led, desk, receipt, bk, room = _fixture()
    o = _order(room, bk, receipt)
    room.grant_permit(o)
    before = dict(o.slip())
    room.reroute(o, new_site="入户-乙",
                 window_start="2026-12-04", window_end="2026-12-09")
    after = dict(o.slip())
    assert before["window_start"] != after["window_start"]
    assert after["site"] == "入户-乙"
    # permit retained: we can still draw at the new site
    iss = room.issue(o)
    assert room.item(iss.item_id).location == "入户-乙"


def test_switch_to_empty_station_only():
    cfg, led, desk, receipt, bk, room = _fixture()
    room.add_station("台1")
    room.add_station("台2")
    o = _order(room, bk, receipt, oid="WO-S")
    room.switch_to_empty_station(o, "台1")
    o2 = _order(room, bk, receipt, oid="WO-T")
    with pytest.raises(ToolRoomError):
        room.switch_to_empty_station(o2, "台1")


def test_anomaly_escalates_and_requires_onsite_before_confirmation():
    cfg, led, desk, receipt, bk, room = _fixture()
    o = _order(room, bk, receipt)
    room.grant_permit(o)
    room.issue(o)
    slip = room.receive_set_anomaly("CAB-A", measure="pressure", lo=0, hi=10)
    assert slip.suspected_unreturned == ("P1",)
    assert slip.implicated == ()  # starts with just the one range

    # calibrator cannot confirm before the on-site re-check arrives
    with pytest.raises(ToolRoomError):
        room.calibrator_confirm(slip.slip_id, ["P1"])

    room.onsite_recheck(slip.slip_id, implied_items=["P1"])
    room.escalate_anomaly(slip.slip_id, ["D1"])  # one range -> a group of items
    assert set(slip.implicated) == {"P1", "D1"}
    room.calibrator_confirm(slip.slip_id, left_pair_env=["P1"])
    assert room.cabinet("CAB-A").recalibration_required is True
    assert room.next_step("CAB-A")["can_issue_next"] is False


# ---------------------------------------------------------------------------
# brand-new item, chosen by range + appearance (no fixed cabinet id)
# ---------------------------------------------------------------------------
def test_new_item_selected_by_range_and_appearance():
    cfg, led, desk, receipt, bk, room = _fixture()
    room.add_item(
        ClampItem("P_NEW", "pressure", 0, 12, "CAB-B", appearance_ok=True,
                 item_calibration=Calibration("CAL-PNEW", "item", ("pressure",),
                                              0, 15, "2026-06-01", "2027-06-01"))
    )
    room.add_item(
        ClampItem("P_DIRTY", "pressure", 0, 12, "CAB-C", appearance_ok=False,
                 item_calibration=Calibration("CAL-DIRTY", "item", ("pressure",),
                                              0, 15, "2026-06-01", "2027-06-01"))
    )
    o = _order(room, bk, receipt, oid="WO-NEW", lo=7, hi=11, site="站-新")
    room.grant_permit(o)
    iss = room.issue(o)
    assert iss.item_id == "P_NEW" and iss.cabinet == "CAB-B"
    assert iss.item_id != "P_DIRTY"


def test_no_fitting_item_refused():
    cfg, led, desk, receipt, bk, room = _fixture()
    o = _order(room, bk, receipt, oid="WO-BIG", lo=100, hi=200)
    room.grant_permit(o)
    with pytest.raises(ToolRoomError):
        room.issue(o)


# ---------------------------------------------------------------------------
# serialisation round-trip
# ---------------------------------------------------------------------------
def test_toolroom_json_roundtrip_preserves_state():
    cfg, led, desk, receipt, bk, room = _fixture()
    o = _order(room, bk, receipt)
    room.grant_permit(o)
    iss = room.issue(o)
    blob = json.dumps(room.to_dict(), ensure_ascii=False)
    restored = ToolRoom.from_dict(desk, led, json.loads(blob))
    assert restored.item("P1").state == "issued"
    assert restored.policy == room.policy
    assert restored.recall_calibration_boundary(iss.issuance_id)["cert_id"] == "CAL-SET-1"
    # continue the lifecycle after the hand-off
    restored.install(iss.issuance_id)
    restored.start_work(iss.issuance_id)
    assert restored.item("P1").state == "working"
