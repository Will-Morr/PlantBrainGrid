; Simple Leaf Grower
;
; Strategy: each tick, if energy is above ~40, grow the first missing cell
; of a plus-shaped body (leaves north/east/west, a root south), then HALT.
; HALT ends the tick; the next tick resumes at the JUMP after it.
;
; Placing on a tile the plant already owns costs 10% of the build cost, so
; SENSE_OWNED checks each tile first.
;
; Memory layout:
;   0x00F0 = current energy (byte: 100 energy = 255)
;   0x00F1 = scratch

.define ENERGY  0x00F0
.define T       0x00F1
.define MIN_E   102             ; 102 / 2.55 = 40 energy

.org 8                          ; execution starts after the 8 registers
main:
    SENSE_SELF_ENERGY [ENERGY]
    LOAD_IMM [T], MIN_E
    JUMP_LT [ENERGY], [T], done ; too little energy: wait

    SENSE_OWNED [T], +0, -1
    JUMP_IF_ZERO [T], north
    SENSE_OWNED [T], +1, +0
    JUMP_IF_ZERO [T], east
    SENSE_OWNED [T], -1, +0
    JUMP_IF_ZERO [T], west
    SENSE_OWNED [T], +0, +1
    JUMP_IF_ZERO [T], south
    JUMP done                   ; fully grown

north:
    PLACE_CELL SmallLeaf, +0, -1
    JUMP done
east:
    PLACE_CELL SmallLeaf, +1, +0
    JUMP done
west:
    PLACE_CELL SmallLeaf, -1, +0
    JUMP done
south:
    PLACE_CELL FiberRoot, +0, +1

done:
    HALT
    JUMP main
