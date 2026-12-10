; Big Leaf reproducer — reproducer.asm with ONE byte changed
;
; Identical to reproducer.asm except that the first leaf (+1,0, placed at
; tick 26) is a BigLeaf instead of a SmallLeaf: one genome byte (the
; PLACE_CELL type operand, 2 -> 3). Program, waits and seed are the same, so
; read reproducer.asm for how it works.
;
; Body: Primary + FiberRoot (0,+1) + BigLeaf (+1,0) + SmallLeaf (-1,0)
;       + Anther (0,-1)
;   Build: 8 + 25 + 10 + 10 = 53 energy, and 10 nutrients for the BigLeaf.
;   Upkeep: as reproducer.asm, plus 0.3 nutrients a tick for the BigLeaf.
;   Income: (5 + 1.5) × light × shade efficiency, against 0.5 energy upkeep;
;   a BigLeaf keeps full output up to 5 shade points (a SmallLeaf only at 0).
;
; The seed's 59 energy and 20 nutrients pay for the root (tick 1), 25 ticks
; of upkeep and the BigLeaf (tick 26); after that the root has to draw the
; BigLeaf's 0.3 nutrients a tick from the soil. So this plant lives only
; where the soil has nutrients: on land with no nutrient supply it dies of
; nutrient shortage once the stock there is used up (a plant whose nutrients
; drop below 0 dies, and a BigLeaf placement is charged even if it cannot be
; paid for).

    JUMP main   ; bytes 0-2
    .fill 4, 0x00   ; bytes 3-6: unused

    .fill 50, 0x00
main:
    PLACE_CELL FiberRoot, +0, +1
    .fill 25, 0x01
    PLACE_CELL BigLeaf,    +1,  0             ; the one change from reproducer.asm
    .fill 25, 0x01
    PLACE_CELL SmallLeaf, -1,  0
    .fill 25, 0x01
    PLACE_CELL Anther,    +0, -1
    .fill 25, 0x01

    .fill 100, 0x01             ; wait before launching

    MATE_BY_SIZE 128, 1
    LAUNCH_SEED RandomMix, 150, 10, 50, 15, +0, +0, random
    .fill 50, 0x01              ; wait after launching
    JUMP 0x16
