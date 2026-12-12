"""Public diary pages and administrator-only, versioned writes."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from flask import jsonify, request

SITE_TIME = timezone(timedelta(hours=8))


def today():
    return datetime.now(SITE_TIME).date().isoformat()


@contextmanager
def connect_diary(runtime):
    store = runtime.community_store
    Path(store.database_path).parent.mkdir(parents=True, exist_ok=True)
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS diary_pages (
            day TEXT PRIMARY KEY, content TEXT NOT NULL, revision INTEGER NOT NULL)""")
        yield db


def register_diary(app, runtime):
    def result(payload, status=200):
        response = jsonify(payload)
        response.cache_control.no_store = True
        return response, status

    @app.get('/diary')
    def diary_index():
        with connect_diary(runtime) as db:
            dates = [row['day'] for row in db.execute('SELECT day FROM diary_pages ORDER BY day DESC')]
            latest = db.execute('SELECT * FROM diary_pages WHERE day = ?', (dates[0],)).fetchone() if dates else None
        return result({'dates': dates, 'entry': dict(latest) if latest else None, 'today': today()})

    @app.route('/diary/<day>', methods=['GET', 'POST'])
    def diary_page(day):
        writing = request.method == 'POST'
        if writing and not runtime.common_security.verify_admin_secret():
            return result({'message': '请先登录管理员账号'}, 403)
        try:
            valid = date.fromisoformat(day).isoformat() == day
        except ValueError:
            valid = False
        if not valid or day > today():
            return result({'message': '请选择有效的日记日期'}, 400)
        if not writing:
            with connect_diary(runtime) as db:
                entry = db.execute('SELECT * FROM diary_pages WHERE day = ?', (day,)).fetchone()
            return result(dict(entry)) if entry else result({'message': '这一天没有日记'}, 404)

        if (request.content_length or 0) > 32768:
            return result({'message': '日记太长'}, 413)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return result({'message': '日记格式有误'}, 400)
        content, revision = body.get('content'), body.get('revision')
        if not isinstance(content, str) or not 0 < len(content.strip()) <= 2000:
            return result({'message': '请输入 1 至 2000 字的日记'}, 400)
        if type(revision) is not int or not 0 <= revision < 2**63 - 1:
            return result({'message': '日记版本有误'}, 400)
        content = content.strip()
        with connect_diary(runtime) as db:
            if revision == 0:
                if day != today():
                    return result({'message': '仅可新增今天的日记'}, 400)
                cursor = db.execute('INSERT INTO diary_pages VALUES (?, ?, 1) ON CONFLICT(day) DO NOTHING',
                                    (day, content))
            else:
                cursor = db.execute('UPDATE diary_pages SET content = ?, revision = revision + 1 WHERE day = ? AND revision = ?',
                                    (content, day, revision))
            if not cursor.rowcount:
                return result({'message': '该页已被更新，请重新读取后再编辑'}, 409)
        return result({'day': day, 'content': content, 'revision': revision + 1}, 201 if revision == 0 else 200)
