; Reproducer — the default founder
;
; No decision logic: the program only places cells, waits (HALT) and launches
; a seed, then jumps back and does it all again. It never senses anything.
;
; Program (one cycle = 250 ticks; a plant lives 2500, so about 10 seeds):
;   tick   1  PLACE FiberRoot (0,+1), wait 25 ticks
;   tick  26  PLACE SmallLeaf (0,-1), wait 25 ticks   <- the BigLeaf switch
;   tick  51  PLACE SmallLeaf (0,-2), wait 25 ticks
;   tick  76  PLACE Anther    (0,+2), wait 25 ticks
;   tick 101  wait 100 ticks (energy builds up for the launch)
;   tick 201  MATE_BY_SIZE, LAUNCH_SEED, wait 50 ticks
;   tick 251  JUMP back into the NOP sled: place every cell again
; Each pass re-places every cell: 10% of its build cost while the cell is
; there, and it regrows cells lost to old age (max_cell_age) or fire.
;
; Body: a vertical line of five cells (owner's decision: a deliberately poor
; layout, for evolution to improve on), top to bottom
;       SmallLeaf (0,-2), SmallLeaf (0,-1), Primary, FiberRoot (0,+1),
;       Anther (0,+2)
;   Each cell is placed next to one already there. The line is fragile:
;   losing the leaf at (0,-1) or the root at (0,+1) cuts off the cell beyond
;   it, which then dies.
;   Build: FiberRoot 8 + 2 × SmallLeaf 10 + Anther 10 = 38 energy, no nutrients.
;   Nothing in this body uses nutrients, so it lives on land with no nutrient
;   supply (and on land whose nutrient stock other plants have used up).
;
; The root goes down first: a seed carries only ~4 water, and until the root
; is in, the primary's 0.2/tick draw is the plant's only water income, less
; than one leaf's upkeep. With the leaves first a seedling dries out.
;
; Income, fully grown (light averages 0.8 over the seasons, 0.3 in winter):
;   Energy:  2 SmallLeaf × 1.5 × light × shade efficiency
;            − primary 0.1 − FiberRoot 0.5 − Anther 0.2
;            = 2.4 − 0.8 = +1.6/tick on average unshaded; winter 0.9 − 0.8 = +0.1
;   Water:   FiberRoot draws up to 1.2 and the primary up to 0.2 from their
;            tiles' soil stock (full rate while the tile holds 50+);
;            upkeep 2 × leaf 0.2 + primary, root, Anther 0.05 each, each
;            × (0.75 + 0.25 × open sides; 3 at the ends of the line, 2
;            elsewhere) = 0.75/tick for this body
;
; Seed (LAUNCH_SEED bytes 150, 10, 50 on the 0-255 scale): 59 energy,
; 4 water, 20 nutrients, plus 15 energy launch power (lands up to 30 tiles
; away). The launch costs the mother 74 energy. There is no energy check:
;   - the 100-tick wait before it lets a seedling born in fall or winter
;     build up enough energy for its first launch (tick 201);
;   - a mother that cannot pay the whole launch gives what she has and is
;     left with no energy, so the launch is followed by 50 ticks of waiting:
;     with no cell placed in that time (a re-placement costs 0.8-1 energy)
;     she survives as long as her leaves earn more than her 0.5/tick upkeep.
; The seed's 59 energy and 20 nutrients are more than this body needs; they
; are sized for the one-byte BigLeaf variant (bigleaf_reproducer.asm), whose
; BigLeaf costs 25 energy and 10 nutrients at tick 26.
;
; Reproduction mode:
;   MATE_BY_SIZE 128, 1 prefers large mates (the search radius is capped at
;   max_mate_search_radius, 64). The always-active distance bias selects the
;   nearest Anther-bearing mate. Asexual only when no other Anther-bearing
;   plant is in range.
;
; Memory layout:
;   byte 0-2:  JUMP main  (only runs on an explicit jump to 0; wrapping and
;              an empty-stack RET resume at byte 8)
;   byte 3-6:  unused registers
;   byte 7-56: NOP sled (the loop jumps to 0x16 inside it)
;   byte 57+:  main program

    JUMP main   ; bytes 0-2
    .fill 4, 0x00   ; bytes 3-6: unused

    .fill 50, 0x00
main:
    PLACE_CELL FiberRoot, +0, +1
    .fill 25, 0x01
    PLACE_CELL SmallLeaf, +0, -1
    .fill 25, 0x01
    PLACE_CELL SmallLeaf, +0, -2
    .fill 25, 0x01
    PLACE_CELL Anther,    +0, +2
    .fill 25, 0x01

    .fill 100, 0x01             ; wait before launching

    MATE_BY_SIZE 128, 1
    LAUNCH_SEED RandomMix, 150, 10, 50, 15, +0, +0, random
    .fill 50, 0x01              ; wait after launching
    JUMP 0x16
