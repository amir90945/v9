def get_league(points: int) -> str:
    points = int(points)
    if points >= 500:
        return "💎 الماس"
    if points >= 200:
        return "🥇 طلا"
    if points >= 100:
        return "🥈 نقره"
    return "🥉 برنز"


def get_level(points: int, db: dict) -> str:
    levels = sorted(db.get("settings", {}).get("levels", []), key=lambda item: int(item.get("minPoints", 0)))
    current = "🥉 برنزی"
    for level in levels:
        if int(points) >= int(level.get("minPoints", 0)):
            current = str(level.get("name", current))
    return current
