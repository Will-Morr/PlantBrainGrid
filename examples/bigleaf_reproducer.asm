; Big Leaf reproducer (MVP)
;
; reproducer.asm with BigLeaf in place of SmallLeaf, plus the least it took
; to make that viable (a straight swap dies out within ~500 ticks):
;   - Roots go down before the leaves, so income starts before the expensive
;     cells. A BigLeaf costs 25 energy + 10 nutrients to build and 0.4 water
;     + 0.3 nutrients a tick to keep.
;   - A TapRoot for water and a second FiberRoot for nutrients; with one
;     fiber root plants run out of nutrients, with only roots for one of the
;     two they run out of the other.
;   - Seeds carry the most energy and water a seed can hold (255 -> 100 each)
;     and ~40 nutrients (100); a seedling's build costs 98 energy, 20 nutrients.
;
; Body: Primary + FiberRoot (+0,+1) + TapRoot (+0,+2) + FiberRoot (-1,+1)
;       + BigLeaf (+1,0) + BigLeaf (-1,0) + Anther (+0,-1)
;
; Timing and mating are unchanged from reproducer.asm: the brain advances one
; byte per tick after each HALT, then MATE_BY_SIZE 128, 1 and LAUNCH_SEED
; once per cycle.

    JUMP main   ; bytes 0-2
    .db 0x00    ; byte 3: scratch
    .db 0x00    ; byte 4: scratch
    .db 0x00    ; byte 5: unused
    .db 0x00    ; byte 6: unused

    .fill 50, 0x00
main:
    PLACE_CELL FiberRoot, +0, +1
    .fill 25, 0x01
    PLACE_CELL TapRoot,   +0, +2
    .fill 25, 0x01
    PLACE_CELL FiberRoot, -1, +1
    .fill 25, 0x01
    PLACE_CELL BigLeaf,   +1,  0
    .fill 25, 0x01
    PLACE_CELL BigLeaf,   -1,  0
    .fill 25, 0x01
    PLACE_CELL Anther,    +0, -1
    .fill 25, 0x01

reproduce:
    .fill 100, 0x01

    MATE_BY_SIZE 128, 1
    LAUNCH_SEED RandomMix, 255, 255, 100, 15, +0, +0, random
    JUMP 0
