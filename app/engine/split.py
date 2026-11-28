"""
Maps (schedule_type, training_days_per_week) to a weekly split layout.
Returns a list of day-type strings in Mon–Sun order.
"rest" days are included so the list is always length 7.
"""

_SPLITS: dict[str, dict[int, list[str]]] = {
    "upper_lower": {
        3: ["upper", "lower", "rest", "upper", "rest", "rest", "rest"],
        4: ["upper", "lower", "rest", "upper", "lower", "rest", "rest"],
        6: ["upper", "lower", "upper", "lower", "upper", "lower", "rest"],
    },
    "ppl": {
        3: ["push", "pull", "legs", "rest", "rest", "rest", "rest"],
        4: ["push", "pull", "legs", "push", "rest", "rest", "rest"],
        6: ["push", "pull", "legs", "push", "pull", "legs", "rest"],
    },
}


def week_split(schedule_type: str, training_days: int) -> list[str]:
    by_days = _SPLITS.get(schedule_type)
    if by_days is None or training_days not in by_days:
        raise ValueError(
            f"Unsupported schedule_type/training_days combo: {schedule_type}/{training_days}. "
            f"Supported: {[(st, d) for st, days in _SPLITS.items() for d in days]}"
        )
    return by_days[training_days]


DAYS_OF_WEEK = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def labeled_split(schedule_type: str, training_days: int) -> list[dict]:
    """Returns [{"day_of_week": "monday", "type": "upper"}, ...]"""
    types = week_split(schedule_type, training_days)
    return [{"day_of_week": day, "type": t} for day, t in zip(DAYS_OF_WEEK, types)]
