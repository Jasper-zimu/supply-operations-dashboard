"""只在最高优先级候选内选择唯一当前有效主体。"""


def resolve_latest_aliases(candidates, active):
    active = set(active)
    aliases, conflicts, excluded = {}, {}, {}
    for name, (priority, ids) in candidates.items():
        ids = set(ids)
        current = ids & active
        if len(current) == 1:
            selected = next(iter(current))
            aliases[name] = selected
            if len(ids) > 1:
                excluded[name] = dict(selected=selected, excluded=sorted(ids-current), priority=priority)
        elif len(ids) == 1:
            aliases[name] = next(iter(ids))
        else:
            conflicts[name] = sorted(ids)
    return aliases, conflicts, excluded
