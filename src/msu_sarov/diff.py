from __future__ import annotations

from collections import Counter, defaultdict, deque
from datetime import date, timedelta

from .model import canonical, digest, future, key, teachers

FIELDS = ("day", "start_min", "end_min", "slot", "title", "kind", "subgroup",
          "room", "mode", "notes", "teacher_text")
LABELS = dict(zip(FIELDS, ("дата","начало","конец","пара","название","вид","подгруппа",
                          "аудитория","формат","примечание","преподаватель")))


def fingerprint(event):
    fields = [key(event[f]) if isinstance(event[f], str) else event[f] for f in FIELDS]
    fields[FIELDS.index("title")] = None  # The registered subject includes name, family and aliases.
    fields[-1] = sorted(map(key, teachers(event["teacher_text"])))
    return digest([event["subject"], event["variant"], *fields])


def same_week(day):
    d = date.fromisoformat(day)
    return (d-timedelta(days=d.weekday())).isoformat()


def match(old, new):
    """Return one-to-one pairs and unmatched components. Multiplicity is preserved."""
    exact = defaultdict(deque)
    remaining = set(range(len(old)))
    for i, event in enumerate(old):
        exact[event["fingerprint"]].append(i)
    additions = set(range(len(new)))
    pairs = []
    for j, event in enumerate(new):
        candidates = exact[event["fingerprint"]]
        if candidates:
            i = candidates.popleft()
            pairs.append((i,j,"exact"))
            remaining.remove(i)
            additions.remove(j)
    frozen_old, frozen_new = set(), set()

    def compare(a,b,stage):
        if a["subject"] != b["subject"] or a["start_min"] is None or b["start_min"] is None:
            return False
        group = key(a["subgroup"]) == key(b["subgroup"])
        team = sorted(map(key,teachers(a["teacher_text"]))) == sorted(map(key,teachers(b["teacher_text"])))
        kind = a["kind"] == b["kind"]
        interval = all(a[f] == b[f] for f in ("day","start_min","end_min"))
        if stage == 0:
            return interval and group and team
        if stage == 1:
            return interval and (group or (team and bool(a["teacher_text"])))
        if stage == 2:
            return (a["slot"] is not None and a["slot"] == b["slot"]
                    and a["day"] == b["day"] and group and team and kind)
        if not (group and team and kind and a["teacher_text"]):
            return False
        return (abs((date.fromisoformat(a["day"])-date.fromisoformat(b["day"])).days) <= 14
                and (a["day"] == b["day"] or a["start_min"] == b["start_min"]
                     or (a["room"] and key(a["room"]) == key(b["room"]))
                     or (a["external"] and a["external"] == b["external"])))

    if len(remaining)*len(additions) > 10_000:
        return pairs, [(sorted(remaining),sorted(additions))]

    parallel = defaultdict(lambda: ([],[]))
    for side,rows,indexes in ((0,old,remaining),(1,new,additions)):
        for i in indexes:
            e = rows[i]
            parallel[e["subject"],e["day"],e["start_min"],e["end_min"]][side].append(i)
    for left,right in parallel.values():
        if len(left)<2 or len(right)<2:
            continue
        parties = [old[i] for i in left]+[new[j] for j in right]
        teams = {key(e["teacher_text"]) for e in parties}
        rooms = {key(e["room"]) for e in parties if e["room"]}
        if len(teams)>1 and len(rooms)>1:
            # Assignment by teacher and assignment by room can disagree here.
            frozen_old.update(left)
            frozen_new.update(right)

    for stage in range(4):
        edges = [(i,j) for i in sorted(remaining-frozen_old) for j in sorted(additions-frozen_new)
                 if compare(old[i],new[j],stage)]
        left, right = Counter(i for i,j in edges), Counter(j for i,j in edges)
        for i,j in edges:
            if left[i] == right[j] == 1:
                pairs.append((i,j,"probable" if stage == 3 else "matched"))
                remaining.remove(i)
                additions.remove(j)
            else:
                frozen_old.add(i)
                frozen_new.add(j)

    # Weak links join plans for presentation only. They never assign an eid.
    links = defaultdict(set)
    for i in remaining:
        for j in additions:
            a,b = old[i],new[j]
            if a["subject"] == b["subject"] or (a["day"] == b["day"] and (
                    a["slot"] is not None and a["slot"] == b["slot"] or
                    a["start_min"] is not None and a["start_min"] == b["start_min"])):
                links[0,i].add((1,j))
                links[1,j].add((0,i))
    components = []
    visited = set()
    for node in [(0,i) for i in sorted(remaining)] + [(1,j) for j in sorted(additions)]:
        if node in visited:
            continue
        queue = [node]
        sides = ([],[])
        while queue:
            side, index = queue.pop()
            if (side,index) in visited:
                continue
            visited.add((side,index))
            sides[side].append(index)
            queue.extend(links[side,index]-visited)
        components.append(tuple(sorted(side) for side in sides))
    return pairs, components


PUBLIC = (*FIELDS,"eid","subject","variant","fingerprint","locator")


def plan(old, new, shared, now, other=(), incomparable=()):
    """Carry eid only for comparable matches, then derive future messages."""
    a = [e for e in old if e["day"] in shared]
    b = [e for e in new if e["day"] in shared]
    pairs, components = match(a,b)
    delta = []
    loss = 0
    size = sum(future(e,now) for e in a)
    await_confirmation = False
    old_weeks = {same_week(e["day"]) for e in a}
    external_prints = {e["fingerprint"] for e in other}

    def push(left,right,confidence):
        before = [e for e in left if future(e,now)]
        after = [e for e in right if future(e,now)]
        # First publication of a complete formerly empty week.
        after = [e for e in after if not (
            not left and same_week(e["day"]) not in old_weeks and
            all((date.fromisoformat(same_week(e["day"]))+timedelta(days=n)).isoformat() in shared
                for n in range(7)))]
        if left and not before and not after:
            return
        if before and not after and right:
            # Crossing the start cutoff proves no cancellation.
            return
        if before or after:
            delta.append({"before":[{f:e[f] for f in PUBLIC} for e in before],
                          "after":[{f:e[f] for f in PUBLIC} for e in after],
                          "confidence":confidence})

    for i,j,confidence in pairs:
        left,right = a[i],b[j]
        right["eid"] = left["eid"]
        if confidence == "exact":
            continue
        if (future(left,now) or future(right,now)) and any(
                left[f] != right[f] for f in ("day","start_min","end_min","variant")):
            await_confirmation = True
        push([left],[right],confidence if future(right,now) == future(left,now) else "boundary")
    for left,right in components:
        left, right = [a[i] for i in left],[b[j] for j in right]
        future_losses = [e for e in left if future(e,now)]
        edge = any(e["subject"] == candidate["subject"] and
                   abs((date.fromisoformat(e["day"])-date.fromisoformat(candidate["day"])).days) <= 14
                   for e in left for candidate in incomparable)
        if future_losses:
            loss += len(future_losses) if not right else max(0,len(future_losses)-len(right))
            await_confirmation = True
        if edge:
            if right:
                push([],right,"boundary")
        else:
            push(left,right,"ambiguous" if left and right else "single")

    delta.sort(key=canonical)
    return delta, await_confirmation, bool(loss and (loss == size or loss >= 5 and loss >= size*.3)), external_prints


def visible(event, excluded, overrides):
    return overrides.get(event["variant"], event["subject"] not in excluded)


def personal(delta, excluded, overrides, duplicates=()):
    """Project a global plan without strengthening a match after filtering."""
    output = []
    for change in delta:
        left,right = ([e for e in change[side] if visible(e,excluded,overrides)
                       and e["fingerprint"] not in duplicates]
                      for side in ("before","after"))
        if Counter(e["fingerprint"] for e in left) != Counter(e["fingerprint"] for e in right):
            output.append((left,right,change["confidence"]))
    return output


def future_parts(parts, now):
    """Apply the delivery cutoff after projecting and coalescing the change."""
    for left, right, confidence in parts:
        current_left = [event for event in left if future(event, now)]
        current_right = [event for event in right if future(event, now)]
        # An elapsed replacement cannot turn a queued update into a removal.
        if current_left and len(current_right) != len(right):
            continue
        if current_left or current_right:
            yield current_left, current_right, confidence
