; Leaf/root mix founder 's4_f1': SmallLeaf (+1,+0), SmallLeaf (-1,+0), SmallLeaf (+2,+0), SmallLeaf (-2,+0), FiberRoot (+0,+1), Anther (+0,-1).
; Generated for the leaf/root strategy competition. Same timing and seed
; parameters as bigleaf_reproducer.asm except seed water (80 = 31 units, so
; seedlings survive until their root is placed); every genome has 6 placement slots
; (unused ones are HALT padding), so only the body differs between them.

    JUMP main
    .db 0x00
    .db 0x00
    .db 0x00
    .db 0x00

    .fill 50, 0x00
main:
    PLACE_CELL SmallLeaf, +1, +0
    .fill 25, 0x01
    PLACE_CELL SmallLeaf, -1, +0
    .fill 25, 0x01
    PLACE_CELL SmallLeaf, +2, +0
    .fill 25, 0x01
    PLACE_CELL SmallLeaf, -2, +0
    .fill 25, 0x01
    PLACE_CELL FiberRoot, +0, +1
    .fill 25, 0x01
    PLACE_CELL Anther, +0, -1
    .fill 25, 0x01

reproduce:
    .fill 100, 0x01

    MATE_BY_SIZE 128, 1
    LAUNCH_SEED RandomMix, 100, 80, 50, 15, +0, +0, random
    JUMP 0
