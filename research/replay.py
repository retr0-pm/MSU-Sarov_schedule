"""Small counterexamples for identity and evidence. Only a subset of the design."""
from collections import Counter
from dataclasses import dataclass, replace
from itertools import permutations
import unittest


@dataclass(frozen=True, order=True)
class Lesson:
    day: int
    start: int
    title: str = "Семинар"
    team: str = "А"
    group: str = "1"
    room: str = "101"


def edges(old, new):
    # This fixture has a single kind, subject family, course and fixed duration.
    a, b = Counter(old), Counter(new)
    left, right = list((a-b).elements()), list((b-a).elements())
    return [(x,y) for x in left for y in right
            if (x.title,x.group,x.team)==(y.title,y.group,y.team)
            and abs(x.day-y.day)<=14 and (x.room==y.room or x.start==y.start)]


def mutual(pairs):
    old, new = (Counter(pair[i] for pair in pairs) for i in [0,1])
    return {(x,y) for x,y in pairs if old[x]==new[y]==1}


def shared(rows, before_days, after_days, today):
    return [x for x in rows if x.day in before_days & after_days and x.day>=today]


class Evidence(unittest.TestCase):
    def test_move_or_ambiguity(self):
        a,b,c = (Lesson(i,540) for i in [8,10,12])
        self.assertEqual(mutual(edges([a],[b])), {(a,b)})
        for ordering in permutations([a,b]):
            self.assertFalse(mutual(edges(ordering,[c])))
            self.assertFalse(mutual(edges([c],ordering)))

    def test_reorder_and_repetition(self):
        a = Lesson(9,540)
        b = replace(a,start=645)
        self.assertFalse(edges([a,b,a],[a,a,b]))
        changed = replace(b,room="102")
        self.assertEqual(mutual(edges([a,b],[a,changed])), {(b,changed)})
        self.assertFalse(mutual(edges([a,a],[changed])))

    def test_window(self):
        before,after = set(range(1,29)),set(range(8,36))
        a,b,c,d = (Lesson(i,540) for i in [1,8,15,34])
        self.assertEqual(shared([a,b,c],before,after,9),shared([c,d],before,after,9))
        self.assertFalse(shared([a,b,c],before,set(),1))

    def test_same_teacher_not_required_for_visibility(self):
        old = Lesson(9,540)
        new = replace(old,team="Б")
        for blocked,expected in [({"А"},(False,True)),({"Б"},(True,False)),
                                 ({"А","Б"},(False,False)),(set(),(True,True))]:
            self.assertEqual(tuple(x.team not in blocked for x in [old,new]), expected)


if __name__ == "__main__":
    unittest.main()
