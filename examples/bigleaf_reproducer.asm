; Big Leaf reproducer (MVP)
;
; One BigLeaf, one FiberRoot, one Anther. Seeds and timing are as in
; reproducer.asm, but the leaf goes down first: a seed's ~39 energy covers the
; 25-energy BigLeaf, whose 5 energy a tick then pays for the root and anther.
;
; Body: Primary + BigLeaf (+1,0) + FiberRoot (+0,+1) + Anther (+0,-1)
;   Build: 25 + 8 + 10 = 43 energy, 10 nutrients
;   Upkeep: BigLeaf 0.4 water + 0.3 nutrients a tick; primary, root and anther
;   0.5 energy a tick
;
; Only viable in parts of the map: the root's income is the tile's water and
; nutrient level times its rate, and nutrients come in patches (most tiles
; have none), so plants live only where the root sits on wet, nutrient-rich
; ground. With founders spread over the map (single_reproducer.py --spread)
; the few that land on a patch take hold and spread from there.

    JUMP main   ; bytes 0-2 (registers; execution starts at byte 8)
    .db 0x00    ; byte 3: scratch
    .db 0x00    ; byte 4: scratch
    .db 0x00    ; byte 5: unused
    .db 0x00    ; byte 6: unused

    .fill 50, 0x00
main:
    PLACE_CELL BigLeaf,   +1,  0
    .fill 25, 0x01
    PLACE_CELL FiberRoot, +0, +1
    .fill 25, 0x01
    PLACE_CELL Anther,    +0, -1
    .fill 25, 0x01

reproduce:
    .fill 100, 0x01

    MATE_BY_SIZE 128, 1
    LAUNCH_SEED RandomMix, 100, 10, 50, 15, +0, +0, random
    JUMP 0
