; Fire Starter
;
; Strategy: grow a body with fireproof Bark on the east side, then, when
; another plant's cell is next to the fire tile (+2,0), place a FireStarter
; there. Fire spreads tile to tile through occupied, non-fireproof cells, so
; it burns into the neighbour while the Bark at (+1,0) stops it reaching us.
; While no neighbour is in range, launch a seed westward every 200 ticks
; once energy is full.
;
;   body (x right, y down):        L          L = SmallLeaf
;                               A L P B (F)   B = Bark, A = Anther
;                                  R          R = FiberRoot, F = fire tile
;
; Memory layout:
;   0x0100 = energy (byte: 100 energy = 255)
;   0x0101 = scratch
;   0x0102 = scratch
;   0x0103 = ticks since last seed
;   0x0104 = constant 1

.define ENERGY  0x0100
.define T       0x0101
.define U       0x0102
.define CTR     0x0103
.define ONE     0x0104

.org 8
main:
    SENSE_SELF_ENERGY [ENERGY]
    LOAD_IMM [ONE], 1
    ADD [CTR], [CTR], [ONE]

    ; Grow the body first, one cell per tick
    SENSE_OWNED [T], +1, +0
    JUMP_IF_ZERO [T], bark
    SENSE_OWNED [T], +0, -1
    JUMP_IF_ZERO [T], leaf_n
    SENSE_OWNED [T], -1, +0
    JUMP_IF_ZERO [T], leaf_w
    SENSE_OWNED [T], +0, +1
    JUMP_IF_ZERO [T], root_s
    SENSE_OWNED [T], -2, +0
    JUMP_IF_ZERO [T], anther

    ; Attack when energy > ~60 and a foreign cell touches the fire tile
    LOAD_IMM [T], 153           ; 153 / 2.55 = 60 energy
    JUMP_LT [ENERGY], [T], maybe_seed
    SENSE_CELL [T], +3, +0      ; cell type there (0 = empty)
    SENSE_OWNED [U], +3, +0
    JUMP_GT [T], [U], ignite    ; occupied and not ours
    SENSE_CELL [T], +2, -1
    SENSE_OWNED [U], +2, -1
    JUMP_GT [T], [U], ignite
    SENSE_CELL [T], +2, +1
    SENSE_OWNED [U], +2, +1
    JUMP_GT [T], [U], ignite

maybe_seed:
    JUMP_IF_NEQ [ENERGY], 255, done
    JUMP_IF_NEQ [CTR], 200, done
    LOAD_IMM [CTR], 0
    MATE_BY_DISTANCE 64, 10
    LAUNCH_SEED Mother75, 100, 10, 50, 15, -8, +0, random
    JUMP done

ignite:
    PLACE_CELL FireStarter, +2, +0
    JUMP done
bark:
    PLACE_CELL Bark, +1, +0
    JUMP done
leaf_n:
    PLACE_CELL SmallLeaf, +0, -1
    JUMP done
leaf_w:
    PLACE_CELL SmallLeaf, -1, +0
    JUMP done
root_s:
    PLACE_CELL FiberRoot, +0, +1
    JUMP done
anther:
    PLACE_CELL Anther, -2, +0

done:
    HALT
    JUMP main
