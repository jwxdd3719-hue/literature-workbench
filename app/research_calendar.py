"""Local reminder dates, with calendar-month clamping."""

from calendar import monthrange
from datetime import date, timedelta

from .db import fetch_one
from .research import require


def add_months(day, months, anchor=None):
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    month += 1
    return date(year, month, min(anchor or day.day, monthrange(year, month)[1]))


def configure(db, months, today=None):
    require(type(months) is int and months in (0, 1, 3, 6, 12), "请选择有效的本地提醒周期。")
    today = today or date.today()
    due = add_months(today,months).isoformat() if months else None
    db.execute("UPDATE research_preferences SET months=?,due=?,cycle_due=?,anchor_day=? WHERE id=1",
               (months,due,due,today.day if months else None))
    return True


def respond(db, operation, expected, today=None):
    today = today or date.today()
    row = fetch_one(db, "SELECT months,due,cycle_due,anchor_day FROM research_preferences WHERE id=1")
    require(operation in ("later", "done", "ignore") and row["months"] and row["due"] and row["due"]==expected,
            "提醒状态已变化，请刷新。")
    due = date.fromisoformat(row["due"])
    require(due <= today,"本期提醒尚未到期。")
    if operation == "later":
        next_date = today + timedelta(days=7)
        db.execute("UPDATE research_preferences SET due=? WHERE id=1", (next_date.isoformat(),))
    else:
        next_date = add_months(date.fromisoformat(row["cycle_due"] or row["due"]),row["months"],row["anchor_day"])
        while next_date <= today:
            next_date = add_months(next_date,row["months"],row["anchor_day"])
        db.execute("UPDATE research_preferences SET due=?,cycle_due=? WHERE id=1",(next_date.isoformat(),next_date.isoformat()))
    return True
