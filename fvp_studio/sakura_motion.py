"""Sakura native gesture layout."""
from .original_motion import MotionProfile

# Selector -> native MotionMove routine, normal-speed leg ms, absolute Y offsets.
# Dispatch 0x7BD9E selects these routines for the original 0x822AD calls.
GESTURES = {
    1: (0x7C5F1, 195, (60, 0)),
    2: (0x7C7FE, 150, (45, 0, 45, 0)),
    3: (0x7CBA6, 350, (60, 0)),
    4: (0x7CDBB, 225, (60, 0)),
    11: (0x7D9C7, 125, (-85, 0)),
    105: (0x8075C, 350, (30, 0)),
    106: (0x80971, 350, (45, 0)),
    108: (0x80F33, 250, (45, 0)),
}


MOTION = MotionProfile(
    GESTURES, 0x822AD, 24, (-14, -7), (0, 1, 1500, 1501),
    (0x7C626, 0x7C664), (0x7C719, 0x7C73C),
    ((0x7BD9E, 0x7C5F1, False), (0x7B501, 0x7BD9E, True),
     (0x81CDD, 0x822AD, False), (0x822AD, 0x822D5, False)))


def gesture(args, depth):
    if len(args) == 5 and depth > 0:
        return MOTION.segments(args, (600/depth, 600/depth))
