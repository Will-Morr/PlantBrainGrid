; Reproducer
;
; Strategy:
;   The brain advances one byte/tick after each HALT, cycling through
;   the program in ~989 ticks. LAUNCH_SEED fires at tick 501 of each cycle.
;
; Body: Primary + Anther (+0,-1) + SmallLeaf (+1,0) + SmallLeaf (-1,0)
;       + FiberRoot (+0,+1)   [all cells directly adjacent to primary]
;   Build costs: Anther(10E) + 2×SmallLeaf(20E) + FiberRoot(8E) = 38 energy
;
; Net income (fully grown; light averages 0.8 over the seasons, 0.3 in winter):
;   Energy:  2 SmallLeaf × 0.75 × light − primary(0.1) − anther(0.2) − fiberroot(0.2)
;            = 1.2 − 0.5 = +0.7 E/tick on average
;   Winter:  2 × 0.75 × 0.3 − 0.5 = −0.05 E/tick  (−10E over a winter, covered by stores)
;   Water:   fiberroot(1.2 × soil water) + primary(0.2 × soil water) − 2×leaf(0.2)
;
; Seed child resources: energy≈39E, water≈4W, nutrients≈20N
;   Child builds body (38E) → ~1E remaining; earns ~0.7E/tick on avg
;   At LAUNCH_SEED (500 ticks later): ~300E (the cap) → always launches viable seeds
;
; The 499-HALT accumulation window spans half a season, averaging out
; light variation so winter-born children still reach the energy threshold.
;
; Reproduction mode:
;   MATE_BY_SIZE 128, 1 prefers large mates up to 128 cells away.
;   The always-active distance bias selects the nearest Anther-bearing
;   mate for mutated offspring that have lost MATE_BY_* instructions.
;   Asexual fallback fires only when no other Anther-bearing plant exists.
;
; Memory layout:
;   byte 0-2:  JUMP main  (only runs on an explicit jump to 0; wrapping and
;              an empty-stack RET resume at byte 8)
;   byte 3-6:  scratch variables (unused by this program)
;   byte 7+:   main program

    JUMP main   ; bytes 0-2
    .db 0x00    ; byte 3: scratch
    .db 0x00    ; byte 4: scratch
    .db 0x00    ; byte 5: unused
    .db 0x00    ; byte 6: unused

    .fill 50, 0x00
main:
    PLACE_CELL Anther,    +0, -1
    .fill 25, 0x01
    PLACE_CELL SmallLeaf, +1,  0
    .fill 25, 0x01
    PLACE_CELL SmallLeaf, -1,  0
    .fill 25, 0x01
    PLACE_CELL FiberRoot, +0, +1
    .fill 25, 0x01

reproduce:
    .fill 100, 0x01

    MATE_BY_SIZE 128, 1
    LAUNCH_SEED RandomMix, 100, 10, 50, 15, +0, +0, random
    JUMP 0x16