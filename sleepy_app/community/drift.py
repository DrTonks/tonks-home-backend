"""Public excerpts for the collapsed homepage, independent of viewer privileges."""
import logging
import re
import sqlite3

from sleepy_app.community.store import CommunityValidationError
from sleepy_app.personal.diary import today


def diary_sentences(content):
    """Prefer short, intact sentences. Sample across a long page, not just the lead."""
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)|https?://\S+|:[\w-]+:', '', content)
    text = re.sub(r'[*~_\x60#]', '', text)
    parts = re.split(r'(?<=[。！？!?；;])(?=[^。！？!?；;”」])|[\r\n]+', text)
    lines = list(dict.fromkeys(' '.join(p.split()) for p in parts if re.search(r'\w', p)))
    short = [p for p in lines if len(p) <= 24]
    if not short:
        short = [p[:24] + '…' for p in lines]
    if len(short) > 8:
        short = [short[i * (len(short) - 1) // 7] for i in range(8)]
    return short


def public_excerpts(store, recommendations):
    store.initialize()
    try:
        articles = store._load_articles()
    except CommunityValidationError:
        articles = {}

    with store.community._connect() as db:
        items = [dict(row) for row in db.execute("""
            SELECT id,page,nickname,substr(content,1,96) AS text,created_at
            FROM community_comments
            WHERE status='published' AND parent_id IS NULL AND page IN ('about','friends')
            ORDER BY id DESC LIMIT 30""")]
        public = {ident: article['slug'] for ident, article in articles.items()
                  if article.get('slug') and not article.get('draft') and not article.get('encrypted')}
        placeholders = ','.join('?' for _ in public)
        # Independent quotas keep a busy paragraph thread from crowding out articles.
        for page, condition in [('article', 'block_id IS NULL'),
                                ('paragraph', "block_id IS NOT NULL AND block_id NOT LIKE 'poll:%'")]:
            if not public:
                break
            rows = db.execute(f"""
                SELECT id,article_id,nickname,substr(content,1,96) AS text,created_at
                FROM article_comments
                WHERE status='published' AND parent_id IS NULL AND {condition}
                    AND article_id IN ({placeholders})
                ORDER BY id DESC LIMIT 50""", tuple(public))
            for row in rows:
                items.append(dict(id=row['id'], article=row['article_id'], slug=public[row['article_id']],
                                  nickname=row['nickname'], text=row['text'],
                                  created_at=row['created_at'], page=page))

        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='diary_pages'").fetchone():
            for row in db.execute("SELECT day,content FROM diary_pages WHERE day<=? ORDER BY day DESC LIMIT 30",
                                  (today(),)):
                sentences = diary_sentences(row['content'])
                if sentences:
                    items.append(dict(page='diary', day=row['day'], text=sentences[0], sentences=sentences))

    if recommendations is not None:
        try:
            for row in recommendations.list(limit=30):
                items.append(dict(page='recommendation', nickname=row['user_name'],
                                  text=row['content'][:96], created_at=row['created_at']))
        except sqlite3.Error:
            logging.getLogger(__name__).warning("Recommendation excerpts unavailable", exc_info=True)
    return items
