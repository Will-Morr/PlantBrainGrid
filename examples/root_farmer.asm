; Root Farmer
;
; Strategy: grow a body heavy in roots for water and nutrients, one cell per
; tick while energy is above ~30, up to 11 cells. Every cell must touch the
; plant when the tick starts (placements in one tick don't chain), so the
; order below grows outward from the primary.
;
;                                   T        T = TapRoot     (0,-1)
;   body (x right, y down):     L L P L L    L = SmallLeaf   (+-1,0) (+-2,0)
;                                 F F F      F = FiberRoot   (0,+1) (+-1,+1)
;                                   F                        (0,+2)
;                                   W        W = StoreWater  (0,+3)
;
; Memory layout:
;   0x00E0 = energy (byte: 100 energy = 255)
;   0x00E1 = scratch

.define ENERGY  0x00E0
.define T       0x00E1
.define MIN_E   77              ; 77 / 2.55 = 30 energy

.org 8
main:
    SENSE_SELF_ENERGY [ENERGY]
    LOAD_IMM [T], MIN_E
    JUMP_LT [ENERGY], [T], done

    SENSE_OWNED [T], +1, +0
    JUMP_IF_ZERO [T], leaf_e
    SENSE_OWNED [T], +0, +1
    JUMP_IF_ZERO [T], root_s
    SENSE_OWNED [T], +0, -1
    JUMP_IF_ZERO [T], tap_n
    SENSE_OWNED [T], -1, +0
    JUMP_IF_ZERO [T], leaf_w
    SENSE_OWNED [T], +1, +1
    JUMP_IF_ZERO [T], root_se
    SENSE_OWNED [T], -1, +1
    JUMP_IF_ZERO [T], root_sw
    SENSE_OWNED [T], +0, +2
    JUMP_IF_ZERO [T], root_ss
    SENSE_OWNED [T], +2, +0
    JUMP_IF_ZERO [T], leaf_ee
    SENSE_OWNED [T], -2, +0
    JUMP_IF_ZERO [T], leaf_ww
    SENSE_OWNED [T], +0, +3
    JUMP_IF_ZERO [T], store
    JUMP done

leaf_e:
    PLACE_CELL SmallLeaf, +1, +0
    JUMP done
root_s:
    PLACE_CELL FiberRoot, +0, +1
    JUMP done
tap_n:
    PLACE_CELL TapRoot, +0, -1
    JUMP done
leaf_w:
    PLACE_CELL SmallLeaf, -1, +0
    JUMP done
root_se:
    PLACE_CELL FiberRoot, +1, +1
    JUMP done
root_sw:
    PLACE_CELL FiberRoot, -1, +1
    JUMP done
root_ss:
    PLACE_CELL FiberRoot, +0, +2
    JUMP done
leaf_ee:
    PLACE_CELL SmallLeaf, +2, +0
    JUMP done
leaf_ww:
    PLACE_CELL SmallLeaf, -2, +0
    JUMP done
store:
    PLACE_CELL StoreWater, +0, +3

done:
    HALT
    JUMP main
