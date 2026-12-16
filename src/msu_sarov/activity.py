"""Private, rolling counters of accepted requests. No message bodies or individual routes."""
from datetime import datetime, timedelta

from .model import MOSCOW

SECTIONS = {
    "day":"День", "week":"Неделя", "exams":"Сессия",
    "course_table":"Весь курс", "download":"Скачивание PNG",
    "filters":"Фильтры", "format":"Оформление", "notify":"Уведомления",
    "profile":"Профиль", "help":"Помощь", "home":"Меню",
}
SCHEDULE = {"day","week","exams","course_table"}
PERIODS = {1:"Сегодня",7:"7 дней",30:"30 дней"}
PAGE = 8
DEFAULT_CHOICE = "awards"


def section(action):
    route = action[0]
    if route == "sheet":
        route = "course_table" if action[3] else action[1]
    if route in ("subject","category"):
        route = "filters"
    # Registration, /start and returning to the main menu are not usage.
    # Keep the old "home" label in SECTIONS for historical feature totals.
    if route == "home":
        return None
    return route if route in SECTIONS else None


def window(now, days):
    if days not in PERIODS:
        raise ValueError("period")
    today = datetime.fromtimestamp(now,MOSCOW).date()
    return (today-timedelta(days=days-1)).isoformat(), today.isoformat()


def expire(store,now):
    cutoff = window(now,30)[0]
    store.db.execute("DELETE FROM activity_days WHERE day<?",(cutoff,))
    store.db.execute("DELETE FROM activity_features WHERE day<?",(cutoff,))


def record(store,uid,feature,update_id,now):
    if feature not in SECTIONS:
        return
    choice = store.scalar("""SELECT coalesce(a.choice,?) FROM users u
        LEFT JOIN activity_choices a USING(uid) WHERE u.uid=? AND NOT u.blocked""",(DEFAULT_CHOICE,uid))
    if choice is None or choice == "off":
        return
    # Polling dispatches updates serially, before launching any asynchronous PNG job.
    # Telegram may restart numbering after a week without updates.
    last = store.scalar("SELECT value FROM service_state WHERE key='activity_update'")
    stamp = store.scalar("SELECT value FROM service_state WHERE key='activity_stamp'")
    if last is not None and update_id <= last and stamp is not None and now-stamp < 7*86400:
        return
    day = window(now,1)[1]
    schedule = feature in SCHEDULE
    with store.transaction():
        store.db.executemany("INSERT OR REPLACE INTO service_state(key,value) VALUES(?,?)",
                             (("activity_update",update_id),("activity_stamp",now)))
        store.db.execute("""INSERT INTO activity_days VALUES(?,?,1,?,?)
            ON CONFLICT(day,uid) DO UPDATE SET requests=requests+1,
            schedule=schedule+excluded.schedule,score=max(score,excluded.score)""",
            (uid,day,int(schedule),int(schedule and choice=="awards")))
        store.db.execute("""INSERT INTO activity_features VALUES(?,?,1)
            ON CONFLICT(day,feature) DO UPDATE SET requests=requests+1""",(day,feature))


def report(store,now,days,page=None):
    interval = window(now,days)
    if page is not None:
        if type(page) is not int or page < 0:
            raise ValueError("page")
        return store.rows("""SELECT d.uid,sum(score) AS points FROM activity_days d
            JOIN users u USING(uid) LEFT JOIN activity_choices a USING(uid)
            WHERE day BETWEEN ? AND ? AND coalesce(a.choice,?)='awards' AND NOT u.blocked
            GROUP BY d.uid HAVING sum(score)>0 ORDER BY points DESC,d.uid LIMIT ? OFFSET ?""",
            (*interval,DEFAULT_CHOICE,PAGE+1,page*PAGE))
    result = store.rows("""SELECT count(*) AS profiles,coalesce(sum(notify),0) AS subscribed,
        coalesce(sum(blocked),0) AS blocked FROM users""")[0]
    result.update(store.rows("""SELECT count(*) AS active,coalesce(sum(visits>1),0) AS "returning",
        count(CASE WHEN schedule>0 THEN 1 END) AS readers,
        count(CASE WHEN reading_days>1 THEN 1 END) AS repeat_readers,
        coalesce(sum(requests),0) AS requests,coalesce(sum(schedule),0) AS schedule
        FROM (SELECT count(*) AS visits,sum(requests) AS requests,sum(schedule) AS schedule,
                     sum(schedule>0) AS reading_days
        FROM activity_days WHERE day BETWEEN ? AND ? GROUP BY uid)""",interval)[0])
    result["features"] = store.rows("""SELECT feature,sum(requests) AS n FROM activity_features
        WHERE day BETWEEN ? AND ? GROUP BY feature ORDER BY n DESC,feature""",interval)
    result["daily"] = store.rows("""SELECT day,count(*) AS active,sum(schedule>0) AS readers,sum(requests) AS requests
        FROM activity_days WHERE day BETWEEN ? AND ? GROUP BY day ORDER BY day DESC LIMIT 7""",interval)
    return result
