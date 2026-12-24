# Generations: old stays old, with a card per object

Status: implemented, 2026-10-30 (`yafllib/object.c`, "OLD STAYS OLD"). It
replaces demotion and dirty-old pages. The thread-local nursery was removed
the same day: a dwell between global cycles took most of what it gave
([local-nursery-prototype.md](local-nursery-prototype.md), status note).

Marking by pages and the headroom rule for majors came later (#134) and are
described under "Marking by pages and pacing". The cards and stamps are
unchanged by them.

## The shape

A page is YOUNG until it promotes, then OLD for good. Old pages leave the
scan/prune rotation, and every mark source skips them, so a MINOR cycle traces
the young pages, the mutable set, and the carded old objects (below). A MAJOR
traces everything and returns every surviving old page to old.

**Promotion** is by volume: an immutable single page that stays stable (no
deaths at any prune) across the promotion volume of allocation. Mutable pages,
multi-page objects and compacted pages never promote.

## The invariant, and the card

> An old object points only at old objects, or within its own page, unless its
> CARD bit is set.

The card is one bit per object start, in the page header beside `objects`
(`page_head.cards`, 64 bytes a page). The object is carded, not a region of it:
YAFL objects are small, and the bit lines up with the bitmaps the collector
already keeps.

Most referents of an immutable object are allocated before it and promote
first, so most old objects need no card. The exceptions:

- a referent that never promotes: a mutable object, or a copy compaction made;
- a referent younger than its page's cohort when the page promotes;
- a late write: a write-once slot filled under a late pin (`object_pin`).

**Promotion cards.** Promotion stamps each object (`VTABLE_OLD_BIT`, below) and
then reads its references; an object holding anything young is carded. The page
promotes either way. Pages with cards go on `carded_pages`, the rest on
`old_pages`.

**A late pin cards.** A late pin into a stamped object sets the object's card,
flags its page (`carded`) and its thread (`old_writes`), all under the pin and
before the store. The thread's next root scan raises the collector's request;
the end of that SCAN_ROOTS moves the flagged pages onto `carded_pages`. Without
the request, nothing walks `old_pages`.

**A fill is a late pin.** `__builtin_pin_set__` (`object_pin_set`, yafl.h) pins,
fills an empty pointer field and releases in one step. Its inline path runs only
on a young, unpinned, unmoved object, with this thread's root scan not pending,
and there the store owes nothing but the publication fence. Anything else goes
out of line, through the resolving pin, which cards a stamped object as above.

**Minors trace cards.** At the end of SCAN_ROOTS, after every thread's scan,
every carded object's fields are marked through the fields
(`atomic_gc_object_seen_by_field`): a referent that compaction moved is
followed, and the field rewritten to the copy. A card is cleared once every
referent is old; a page left with none goes back to `old_pages`. Write-once
slots mean a card only ever goes clean, never flips back.

That timing is the ragged snapshot's: a late write made before its writer's
root scan is traced by the cycle in flight; one made after needs nothing this
cycle (the writer held the value at its scan, or it was born marked).

### Clearing a card without losing one

The collector clears a card, then re-checks the object, and re-sets the card if
the object is pinned or holds anything young. The late pin sets the card under
the pin and before its store. So either the pin's card lands after the clear,
or the re-check reads the pin, or — past the unpin's release — the store.

## The stamp

Promotion ORs `VTABLE_OLD_BIT` into each object's header word: the very word a
late pin CASes, so the two are ordered.

- A pin that won before the stamp is still held — the page is refused — or has
  released, and the stamp's acquire makes its write visible to the reference
  check, which cards the object.
- A pin after the stamp sees it and cards the object itself.

The stamp means "old". Nothing clears it: an old page never stops being old. A
refused promotion leaves stamps on a young page; a late pin on one of those
objects sets a needless card, which the next promotion attempt resets before it
re-reads the page.

## What still holds a page back: a pin

A page with a pinned object does not promote. A builder's array or tail is
pinned from allocation to seal and filled across safe points by FILL stores,
which owe no card. Promoting under it would hide the elements stored after
promotion. A later prune tries again.

## Majors

A major runs once the old generation has grown to 125% of its size after the
last major (`GC_MAJOR_GROWTH_PERCENT`, `YAFL_GC_MAJOR_GROWTH`), once it has
grown by more than the heap has free, or on request (see "Marking by pages and
pacing", below, for why the second rule replaced "past half full"). It takes `old_pages` and `carded_pages` into its
rotation and traces everything. At its prune each old page gives up its dead objects (and their
cards) and goes straight back to old, to the list its cards decide. Deaths on
an old page count as a promotion MISTAKE: the page promoted while still
churning, and the mistakes steer the promotion volume.

**A sparse old page compacts into a page BORN OLD** (`gc_old_copy_alloc`).
Its objects' referrers are old, and no minor traces them, so:

- the copies must not be young: each prune executor bumps through a page of
  its own that joins `old_pages` as it is taken (a fresh one every cycle);
- a copy keeps the OLD stamp, and a carded object's card goes with it (the
  copy's page is flagged for the next minor, as a late pin's would be);
- the STUB keeps its card too. A reader that follows an old referrer to the
  stub reads the stub's own body — the object as it was when it moved — and
  no minor scans an old page. Without the card, the body's young referent
  could move, its forwarder die, and the body point at a reclaimed slot (the
  -O3 compile of `gc_stress`, before the fix: 3 runs in 4). The card walk
  traces a stub's body through its copy's vtable, as the scanner does a
  young stub's (`test_gc_old_stub_card`);
- the vacated page, all forwarders, stays old: old referrers reach the copies
  through it until the next major's trace rewrites them past the forwarders,
  and the major after that frees it.

A YOUNG page that carded old objects point into compacts like any other: the
card's trace rewrites the old field past the forwarder at the next minor
(`test_gc_card_compact`).

## What went

- **Demotion.** A late write into an old object used to send its page back to
  the young generation, where it had to re-earn promotion; a major demoted the
  whole old generation.
- **Dirty-old pages.** A page whose objects still pointed at young ones could
  not promote; it waited as dirty-old, force-marked as a root every cycle,
  re-walked every prune with a backoff, and excluded from compaction (the
  `9177f0f` fix). Promotion now cards those objects instead.
- **Stale stamps on demoted pages** costing a redundant report.

## Tests

- `test_gc_cards`: a page whose object points at a mutable object promotes
  carded; minors trace the card; a major keeps old pages old; unrooted, a
  major reclaims them.
- `test_gc_old_late_write`: a late write into an old object before its writer's
  scan is traced by the cycle in flight, and the page stays old.
- `test_gc_card_compact`: a young page a carded old object points into
  compacts, and the old field follows the move.
- `test_gc_old_compact`: a major compacts a sparse old page into a page born
  old; the copy keeps its stamp and card, an old referrer reaches it through
  the forwarder until the next major rewrites the field, and the major after
  frees the forwarder.
- `test_gc_late_pin_race`: a late pin landing between promotion's pin walk and
  its stamps, and between the stamps and the old-claim.
- `test_gc_old_stub_card`: through an old referrer, a stub's body still
  reaches its young referent after that referent moved and its forwarder
  died.
- `test_gc_pin_set`: `object_pin_set` before this thread's root scan, into a
  taken slot, against a peer's pin, through a moved object's stale pointer,
  and into an old object, which it cards.
- `YAFL_GC_VALIDATE_OLD` builds check the invariant at every cycle start
  (forwarders are checked at their copies).

## Measurements

The -O3 self-compile on the pi (aarch64), two rounds each, interleaved, and the
generated C identical in every run. User CPU and peak RSS:

| Runtime | User CPU | Peak RSS |
|---|---|---|
| Before cards (demotion, dirty-old) | 672–677 s | 1.35–1.63 GB |
| Cards, old pages never compacted | 585 s | 2.07–2.60 GB |
| Cards, old pages compacted, major at 200% | 584 s | 1.82–1.85 GB |
| Cards, major at 150% | 588–592 s | 1.54–1.70 GB |
| **Cards, major at 125% (the default)** | 606–612 s | 1.39–1.51 GB |

**Why the major trigger is the knob.** The trigger compares the old generation
with its size just after the last major. Before cards, a major demoted the whole
old generation. Only pages that passed the re-promotion checks in that same
prune came straight back, so the recorded baseline was small. The old
generation then refilled with pages that had been old all along, each counting
as growth. Majors came round every ~40 cycles: 59 in an x86 self-compile, the
old generation dropping from ~15,600 pages to ~2,100 and back.

With cards a major returns every surviving old page to old at once. The
baseline is the real old generation, and only new promotions count: 20 majors
at doubling, ~140 cycles apart. Old garbage waits for a major, so the trigger
alone trades CPU for memory. At 125% the peak is back where it was before cards
and about 10% of the CPU saving remains.

The benchmark set (`ylisp`, `raytracer`, `yaflc`, `yspell`, `json_pretty`,
`pin_append` chain/mixed, `memo_bench` insert/parins/churn) was within
run-to-run noise of the runtime before cards, at every trigger setting; its
programs rarely run a major.

## Marking by pages and pacing

Added by #134, after the cards. Both change how a cycle gets its work, not what
the generations mean.

**Only marked pages are scanned.** A page joins the scan list at its first mark,
and a page never marked goes straight to prune; before, every page in the cycle
was scanned. Each page carries a stamp, written once at birth, that places it in
the current cycle (queued, born outside it, or white), so the cycle's lists
form without walking its pages: the first mark of a white page moves the stamp
with one compare-and-swap, and only the winner hands the page over, by pushing
it onto a lock-free stack that the executors take whole. A mark on a page born
this cycle does nothing, because such a page is implicitly live. A mark from any
source hands over the same way: the roots, a card, a black allocation, a scanner
or a mutator's barrier. The protocol, including how marking opens and closes
without losing a late barrier, is the `THE HAND-OFF` comment in `object.c`.

**Back-edges are scanned by the claim that finds them.** A mark on a page
already scanned this cycle is a back-edge. The claim that finds it scans it on
the spot, up to 4096 objects per page claimed (`GC_BACKEDGE_BUDGET`); past that
the page goes back on the list once. A prepended list runs backwards in memory,
so claimed oldest first, every link of one was a back-edge, and one executor
followed the whole chain while the others allocated: that was the peak memory of
the 6G self-compile.

**Majors by headroom.** The old rule, a major on every cycle once the heap was
half full, made every cycle at 1g a full trace (a quarter of its wall time).
A major now runs on growth of the old generation, or growth beyond the free
pages, or a request, and the allocator's reserve gate asks for one before it
gives up, since old data that died without the old generation growing triggers
neither rule.

**The dwell is 4096 pages.** Marking by pages ends a cycle sooner, so it runs
about 37% more of them at the old dwell of 1024; the dwell is the dial between
CPU and memory. At 4096, against `main` at the same dwell and scan rate, on the
6G self-compile: elapsed level, CPU +1 to 2%, peak RSS 17 to 29% less (workhorse,
local and aarch64 runs); at equal RSS, 2 to 5% less CPU. At 1g `main` aborted
out of memory, and this completes in about 200 s.

**The dwell shortens at a goal set by what is live** (#242). It used to end, and
the ratios to rise, once the heap was half full. That threshold was set by
`YAFL_HEAP_SIZE`, so a program given a bigger heap held more garbage, whether or
not that made it any faster. It is now the heap goal: 125% of the pages the last
cycle left live, more for a program whose collections are costly (below), at
least 512 MiB, at most half the heap. The language server on `bootstrap/` has
about 330 MiB live, and had gained nothing by the rest. Its peak RSS, over three
runs each:

| Heap | Before | After |
|---|---|---|
| 1g | 584 to 590 MiB | 583 to 593 MiB |
| 2g | 785 to 849 MiB | 619 to 632 MiB |
| 4g | 784 to 849 MiB | 617 to 631 MiB |

It marks 3 to 5% more objects for that, in 0 to 4% less CPU over eight pairs of
runs at 2g and 4g. A program that stays under 512 MiB, in a heap of 1g or more, is
collected exactly as before.

A bigger heap is still the faster one. The -O3 self-compile takes 4% less CPU at
6g than at 2g. At 6g it marks 3% more objects than it did, for the same peak and
the same CPU to within 3%. CPU figures here and below come from pairs run at the
same time, one thread and one core each, then with the cores swapped: runs made
one after another differed by more than the effects they were to measure.

**A costly program is given more room.** The self-compile and the language server
trace some 30 objects for each page they allocate. A program with a large live set
that keeps changing traces far more, and to it the tight goal is dear: a `Dict` of
two million entries, about 1 GiB, replaced at random, marked 56% more objects at 4g
under a flat 125% than before it, and took 30 to 36% more CPU. So the percentage is
100, and one more for each object traced per page allocated, from 125 to 200. The
`Dict` then marks what it did before, in the same CPU, and takes 28 to 31% less at
4g than at 2g (`test_gc_costly_goal`).

**Past the goal there is still a dwell**, a quarter as long and shorter as the
room runs out. There was none, so a program with more live than half the heap
collected without pause for good. With one, the -O3 self-compile at 2g takes
3340 cycles where it took 5900, and 28 to 31% less CPU for much the same peak
RSS; the language server in 512 MiB takes 36% less CPU for 14% more. An allocator
stalled in the reserve gate does not dwell: it allocates nothing, so the clock
the dwell counts on would never move (`test_gc_stalled_dwell`).

**Large arrays end that dwell in a tight heap**, one whose ceiling sets the goal.
An array of many pages needs a run of free ones and never moves, and the garbage a
dwell leaves lying takes up runs. It also raises the single pages' end of the map,
which never comes back down. With half of a 128m heap live, most of it arrays of up
to 4 MiB, a test program ran out of memory in 28 of 30 runs, for 8 without the
dwell. Collecting again before giving up helped little: by then the runs were gone.
So there is no dwell past the goal while the largest array of late is over 1/128 of
the free pages. Over nine such settings, 90 of 360 runs then ran out of memory, for
95 with no dwell at all (`test_gc_tight_runs`).

The page allocator's density rule, from the same change, is described in
[internals.md](internals.md).

## Found on the way: where the current thread's scan starts

The current thread's conservative root scan used to start at the stack
pointer of the root scan itself, deep in the collector, so it read the
collector's own frames too. A step leaves addresses in slots the next step's
frames sit over without writing; found there, they pinned pages against
compaction and kept dead objects alive. Three stepped tests failed by turns
as the frames moved.

The scan now starts where the thread entered the collector: `gc_fsa`
captures the stack pointer and the callee-saved registers in its own frame,
which stays live for the step, when that step will scan this thread.
Everything above — the mutator, and runtime frames such as a string builder
holding a heap pointer across an allocation — is scanned as before; the
collector's frames below are not.

## Open

- [#69](https://github.com/supersoftcafe/yafl/issues/69): shorter-lived
  forwarders. Mark only the final copy when a slot was rewritten, and move
  compaction alone to the start of the next cycle (for old pages, the next
  major), leaving the prune at the end: the two were combined only because
  the collector used to run continuously.
- A `test_gc_ring` hang in one x86 soak run (clang-O2, no dwell: one of four
  chains stalled after 88 steps), not reproduced in 1,600 runs since on either
  this or the previous runtime.
