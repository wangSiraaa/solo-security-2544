"""Tests for the cross-station shift hand-over service.

These encode the review checklist for turning the station ledger into a
hand-over service:

* intake builds *bounded* work evidence from real fulfilments and keeps later
  stock withdrawals as separate stock-only events;
* the hand-over entrance enforces concurrent posts, assist permissions and
  open-case capacity;
* private question stems and answer pages are redacted without moving a
  same-scope hand-over item;
* a positive hand-over must really continue, and changes to either the
  delivered facts or the receiver's material region change that result;
* the late shift's two terminals (one bundle-capable, one online-only) both
  land the same guaranteed order via push or pull, with measured lookup
  reach and terminal burden, including slow/old-station/offline/return cases.
"""

import os
import unittest

import hintdesk as H
from conftest import EXAMPLES


def load(name):
    return H.Library.from_file(os.path.join(EXAMPLES, name))


def office_station(lib, withheld=()):
    return H.Station(H.OfficeRouteAdapter(H.InnerOffice(lib, withheld=withheld)))


Terminal = H.Terminal


def drive(station, ticket, wordings):
    receipt = station.open(ticket)
    steps = []
    for w in wordings:
        receipt, step, _ = station.ask(receipt, w)
        steps.append(step)
    return receipt, steps


def record_run(ledger, *, shift, receipt, steps):
    for step in steps:
        ledger.record(shift=shift, ticket=receipt.ticket, step=step)


class IntakeEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.lib = load("chain5.json")
        self.station = office_station(self.lib)
        self.ledger = H.ShiftLedger("desk-1")

    def test_fulfilment_becomes_bounded_evidence(self):
        receipt, steps = drive(self.station, "T-1", ["Q1"])
        record_run(self.ledger, shift="day",
                   receipt=receipt, steps=steps)
        ev = self.ledger.fulfilled_request("T-1", "Q1")
        self.assertIsNotNone(ev)
        self.assertEqual(ev.contents, {H.content_of(self.lib, "p_cde")})
        # bounded: another ticket sees none of T-1's redeemed contents
        self.assertEqual(self.ledger.redeemed("T-2"), frozenset())
        self.assertEqual(self.ledger.redeemed("T-1"), ev.contents)

    def test_withdrawal_is_a_separate_stock_only_event(self):
        receipt, steps = drive(self.station, "T-1", ["Q1"])
        record_run(self.ledger, shift="day",
                   receipt=receipt, steps=steps)
        cde = H.content_of(self.lib, "p_cde")
        self.ledger.withdraw(shift="evening", content=cde,
                             note="sheet pulled")
        # the fulfilled request is still evidenced exactly as delivered
        ev = self.ledger.fulfilled_request("T-1", "Q1")
        self.assertIsNotNone(ev)
        self.assertIn(cde, ev.contents)
        # but current stock now reports the recall
        self.assertEqual(self.ledger.withdrawn_now(), frozenset({cde}))
        later = self.ledger.later_withdrawals("T-1")
        self.assertEqual([c.content for c in later], [cde])

    def test_non_delivery_is_not_evidence(self):
        # a refused/withdrawn step must not masquerade as fulfilled work
        lib = load("chain5.json")
        contents = {H.content_of(lib, pid)
                    for pid in ("p_a", "p_b", "p_cde")}
        office = H.InnerOffice(lib, withheld=contents)
        receipt = office_station(lib).open("T-x")
        step = office.serve(receipt, "Q1")
        self.assertFalse(step.delivered_flag)
        before = len(self.ledger.evidence())
        self.assertIsNone(
            self.ledger.record(shift="day",
                               ticket=receipt.ticket, step=step))
        self.assertEqual(len(self.ledger.evidence()), before)


class HistoricalReplayTests(unittest.TestCase):
    def test_withdrawal_does_not_erase_past_delivery(self):
        lib = load("chain5.json")
        day = office_station(lib)
        receipt, _ = drive(day, "T-1", ["Q1"])
        cde = H.content_of(lib, "p_cde")
        # next shift finds the sheet already off the shelf
        evidence = H.Verifier(lib, material={cde}).replay(receipt)
        self.assertEqual(len(evidence.survivors), 3)
        # and the evening office still honours the continuation
        evening = office_station(lib, withheld={cde})
        cont, step, _ = evening.ask(receipt, "Q2")
        self.assertTrue(step.delivered_flag)
        self.assertEqual(step.content, H.content_of(lib, "p_de"))
        # strict current-ledger view still flags that the old page is gone
        strict = H.Verifier(lib, material={cde}).replay(
            receipt, include_delivered=False)
        self.assertEqual(strict.count, 0)

    def test_redeemed_scope_is_per_ticket(self):
        # recalling a page one ticket earned must not restore it for a stranger
        lib = load("chain5.json")
        day = office_station(lib)
        r1, _ = drive(day, "T-1", ["Q1"])
        cde = H.content_of(lib, "p_cde")
        evening_office = H.InnerOffice(lib, withheld={cde})
        # T-1's own history is honoured...
        hist = evening_office.history_engine(r1)
        self.assertNotIn(cde, hist.material())
        # ...while the office's current ledger (governing everyone else) keeps it
        self.assertIn(cde, evening_office.material())
        self.assertEqual(evening_office.redeemed_of(r1), frozenset({cde}))


class RosterEntranceTests(unittest.TestCase):
    def _roster(self):
        roster = H.Roster()
        roster.add_post(H.Post("night-A", frozenset({"night"}),
                               frozenset({"desk-1"}), capacity=1))
        roster.add_post(H.Post("night-B", frozenset({"night"}),
                               frozenset({"desk-2"}), capacity=1))
        roster.clock_on("night", "night-A")
        roster.clock_on("night", "night-B")
        return roster

    def test_concurrent_posts_and_assist_permissions(self):
        roster = self._roster()
        self.assertEqual(roster.on_duty("night"), {"night-A", "night-B"})
        self.assertTrue(roster.can_assist("night-A", "desk-1"))
        self.assertFalse(roster.can_assist("night-B", "desk-1"))

    def test_capacity_blocks_a_second_open_case(self):
        roster = self._roster()
        roster.reserve("night-A")
        self.assertFalse(roster.has_capacity("night-A"))
        with self.assertRaises(H.HandoverError):
            roster.reserve("night-A")
        roster.release("night-A")
        self.assertTrue(roster.has_capacity("night-A"))

    def test_package_requires_permission(self):
        lib = load("chain5.json")
        station = office_station(lib)
        ledger = H.ShiftLedger("desk-1")
        receipt, steps = drive(station, "T-1", ["Q1"])
        record_run(ledger, shift="day",
                   receipt=receipt, steps=steps)
        svc = H.HandoverService(self._roster())
        # night-B is not permitted to assist desk-1
        with self.assertRaises(H.HandoverError):
            svc.build_package(shift="night", ledger=ledger,
                              target_post="night-B", tickets=["T-1"],
                              open_tickets=["T-1"])


class RedactionTests(unittest.TestCase):
    def test_private_stem_and_page_replaced_but_scope_unchanged(self):
        lib = load("chain5.json")
        station = office_station(lib)
        ledger = H.ShiftLedger("desk-1")
        receipt, steps = drive(station, "T-1", ["Q1"])
        record_run(ledger, shift="day",
                   receipt=receipt, steps=steps)
        roster = H.Roster()
        roster.add_post(H.Post("night-A", frozenset({"night"}),
                               frozenset({"desk-1"}), capacity=2))
        roster.clock_on("night", "night-A")
        svc = H.HandoverService(roster)
        pkg = svc.build_package(shift="night", ledger=ledger,
                                target_post="night-A", tickets=["T-1"],
                                open_tickets=["T-1"],
                                receipts={"T-1": receipt})
        item = pkg.items[0]
        cde = H.content_of(lib, "p_cde")
        visible = H.redacted_view(item, private_stems=["Q1"],
                                  private_pages=[cde])
        self.assertEqual(visible["wording"], H.PRIVATE_STEM)
        self.assertEqual(visible["delivered"][0]["text"], H.PRIVATE_PAGE)
        # content digest, status and scope survive the redaction
        self.assertEqual(visible["delivered"][0]["content"], cde)
        self.assertEqual(visible["scope"], [cde])
        # same-scope item is identical before/after invisible-content changes
        again = H.redacted_view(
            item, private_stems=["Q1"], private_pages=[cde])
        self.assertEqual(visible, again)
        self.assertEqual(visible["sign"], item.sign)

    def test_snapshot_is_scoped_to_the_post(self):
        lib = load("chain5.json")
        ledger = H.ShiftLedger("desk-1")
        st1 = office_station(lib)
        r1, s1 = drive(st1, "T-1", ["Q1"])
        record_run(ledger, shift="day",
                   receipt=r1, steps=s1)
        roster = H.Roster()
        roster.add_post(H.Post("night-A", frozenset({"night"}),
                               frozenset({"desk-1"}), capacity=2))
        roster.add_post(H.Post("night-B", frozenset({"night"}),
                               frozenset({"desk-1"}), capacity=2))
        roster.clock_on("night", "night-A")
        roster.clock_on("night", "night-B")
        svc = H.HandoverService(roster)
        pkg = svc.build_package(shift="night", ledger=ledger,
                                target_post="night-A", tickets=["T-1"])
        self.assertEqual(len(svc.snapshot_for("night-A", [pkg])), 1)
        self.assertEqual(svc.snapshot_for("night-B", [pkg]), [])
        # the service retains packages, so a worker can pull their own snapshot
        self.assertEqual(len(svc.my_snapshot("night-A")), 1)
        self.assertEqual(svc.my_snapshot("night-B"), [])


class ContinuationSensitivityTests(unittest.TestCase):
    def _open_case(self):
        lib = load("chain5.json")
        station = office_station(lib)
        ledger = H.ShiftLedger("desk-1")
        receipt, steps = drive(station, "T-1", ["Q1"])   # one pickup, one open
        record_run(ledger, shift="day",
                   receipt=receipt, steps=steps)
        return lib, ledger, receipt

    def _roster(self):
        roster = H.Roster()
        roster.add_post(H.Post("night-A", frozenset({"night"}),
                               frozenset({"desk-1"}), capacity=2))
        roster.clock_on("night", "night-A")
        return roster

    def test_positive_handover_really_continues(self):
        lib, ledger, receipt = self._open_case()
        svc = H.HandoverService(self._roster())
        pkg = svc.build_package(shift="night", ledger=ledger,
                                target_post="night-A", tickets=["T-1"],
                                open_tickets=["T-1"],
                                receipts={"T-1": receipt})
        office = H.InnerOffice(lib, withheld=ledger.withdrawn_now())
        self.assertTrue(svc.can_continue("T-1", ledger=ledger, office=office))
        # and the new shift really draws the second pickup from the normal entry
        new_station = H.Station(H.OfficeRouteAdapter(office))
        _, step, _ = new_station.ask(new_station.receive(receipt), "Q2")
        self.assertTrue(step.delivered_flag)

    def test_changing_only_delivered_facts_changes_result(self):
        lib, ledger, receipt = self._open_case()
        svc = H.HandoverService(self._roster())
        svc.build_package(shift="night", ledger=ledger, target_post="night-A",
                          tickets=["T-1"], open_tickets=["T-1"],
                          receipts={"T-1": receipt})
        office = H.InnerOffice(lib, withheld=ledger.withdrawn_now())
        self.assertTrue(svc.can_continue("T-1", ledger=ledger, office=office))
        # erase the evidence (past delivery no longer redeemable): must flip
        gutted = H.ShiftLedger("desk-1")
        self.assertFalse(svc.can_continue("T-1", ledger=gutted,
                                          office=office))

    def test_changing_only_receiver_material_region_changes_result(self):
        lib, ledger, receipt = self._open_case()
        svc = H.HandoverService(self._roster())
        svc.build_package(shift="night", ledger=ledger, target_post="night-A",
                          tickets=["T-1"], open_tickets=["T-1"],
                          receipts={"T-1": receipt})
        office = H.InnerOffice(lib, withheld=ledger.withdrawn_now())
        self.assertTrue(svc.can_continue("T-1", ledger=ledger, office=office))
        # withdraw every page the still-open Q2 could draw: no live request left
        q2_pages = {H.content_of(lib, pid)
                    for pid in ("p_a", "p_b", "p_c", "p_de")}
        blocked = H.InnerOffice(lib, withheld=q2_pages)
        self.assertFalse(svc.can_continue("T-1", ledger=ledger,
                                          office=blocked))


class TwoTerminalStrategyTests(unittest.TestCase):
    """One guaranteed order, two strategies and the late-shift topology."""

    def _scene(self):
        lib = load("chain5.json")
        day = office_station(lib)
        ledger = H.ShiftLedger("desk-1")
        # both ticket holders already got their first legal hint on day shift
        r1, s1 = drive(day, "T-1", ["Q1"])
        r2, s2 = drive(day, "T-2", ["Q1"])
        record_run(ledger, shift="day", receipt=r1, steps=s1)
        record_run(ledger, shift="day", receipt=r2, steps=s2)
        # shift change and the page pull collide; recall lands after both hints
        cde = H.content_of(lib, "p_cde")
        ledger.withdraw(shift="night", content=cde)
        roster = H.Roster()
        roster.add_post(H.Post("night-A", frozenset({"night"}),
                               frozenset({"desk-1"}), capacity=4))
        roster.clock_on("night", "night-A")
        bundle_term = Terminal("bundle-terminal", bundle_capable=True,
                               online=False)
        lookup_term = Terminal("lookup-terminal", bundle_capable=False,
                               online=True)
        return lib, ledger, r1, r2, cde, roster, bundle_term, lookup_term

    def test_push_and_pull_complete_the_same_order(self):
        lib, ledger, r1, r2, cde, roster, bundle_term, lookup_term = self._scene()
        svc = H.HandoverService(roster)

        # strategy 1: transfer a short, permission-scoped package up front
        pkg = svc.build_package(shift="night", ledger=ledger,
                                target_post="night-A",
                                tickets=["T-1", "T-2"],
                                open_tickets=["T-1", "T-2"],
                                receipts={"T-1": r1, "T-2": r2})
        bundle_term.accept_bundle(pkg)
        self.assertEqual(svc.placement("T-1"), H.PUSHED)

        # strategy 2: query the old station for the needed fact on arrival
        ev = svc.fact_for(post_name="night-A", ledger=ledger,
                          ticket="T-1", wording="Q1",
                          terminal=lookup_term, receipt=r1)
        self.assertIsNotNone(ev)
        self.assertEqual(svc.placement("T-1"), H.RETAINED)
        self.assertEqual(lookup_term.lookup_count, 1)

        # both strategies let the new shift finish the guaranteed Q2 pickup
        evening = H.InnerOffice(lib, withheld={cde})
        station = H.Station(H.OfficeRouteAdapter(evening))
        for receipt in (r1, r2):
            cont, step, _ = station.ask(station.receive(receipt), "Q2")
            self.assertTrue(step.delivered_flag)
            self.assertEqual(step.content, H.content_of(lib, "p_de"))

    def test_pull_pays_lookup_burden_push_does_not(self):
        lib, ledger, r1, r2, cde, roster, bundle_term, lookup_term = self._scene()
        lookup_term.lookup_latency = 1.5     # the old station answers slowly
        svc = H.HandoverService(roster)

        # pull strategy: one bounded old-station query per arriving case
        for receipt in (r1, r2):
            ev = svc.fact_for(post_name="night-A", ledger=ledger,
                              ticket=receipt.ticket, wording="Q1",
                              terminal=lookup_term, receipt=receipt)
            self.assertIsNotNone(ev)
        pull_burden = lookup_term.burden()
        self.assertEqual(pull_burden["lookups"], 2)
        self.assertEqual(pull_burden["total_wait"], 3.0)

        # push strategy: the bundle is already on the terminal, zero lookups
        pkg = svc.build_package(shift="night", ledger=ledger,
                                target_post="night-A",
                                tickets=["T-1", "T-2"],
                                open_tickets=["T-1", "T-2"],
                                receipts={"T-1": r1, "T-2": r2})
        bundle_term.accept_bundle(pkg)
        self.assertEqual(bundle_term.burden()["lookups"], 0)
        # yet both tickets still complete the same guaranteed order offline
        evening = H.InnerOffice(lib, withheld={cde})
        station = H.Station(H.OfficeRouteAdapter(evening))
        for receipt in (r1, r2):
            _, step, _ = station.ask(station.receive(receipt), "Q2")
            self.assertEqual(step.content, H.content_of(lib, "p_de"))

    def test_bundle_terminal_refuses_raw_lookup_and_vice_versa(self):
        _, ledger, r1, _, _, roster, bundle_term, lookup_term = self._scene()
        svc = H.HandoverService(roster)
        # the bundle terminal is offline: it cannot query the old station
        with self.assertRaises(H.HandoverError):
            bundle_term.lookup(ledger, "T-1", "Q1")
        # the lookup terminal cannot ingest the raw hand-over record
        pkg = svc.build_package(shift="night", ledger=ledger,
                                target_post="night-A", tickets=["T-1"])
        with self.assertRaises(H.HandoverError):
            lookup_term.accept_bundle(pkg)

    def test_offline_lookup_terminal_keeps_bundle_path_open(self):
        lib, ledger, r1, r2, cde, roster, bundle_term, lookup_term = self._scene()
        svc = H.HandoverService(roster)
        # old station answers slowly / the online terminal goes offline
        lookup_term.online = False
        with self.assertRaises(H.HandoverError):
            svc.fact_for(post_name="night-A", ledger=ledger,
                         ticket="T-1", wording="Q1", terminal=lookup_term)
        self.assertEqual(lookup_term.burden()["failures"], 1)
        # the push bundle still lands the case through the normal entrance
        pkg = svc.build_package(shift="night", ledger=ledger,
                                target_post="night-A", tickets=["T-1"],
                                open_tickets=["T-1"], receipts={"T-1": r1})
        bundle_term.accept_bundle(pkg)
        office = H.InnerOffice(lib, withheld={cde})
        self.assertTrue(svc.can_continue("T-1", ledger=ledger, office=office))

    def test_reader_returns_to_origin_ledger_replays_without_lookup(self):
        # a reader returning to the original desk needs no online lookup:
        # its own station ledger holds the bounded evidence
        lib, ledger, r1, _, cde, *_ = self._scene()
        self.assertIsNotNone(ledger.fulfilled_request("T-1", "Q1"))
        evening = H.InnerOffice(lib, withheld={cde})
        station = H.Station(H.OfficeRouteAdapter(evening))
        _, step, _ = station.ask(station.receive(r1), "Q2")
        self.assertTrue(step.delivered_flag)
        self.assertEqual(step.content, H.content_of(lib, "p_de"))


if __name__ == "__main__":
    unittest.main()
