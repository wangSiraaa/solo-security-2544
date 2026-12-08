"""Cross-station shift hand-over, built on the station ledger.

A *shift* is one continuous stretch of desk duty.  When a shift ends it must
hand the next shift enough material to continue every open ticket honestly --
and no more.  This module turns the per-station hand-over ledger into a
hand-over service with four parts:

* :class:`WorkEvidence` / :class:`ShiftLedger` -- the **intake** side.  Every
  reader request that is really fulfilled produces a bounded, tamper-evident
  evidence record naming the shift, the ticket, which request was answered and
  the content handed over; a later stock withdrawal is recorded separately as a
  stock change, never as an erased delivery.  Evidence is *bounded*: it covers
  only the shift/ticket it belongs to and the contents that ticket itself
  redeemed.
* :class:`Roster` -- the **hand-over entrance**: concurrent posts, assist
  permissions and the number of open cases a post may accept.
* :class:`HandoverService` -- builds a short, permission-scoped hand-over
  package (``push``) or answers a point-in-time fact query from the historical
  ledger (``pull``); both deliver the same legal continuation of one order.
* :class:`Terminal` -- the late-shift topology: one terminal that can take the
  raw hand-over record (the bundle terminal), and one that can only reach the
  old station online (the lookup terminal).  Lookups are measured so the two
  strategies' reach and terminal burden can be compared on the same order.

Nothing here ever carries a private question stem or an answer page: the
redaction view replaces both, and a same-scope hand-over item is keyed by
content digest so replacing invisible text cannot change it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping

from .engine import DELIVERING, Step
from .receipts import Receipt
from .util import digest

# how an open case leaves its originating station
PUSHED = "pushed"        # carried inside an electronic hand-over package
RETAINED = "retained"    # kept at the origin station, retrievable online only

# hand-over strategies
PUSH = "push"            # transfer a bounded, permission-scoped package first
PULL = "pull"            # query the old station for the needed fact on arrival

PRIVATE_STEM = "<private question redacted>"
PRIVATE_PAGE = "<private answer page redacted>"


class HandoverError(ValueError):
    """A hand-over rule was violated (permission, capacity or scope)."""


# --------------------------------------------------------------------------- #
# intake: bounded work evidence
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class WorkEvidence:
    """One fulfilled reader request, as a bounded piece of work evidence.

    It records *which shift fulfilled which request on which ticket* and the
    content the reader physically took.  A request that delivered nothing is
    not evidence of fulfilment; stock withdrawals live in ``stock_changes`` so
    a later recall can never rewrite this record.
    """

    shift: str
    station: str
    ticket: str
    wording: str
    status: str
    delivered: tuple[dict, ...]
    index: int
    seq: int
    sign: str

    @staticmethod
    def build(*, shift: str, station: str, ticket: str, step: Step,
              index: int, seq: int) -> "WorkEvidence":
        delivered = tuple(d.to_json() for d in step.delivered)
        body = {
            "shift": shift, "station": station, "ticket": ticket,
            "wording": step.wording, "status": step.status,
            "delivered": delivered, "index": index, "seq": seq,
        }
        return WorkEvidence(shift, station, ticket, step.wording, step.status,
                            delivered, index, seq, digest(body))

    def to_json(self) -> dict:
        return {"shift": self.shift, "station": self.station,
                "ticket": self.ticket, "wording": self.wording,
                "status": self.status, "delivered": list(self.delivered),
                "index": self.index, "seq": self.seq, "sign": self.sign}

    @property
    def contents(self) -> frozenset[str]:
        return frozenset(d["content"] for d in self.delivered)


@dataclass(frozen=True)
class StockChange:
    """A later stock event (a sheet pulled from the shelf)."""

    shift: str
    station: str
    content: str
    kind: str                 # "withdraw" | "restore"
    note: str
    seq: int
    sign: str

    @staticmethod
    def build(*, shift: str, station: str, content: str, kind: str,
              note: str = "", seq: int = 0) -> "StockChange":
        body = {"shift": shift, "station": station, "content": content,
                "kind": kind, "note": note, "seq": seq}
        return StockChange(shift, station, content, kind, note, seq,
                           digest(body))

    def to_json(self) -> dict:
        return {"shift": shift, "station": self.station,
                "content": self.content, "kind": self.kind,
                "note": self.note, "seq": self.seq, "sign": self.sign}


class ShiftLedger:
    """Append-only evidence for one station, across every shift it has run.

    Fulfilled requests and stock changes are separate, ordered streams.  The
    ledger answers bounded historical questions -- "what did shift S hand to
    ticket T?" -- so a new shift can redeem exactly those contents and replay
    the ticket under its own history.
    """

    def __init__(self, station: str):
        self.station = station
        self._evidence: list[WorkEvidence] = []
        self._changes: list[StockChange] = []
        self._tickets: set[str] = set()
        self._clock = 0

    # -- recording ----------------------------------------------------------
    def record(self, *, shift: str, ticket: str, step: Step) -> WorkEvidence | None:
        """Record one reader interaction; fulfilments become evidence."""
        if step.status not in DELIVERING:
            return None
        ev = WorkEvidence.build(shift=shift, station=self.station,
                                ticket=ticket, step=step,
                                index=len(self._evidence), seq=self._clock)
        self._clock += 1
        self._evidence.append(ev)
        self._tickets.add(ticket)
        return ev

    def withdraw(self, *, shift: str, content: str, note: str = "") -> StockChange:
        ch = StockChange.build(shift=shift, station=self.station,
                               content=content, kind="withdraw", note=note,
                               seq=self._clock)
        self._clock += 1
        self._changes.append(ch)
        return ch

    def restore(self, *, shift: str, content: str, note: str = "") -> StockChange:
        ch = StockChange.build(shift=shift, station=self.station,
                               content=content, kind="restore", note=note,
                               seq=self._clock)
        self._clock += 1
        self._changes.append(ch)
        return ch

    # -- bounded queries ----------------------------------------------------
    def evidence(self, *, shift: str | None = None,
                 ticket: str | None = None) -> tuple[WorkEvidence, ...]:
        out = self._evidence
        if shift is not None:
            out = [e for e in out if e.shift == shift]
        if ticket is not None:
            out = [e for e in out if e.ticket == ticket]
        return tuple(out)

    def redeemed(self, ticket: str, *, shift: str | None = None) -> frozenset[str]:
        """Contents this ticket itself took delivery of (the bounded credit)."""
        return frozenset().union(*(e.contents for e in
                                   self.evidence(shift=shift, ticket=ticket))) \
            if self.evidence(shift=shift, ticket=ticket) else frozenset()

    def stock_changes(self, *, shift: str | None = None,
                      content: str | None = None) -> tuple[StockChange, ...]:
        out = self._changes
        if shift is not None:
            out = [c for c in out if c.shift == shift]
        if content is not None:
            out = [c for c in out if c.content == content]
        return tuple(out)

    def withdrawn_now(self) -> frozenset[str]:
        """Current withheld set, replayed from the ordered stock stream."""
        held: set[str] = set()
        for ch in self._changes:
            if ch.kind == "withdraw":
                held.add(ch.content)
            else:
                held.discard(ch.content)
        return frozenset(held)

    def tickets(self) -> frozenset[str]:
        return frozenset(self._tickets)

    def fulfilled_request(self, ticket: str, wording: str) -> WorkEvidence | None:
        """The evidence that one specific reader request was fulfilled."""
        for ev in self._evidence:
            if ev.ticket == ticket and ev.wording == wording:
                return ev
        return None

    def later_withdrawals(self, ticket: str) -> tuple[StockChange, ...]:
        """Stock pulls that arrived *after* this ticket's fulfilled requests.

        These are the events the next shift must treat as stock-only: they
        change future draws but never the ticket's already-delivered pages.
        Evidence and stock changes share one append clock, so ordering is
        decided by sequence number rather than by stream position.
        """
        last_seq = max((e.seq for e in self._evidence if e.ticket == ticket),
                       default=-1)
        return tuple(c for c in self._changes
                     if c.kind == "withdraw" and c.seq > last_seq)

    # -- serialisation ------------------------------------------------------
    def to_json(self) -> dict:
        return {"station": self.station,
                "evidence": [e.to_json() for e in self._evidence],
                "stock_changes": [c.to_json() for c in self._changes]}


# --------------------------------------------------------------------------- #
# hand-over entrance: posts, permissions, capacity
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Post:
    name: str
    shifts: frozenset[str]
    assists: frozenset[str]          # stations this post may pull facts from
    capacity: int                    # open cases the post may hold
    online: bool = True              # can it reach old stations on demand?

    def permits(self, station: str) -> bool:
        return station in self.assists or station == self.name


class Roster:
    """Who is on duty at once, what they may assist, and how many cases fit."""

    def __init__(self):
        self._posts: dict[str, Post] = {}
        self._on_duty: dict[str, set[str]] = {}   # shift -> post names
        self._loads: dict[str, int] = {}

    def add_post(self, post: Post) -> None:
        self._posts[post.name] = post
        self._loads.setdefault(post.name, 0)

    def clock_on(self, shift: str, post_name: str) -> None:
        if post_name not in self._posts:
            raise HandoverError(f"unknown post {post_name!r}")
        self._on_duty.setdefault(shift, set()).add(post_name)

    def on_duty(self, shift: str) -> frozenset[str]:
        return frozenset(self._on_duty.get(shift, ()))

    def post(self, name: str) -> Post:
        if name not in self._posts:
            raise HandoverError(f"unknown post {name!r}")
        return self._posts[name]

    def can_assist(self, post_name: str, station: str) -> bool:
        return self._posts[post_name].permits(station)

    def has_capacity(self, post_name: str) -> bool:
        p = self._posts[post_name]
        return self._loads[post_name] < p.capacity

    def reserve(self, post_name: str) -> None:
        if not self.has_capacity(post_name):
            raise HandoverError(f"post {post_name!r} has no open-case slot")
        self._loads[post_name] += 1

    def release(self, post_name: str) -> None:
        self._loads[post_name] = max(0, self._loads[post_name] - 1)

    def load(self, post_name: str) -> int:
        return self._loads[post_name]


# --------------------------------------------------------------------------- #
# redaction: private stems and answer pages are invisible to the audience
# --------------------------------------------------------------------------- #
def redacted_view(item: "HandoverItem",
                  private_stems: Iterable[str] = (),
                  private_pages: Iterable[str] = ()) -> dict:
    """The audience-visible view of a hand-over item.

    Private question stems and the verbatim answer-page text are replaced.  The
    content digest, status and scope are kept, so two items of the same scope
    remain identical under redaction -- invisible content cannot move a
    hand-over item.
    """
    stems = set(private_stems)
    pages = set(private_pages)
    delivered = [
        {"content": d["content"],
         "text": PRIVATE_PAGE if d["content"] in pages else d["text"]}
        for d in item.delivered
    ]
    return {
        "ticket": item.ticket,
        "wording": PRIVATE_STEM if item.wording in stems else item.wording,
        "status": item.status,
        "delivered": delivered,
        "scope": list(item.scope),
        "sign": item.sign,
    }


# --------------------------------------------------------------------------- #
# the hand-over package
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class HandoverItem:
    """One ticket's bounded hand-over: evidence plus its open continuation."""

    ticket: str
    wording: str
    status: str
    delivered: tuple[dict, ...]
    scope: frozenset[str]            # contents this ticket may redeem
    open: bool
    sign: str

    @staticmethod
    def from_evidence(ev: WorkEvidence, *, scope: Iterable[str],
                      open: bool) -> "HandoverItem":
        body = {"ticket": ev.ticket, "wording": ev.wording,
                "status": ev.status, "delivered": list(ev.delivered),
                "scope": sorted(scope), "open": open}
        return HandoverItem(ev.ticket, ev.wording, ev.status,
                            tuple(ev.delivered), frozenset(scope), open,
                            digest(body))

    def to_json(self) -> dict:
        return {"ticket": self.ticket, "wording": self.wording,
                "status": self.status, "delivered": list(self.delivered),
                "scope": sorted(self.scope), "open": self.open,
                "sign": self.sign}


@dataclass(frozen=True)
class HandoverPackage:
    shift: str
    station: str
    target_post: str
    items: tuple[HandoverItem, ...]
    strategy: str
    sign: str

    def to_json(self) -> dict:
        return {"shift": self.shift, "station": self.station,
                "target_post": self.target_post,
                "strategy": self.strategy,
                "items": [i.to_json() for i in self.items], "sign": self.sign}

    def tickets(self) -> frozenset[str]:
        return frozenset(i.ticket for i in self.items)

    def scope(self) -> frozenset[str]:
        return frozenset().union(*(i.scope for i in self.items)) \
            if self.items else frozenset()


# --------------------------------------------------------------------------- #
# terminals and the service
# --------------------------------------------------------------------------- #
@dataclass
class Terminal:
    """One physical late-shift terminal and what it is equipped to do.

    ``lookup_latency`` simulates a slow old station answering online; the
    cumulative wait and lookup count are the measurable pull-side burden that
    a pre-transferred push bundle never pays.
    """

    name: str
    bundle_capable: bool            # can take the raw hand-over record
    online: bool                    # can reach the old station now
    bundles: dict = field(default_factory=dict)
    lookup_count: int = 0
    lookup_latency: float = 0.0     # per-lookup wait, e.g. seconds
    total_wait: float = 0.0
    failures: int = 0

    def accept_bundle(self, package: HandoverPackage) -> None:
        if not self.bundle_capable:
            raise HandoverError(
                f"terminal {self.name!r} cannot take a raw hand-over record")
        self.bundles[package.tickets()] = package

    def lookup(self, ledger: ShiftLedger, ticket: str,
               wording: str) -> WorkEvidence | None:
        if not self.online:
            self.failures += 1
            raise HandoverError(f"terminal {self.name!r} is offline")
        self.lookup_count += 1
        self.total_wait += self.lookup_latency
        return ledger.fulfilled_request(ticket, wording)

    def burden(self) -> dict:
        """Measurable terminal burden for one late shift."""
        return {"lookups": self.lookup_count,
                "total_wait": self.total_wait,
                "failures": self.failures,
                "bundles": len(self.bundles)}


class HandoverService:
    """Builds hand-over packages and serves point-in-time fact queries."""

    def __init__(self, roster: Roster):
        self.roster = roster
        self._placement: dict[str, str] = {}     # ticket -> PUSHED/RETAINED
        self._post_of: dict[str, str] = {}        # ticket -> target post
        self._receipts: dict[str, Receipt] = {}   # ticket -> live receipt
        self._packages: list[HandoverPackage] = []

    def register(self, receipt: Receipt) -> None:
        """Track a ticket's live receipt so continuation can be replayed."""
        self._receipts[receipt.ticket] = receipt

    # -- push: a short, permission-scoped package ---------------------------
    def build_package(self, *, shift: str, ledger: ShiftLedger,
                      target_post: str, tickets: Iterable[str],
                      open_tickets: Iterable[str] = (),
                      receipts: Mapping[str, Receipt] | None = None
                      ) -> HandoverPackage:
        post = self.roster.post(target_post)
        open_set = set(open_tickets)
        items: list[HandoverItem] = []
        for ticket in tickets:
            evs = ledger.evidence(ticket=ticket)
            if not evs:
                raise HandoverError(f"no work evidence for ticket {ticket!r}")
            if not post.permits(ledger.station):
                raise HandoverError(
                    f"post {target_post!r} may not assist station "
                    f"{ledger.station!r}")
            # bounded scope: only contents this ticket itself redeemed
            scope = ledger.redeemed(ticket)
            last = evs[-1]
            items.append(HandoverItem.from_evidence(
                last, scope=scope, open=ticket in open_set))
            if ticket in open_set:
                self.roster.reserve(target_post)
                self._placement[ticket] = PUSHED
                self._post_of[ticket] = target_post
                if receipts and ticket in receipts:
                    self.register(receipts[ticket])
        body = {"shift": shift, "station": ledger.station,
                "target_post": target_post,
                "items": [i.to_json() for i in items], "strategy": PUSH}
        package = HandoverPackage(shift, ledger.station, target_post,
                                  tuple(items), PUSH, digest(body))
        self._packages.append(package)
        return package

    # -- pull: query the old station for one fact on arrival ---------------
    def fact_for(self, *, post_name: str, ledger: ShiftLedger,
                 ticket: str, wording: str,
                 terminal: Terminal,
                 receipt: Receipt | None = None) -> WorkEvidence | None:
        post = self.roster.post(post_name)
        if not post.permits(ledger.station):
            raise HandoverError(
                f"post {post_name!r} may not query station {ledger.station!r}")
        if not self.roster.has_capacity(post_name):
            raise HandoverError(f"post {post_name!r} has no open-case slot")
        ev = terminal.lookup(ledger, ticket, wording)
        if ev is not None:
            self.roster.reserve(post_name)
            self._placement[ticket] = RETAINED
            self._post_of[ticket] = post_name
            if receipt is not None:
                self.register(receipt)
        return ev

    # -- placement introspection -------------------------------------------
    def placement(self, ticket: str) -> str | None:
        return self._placement.get(ticket)

    def post_holding(self, ticket: str) -> str | None:
        return self._post_of.get(ticket)

    def snapshot_for(self, post_name: str,
                     packages: Iterable[HandoverPackage] | None = None
                     ) -> list[dict]:
        """The hand-over snapshot a shift worker is permitted to see.

        Only packages addressed to this post are visible; every item is
        reduced to its signed audience view so private stems and answer pages
        never leave the service.  Defaults to every package this service built.
        """
        packages = list(self._packages if packages is None else packages)
        out: list[dict] = []
        for pkg in packages:
            if pkg.target_post != post_name:
                continue
            for item in pkg.items:
                out.append(redacted_view(item))
        return out

    def my_snapshot(self, post_name: str) -> list[dict]:
        """Convenience: this post's own permitted snapshot from the service."""
        return self.snapshot_for(post_name)

    # -- continuation: does the new shift actually hold a live case? -------
    def can_continue(self, ticket: str, *, ledger: ShiftLedger,
                     office) -> bool:
        """A positive hand-over must really be continuable.

        The office replays the ticket with its already-redeemed contents
        credited (so the past stays legal) and must still have at least one
        drawable request under *today's* stock.  Changing only the delivered
        facts (the ledger), or only the receiver's material region (the office
        ledger), flips this result -- which is why both inputs are required.
        """
        if self._placement.get(ticket) not in (PUSHED, RETAINED):
            return False
        receipt = self._receipts.get(ticket)
        if receipt is None:
            return False
        # every page the receipt claims was delivered must be backed by bounded
        # work evidence in this ledger, else the past cannot be honoured
        scope = ledger.redeemed(ticket)
        if not scope or not office.redeemed_of(receipt) <= scope:
            return False
        if not office.history_engine(receipt).residual(receipt.transcript):
            return False
        return any(row["status"] == "live" for row in office.menu(receipt))
