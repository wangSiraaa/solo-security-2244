"""Tests for the reviewer/worker session and persistence round-trip."""

import json

from privacy_desk.model import WeekConfig
from privacy_desk.session import Session


def build():
    cfg = WeekConfig(
        week_id="W1",
        households=("甲", "乙", "丙"),
        groups={"北翼": ("甲", "乙"), "整层": ("甲", "乙", "丙")},
        protected=("甲", "乙", "丙"),
    )
    return Session.from_raw(cfg, {"甲": 1, "乙": 0, "丙": 0})


def test_reviewer_imports_mailed_then_publisher_downgrades():
    s = build()
    s.import_mailed_exact(group="整层", value=1)
    out = s.publish(group="北翼", requester="租户")
    assert not out.got_exact
    assert s.derived() == {}


def test_worker_can_only_book_exact():
    s = build()
    # a safe exact on 北翼 can book
    exact_out = s.publish(group="北翼", requester="租户")
    assert exact_out.got_exact
    bk_ok = s.book(receipt_id=exact_out.receipt_id, requester="租户", slot="入户时段",
                   all_slots=["入户时段"])
    assert bk_ok.booked
    # a reference range on 整层 (requested as reference) cannot book
    range_out = s.publish(group="整层", requester="物业", want_exact=False)
    assert range_out.kind == "range"
    bk_bad = s.book(receipt_id=range_out.receipt_id, requester="物业", slot="入楼检修",
                    all_slots=["入楼检修"])
    assert bk_bad.status == "refused"
    assert s.derived() == {}


def test_slot_occupied_then_reschedule_via_session():
    s = build()
    s.mark_slot_occupied("入户时段-上午")
    out = s.publish(group="北翼", requester="租户")
    bk = s.book(receipt_id=out.receipt_id, requester="租户", slot="入户时段-上午",
                all_slots=["入户时段-上午", "入户时段-下午"])
    assert bk.status == "refused"
    moved = s.desk.reschedule(bk.booking_id, "入户时段-下午")
    assert moved.booked


def test_json_roundtrip_preserves_everything():
    s = build()
    s.import_mailed_exact(group="整层", value=1)
    out = s.publish(group="北翼", requester="租户")
    s.book(receipt_id=out.receipt_id, requester="租户", slot="入户时段",
           all_slots=["入户时段"])
    text = s.to_json()
    restored = Session.from_json(text)
    assert restored.derived() == s.derived()
    assert [r.receipt_id for r in restored.week_receipts()] == \
           [r.receipt_id for r in s.week_receipts()]
    assert len(restored.desk.bookings()) == len(s.desk.bookings())
    # booking counter is restored: a new booking gets a fresh id
    out2 = restored.publish(group="北翼", requester="第二人")
    bk2 = restored.book(receipt_id=out2.receipt_id, requester="第二人", slot="s2")
    assert bk2.booking_id != "BK-001"


def test_report_mentions_derivation_when_leaked():
    s = build()
    s.import_mailed_exact(group="整层", value=1)
    s.import_mailed_exact(group="北翼", value=1)
    rep = s.report()
    assert "DERIVED" in rep and "丙=0" in rep


# ---------------------------------------------------------------------------
# Continuity: the old booking id keeps working after a JSON hand-off.
# ---------------------------------------------------------------------------
def test_old_booking_id_reopens_after_json_handoff():
    s = build()
    s.mark_slot_occupied("入户时段-上午")
    out = s.publish(group="北翼", requester="租户")
    bk = s.book(receipt_id=out.receipt_id, requester="租户",
                slot="入户时段-上午",
                all_slots=["入户时段-上午", "入户时段-下午"])
    assert bk.status == "refused"
    assert bk.alternatives == ("入户时段-下午",)

    restored = Session.from_json(s.to_json())
    # the offered alternative survives the hand-off
    assert restored.desk.slots_available() == ["入户时段-下午"]
    old = restored.lookup_booking(bk.booking_id)
    assert old.status == "refused"
    moved = restored.continue_booking(bk.booking_id, "入户时段-下午")
    assert moved.booked and moved.slot == "入户时段-下午"


def test_settled_booking_lookup_after_json_handoff():
    """A normally-settled (booked) commitment can still be recalled by old id."""
    s = build()
    out = s.publish(group="北翼", requester="租户")
    bk = s.book(receipt_id=out.receipt_id, requester="租户", slot="入户时段",
                all_slots=["入户时段"])
    assert bk.status == "booked"
    restored = Session.from_json(s.to_json())
    old = restored.lookup_booking(bk.booking_id)
    assert old.booked and old.slot == "入户时段"
    assert old.receipt_id == bk.receipt_id


def test_session_toolroom_state_survives_json():
    from privacy_desk.toolroom import (
        Cabinet, Calibration, ClampItem, Recipient, WorkOrder,
    )

    s = build()
    out = s.publish(group="北翼", requester="租户")
    bk = s.book(receipt_id=out.receipt_id, requester="租户", slot="入户时段",
                all_slots=["入户时段"])
    tr = s.toolroom
    tr.add_recipient(Recipient("检定员甲", ("pressure",)))
    tr.add_cabinet(Cabinet("CAB-A",
                           set_calibration=Calibration("CAL-1", "set", ("pressure",),
                                                       0, 20, "2026-01-01", "2026-12-31")))
    tr.add_item(ClampItem("P1", "pressure", 0, 10, "CAB-A"))
    order = WorkOrder("WO1", "pressure", 0, 6, "入户-甲", "2026-12-05", "2026-12-06",
                      booking_id=bk.booking_id, receipt_id=out.receipt_id,
                      task_approved=True, recipient="检定员甲")
    tr.add_order(order)
    tr.grant_permit(order)
    iss = tr.issue(order)

    restored = Session.from_json(s.to_json())
    assert restored.toolroom.item("P1").state == "issued"
    assert len(restored.toolroom._issuances) == 1
    # continue the lifecycle after the hand-off
    restored.toolroom.install(iss.issuance_id)
    restored.toolroom.start_work(iss.issuance_id)
    assert restored.toolroom.item("P1").state == "working"
