import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from flask import Flask
from sleepy_app.community.store import CommunityStore, CommunityValidationError, validate_comment_payload, CommunityBurstLimiter
from sleepy_app.community.moderation import ModerationResult
from sleepy_app.community.articles import ArticleCommentStore, register_article_comments


class ArticleCommentsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.manifest = self.path / 'manifest.json'
        self.article = {'id':'a_one','version':'v1','blocks':[{'id':'b_one','text':'可信原文'}]}
        self.manifest.write_text(json.dumps({'schema':1,'articles':[self.article]}), encoding='utf8')
        self.community = CommunityStore(str(self.path / 'db.sqlite3'))
        self.store = ArticleCommentStore(self.community, self.manifest)
        self.payload = {'nickname':'访客','email':'visitor@example.com','content':'讨论内容', 'version':'v1','block_id':'b_one'}

    def tearDown(self):
        self.tmp.cleanup()

    def create(self, **changes):
        payload = {**self.payload, **changes}
        context,parent=self.store.context('a_one',payload)
        return self.store.create(validate_comment_payload('about',payload),context,parent,'actor','owner','published','test')

    def test_drift_keeps_public_messages_without_an_article_manifest(self):
        app = Flask(__name__)
        register_article_comments(app, {'community_store': self.community})
        app.extensions['article_comments'].manifest_path = self.manifest
        self.manifest.unlink()
        for page, status in [('friends','published'), ('about','published'), ('about','pending')]:
            submission = validate_comment_payload(page, {**self.payload, 'content':'消息' * 60})
            self.community.create_comment(submission, 'author', status=status)
        items = app.test_client().get('/blog/community/drift').get_json()['items']
        self.assertEqual({x['page'] for x in items}, {'about', 'friends'})
        self.assertEqual(len(items), 2)
        for item in items:
            self.assertEqual(set(item), {'page', 'id', 'nickname', 'text', 'created_at'})
            self.assertEqual(len(item['text']), 96)

    def test_public_drift_never_uses_admin_or_owner_visibility(self):
        app = Flask(__name__)
        register_article_comments(app, {'community_store': self.community})
        app.extensions['article_comments'].manifest_path = self.manifest
        self.article['slug'] = 'test/article'
        self.manifest.write_text(json.dumps({'schema': 1, 'articles':[self.article]}), encoding='utf8')
        self.create(content='公开段评')
        self.create(content='待审核')
        self.create(content='投票讨论')
        with self.community._connect() as db:
            db.execute("UPDATE article_comments SET status='pending' WHERE id=2")
            db.execute("UPDATE article_comments SET block_id='poll:1' WHERE id=3")
            db.execute("CREATE TABLE diary_pages (day TEXT PRIMARY KEY, content TEXT)")
            db.executemany("INSERT INTO diary_pages VALUES(?,?)", [('2020-01-01','日记'),('2999-01-01','未来')])
            db.commit()
        def feed():
            result = app.test_client().get('/blog/community/drift', headers={'X-Admin-Secret':'example'})
            self.assertEqual(result.status_code, 200)
            return result.get_json()['items']
        entries = feed()
        self.assertEqual([v['text'] for v in entries], ['公开段评','日记'])
        self.assertEqual(set(entries[0]), {'id','article','slug','nickname','text','page','created_at'})
        self.article['encrypted'] = True
        self.manifest.write_text(json.dumps({'schema': 1, 'articles':[self.article]}), encoding='utf8')
        self.assertEqual([v['text'] for v in feed()], ['日记'])

    def test_drift_limits_sources_independently_and_projects_only_public_fields(self):
        from collections import Counter
        from unittest.mock import Mock
        recommendations = Mock()
        recommendations.list.return_value = [
            dict(category='book', user_name='访客', content='小王子', created_at='2026-01-10T00:00:00Z', city='秘密')
        ]
        app = Flask(__name__)
        register_article_comments(app, {'community_store': self.community, 'recommendation_store': recommendations})
        app.extensions['article_comments'].manifest_path = self.manifest
        self.article['slug'] = 'test/article'
        hidden = dict(self.article, id='hidden', encrypted=True)
        self.manifest.write_text(json.dumps({'schema': 1, 'articles':[self.article, hidden]}), encoding='utf8')
        self.create(block_id=None)
        self.create()
        self.community.create_comment(validate_comment_payload('friends', self.payload), 'actor', status='published')
        with self.community._connect() as db:
            for table, ident, copies in [('article_comments', 1, 51), ('article_comments', 2, 104),
                                         ('community_comments', 1, 31)]:
                cols = ','.join(r['name'] for r in db.execute(f'PRAGMA table_info({table})') if r['name'] != 'id')
                db.executemany(f'INSERT INTO {table} ({cols}) SELECT {cols} FROM {table} WHERE id=?',
                               [(ident,)] * copies)
            # The newest 251 published comments belong to a now-encrypted article.
            db.executemany("INSERT INTO article_comments SELECT NULL, 'hidden', " +
                           ','.join(r['name'] for r in db.execute("PRAGMA table_info(article_comments)")
                                    if r['name'] not in ('id','article_id')) +
                           " FROM article_comments WHERE id=?", [(1,)] * 251)
            db.execute("CREATE TABLE diary_pages (day TEXT PRIMARY KEY, content TEXT)")
            db.executemany("INSERT INTO diary_pages VALUES(?,?)",
                           [(f'2020-01-{n:02}', '开头。**第二句**！\n第三句？') for n in range(1, 32)])
            db.commit()
        items = app.test_client().get('/blog/community/drift').get_json()['items']
        self.assertEqual(Counter(x['page'] for x in items),
                         dict(article=50, paragraph=50, friends=30, diary=30, recommendation=1))
        self.assertEqual(next(x['sentences'] for x in items if x['page']=='diary'), ['开头。','第二句！','第三句？'])
        recommendations.list.assert_called_once_with(limit=30)
        self.assertEqual(items[-1], dict(page='recommendation', category='book', nickname='访客', text='小王子',
                                         created_at='2026-01-10T00:00:00Z'))

    def test_drift_recommendations_never_reveal_older_than_public_category_list(self):
        from sleepy_app.personal.recommendation_store import RecommendationStore
        recommendations = RecommendationStore(str(self.path / 'recommendations.sqlite3'))
        for n in range(12):
            recommendations.create('book', f'书{n}', '访客', '秘密')
        recommendations.create('music', '音乐', '访客', '秘密')
        app = Flask(__name__)
        register_article_comments(app, {'community_store': self.community, 'recommendation_store': recommendations})
        result = app.test_client().get('/blog/community/drift', headers={'X-Admin-Secret':'example'})
        self.assertEqual([x['text'] for x in result.get_json()['items']],
                         ['音乐'] + [f'书{n}' for n in range(11, 1, -1)])

    def test_drift_diary_samples_entire_page_and_handles_long_lines(self):
        from sleepy_app.community.drift import diary_sentences
        self.assertEqual(diary_sentences('![图](img.png) :smile: :laopu:happy-1: :unicode:2: https://example.org'), [])
        self.assertEqual(diary_sentences('长' * 50), ['长' * 24 + '…'])
        self.assertEqual(diary_sentences('长' * 50 + '，最后一句。'), ['最后一句。'])
        lines = diary_sentences(''.join(f'句子{n}。' for n in range(20)))
        self.assertEqual((len(lines), lines[0], lines[-1]), (8, '句子0。', '句子19。'))

    @mock.patch('sleepy_app.community.avatar_response.remote_photo', return_value=None)
    def test_article_avatar_receives_saved_website_and_qq_keeps_priority(self, remote):
        app = Flask(__name__)
        register_article_comments(app, {
            'community_store': self.community,
        })
        app.extensions['article_comments'].manifest_path = self.manifest
        client = app.test_client()
        ident = self.create(website='https://github.com/octocat')
        response = client.get(f'/blog/community/articles/a_one/avatar/{ident}')
        remote.assert_called_once_with(self.payload['email'], 'https://github.com/octocat')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'image/svg+xml')
        ident = self.create(email='12345678@qq.com')
        self.assertEqual(client.get(f'/blog/community/articles/a_one/avatar/{ident}').status_code, 302)
        self.assertEqual(client.get(f'/blog/community/articles/a_one/avatar/{ident}?fallback=1').mimetype, 'image/svg+xml')
        self.assertEqual(remote.call_count, 1)

    def test_public_totals_batch_includes_replies_and_excludes_moderated(self):
        self.article['slug'] = 'nested/post'
        self.manifest.write_text(json.dumps({'schema': 1, 'articles': [self.article]}), encoding='utf8')
        root = self.create()
        self.create(parent_id=root)
        pending = self.create()
        self.store.manage('a_one', pending, 'pending')
        self.assertEqual(self.store.get_public_totals_by_slug(['nested/post', 'unknown']),
                         {'nested/post': 2, 'unknown': None})
        self.manifest.unlink()
        with self.assertRaises(CommunityValidationError):
            self.store.get_public_totals_by_slug(['nested/post'])

    def test_article_count_batch_is_public_bounded_and_zero_aware(self):
        articles = [self.article, {'id': 'a_empty'}, {'id': 'hidden', 'draft': True},
                    {'id': 'secret', 'encrypted': True}]
        self.manifest.write_text(json.dumps({'schema': 1, 'articles': articles}), encoding='utf8')
        root = self.create()
        self.create(parent_id=root)
        self.store.manage('a_one', self.create(), 'pending')
        app = Flask(__name__)
        register_article_comments(app, {'community_store': self.community})
        app.extensions['article_comments'].manifest_path = self.manifest
        client = app.test_client()
        url = '/blog/community/articles/comment-counts'
        res = client.post(url, json={'articleIds': ['a_one', 'missing', 'a_one', 'a_empty', 'hidden', 'secret']})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {'success': True, 'counts': {'a_one': 2, 'a_empty': 0}})
        self.assertEqual(self.store.listing('a_one')['count'], res.get_json()['counts']['a_one'])
        for bad in ([], {}, {'articleIds': []}, {'articleIds': 'a_one'}, {'articleIds': [[]]},
                    {'articleIds': ['a'] * 33}, {'articleIds': [None]}, {'articleIds': ['a' * 129]}):
            self.assertEqual(client.post(url, json=bad).status_code, 400)
        self.assertEqual(client.post(url, data='{' * 2000, content_type='application/json').status_code, 400)
        self.assertEqual(client.post(url, data='a' * 8193, content_type='application/json').status_code, 413)
        self.manifest.write_text('[]', encoding='utf8')
        self.assertEqual(client.post(url, json={'articleIds': ['a_one']}).status_code, 503)
        self.manifest.unlink()
        self.assertEqual(client.post(url, json={'articleIds': ['a_one']}).status_code, 503)

    def test_batch_reply_metadata_preserves_nested_targets_and_visibility(self):
        root = self.create(nickname='root')
        reply = self.create(nickname='first', parent_id=root)
        self.create(nickname='second', parent_id=reply)
        self.store.manage('a_one', self.create(parent_id=root), 'pending')
        other = self.create()
        for admin, count in ((False, 2), (True, 3)):
            listing = self.store.listing('a_one', admin=admin)
            self.assertEqual([(item['id'], item['reply_count']) for item in listing['comments']],
                             [(other, 0), (root, count)])
        children = self.store.listing('a_one', root=root)['comments']
        self.assertEqual([item['reply_to_name'] for item in children], ['root', 'first'])

    def test_trusted_quote_and_room_isolation(self):
        self.create(quote='伪造原文')
        result=self.store.listing('a_one')
        self.assertEqual(result['comments'][0]['quote'],'可信原文')
        self.assertEqual(result['counts'],{'b_one':1})
        self.assertNotIn('email',result['comments'][0])
        self.assertEqual(self.community.list_public_comments('about'),[])

    def test_replies_inherit_context_and_old_quote_survives(self):
        root=self.create()
        self.create(parent_id=root,block_id='forged')
        self.article.update(version='v2',blocks=[])
        self.manifest.write_text(json.dumps({'schema':1,'articles':[self.article]}),encoding='utf8')
        result=self.store.listing('a_one')
        self.assertEqual(result['comments'][0]['quote'],'可信原文')
        self.assertEqual(result['comments'][0]['reply_count'],1)
        replies=self.store.listing('a_one',root=root)
        self.assertEqual(replies['comments'][0]['block_id'],'b_one')
        self.assertEqual(replies['comments'][0]['quote'],'可信原文')
        self.assertEqual(replies['comments'][0]['reply_to_name'],'访客')
        self.assertEqual(result['count'],2)

    def test_stale_forged_unknown_and_draft_rejected(self):
        for patch in ({'version':'old'},{'block_id':'fake'}):
            with self.assertRaises(CommunityValidationError):self.create(**patch)
        with self.assertRaises(CommunityValidationError):self.store.article('not-published')
        self.article['draft']=True
        self.manifest.write_text(json.dumps({'schema':1,'articles':[self.article]}),encoding='utf8')
        with self.assertRaises(CommunityValidationError):self.store.article('a_one')

    def test_root_pagination_and_counts_not_page_length(self):
        for i in range(23):self.create(content=f'留言{i}')
        first=self.store.listing('a_one')
        second=self.store.listing('a_one',before=first['next_before'])
        self.assertEqual(first['count'],23)
        self.assertEqual(len(first['comments']),20)
        self.assertEqual(len(second['comments']),3)
        self.assertFalse(set(c['id'] for c in first['comments']) & set(c['id'] for c in second['comments']))

    def test_moderation_visibility_and_cross_article_reply(self):
        root=self.create()
        self.create(parent_id=root)
        self.store.manage('a_one',root,'rejected')
        self.assertEqual(self.store.listing('a_one')['count'],0)
        self.assertEqual(self.store.listing('a_one')['comments'],[])
        self.assertEqual(len(self.store.listing('a_one',admin=True)['comments']),1)
        with self.assertRaises(CommunityValidationError):self.create(parent_id=root)

    def test_deleted_comments_are_not_public_placeholders(self):
        root = self.create()
        reply = self.create(parent_id=root)
        self.store.manage('a_one', reply, 'deleted')
        self.assertEqual(self.store.listing('a_one', root=root)['comments'], [])
        self.assertEqual(self.store.listing('a_one')['comments'][0]['reply_count'], 0)
        self.store.manage('a_one', root, 'deleted')
        for options in ({}, {'block': 'b_one'}, {'owner': 'owner'}):
            result = self.store.listing('a_one', **options)
            self.assertEqual(result['comments'], [])
            self.assertEqual(result['count'], 0)
            self.assertIsNone(result['next_before'])
        with self.assertRaises(CommunityValidationError):
            self.store.listing('a_one', root=root)
        self.assertEqual(self.store.listing('a_one', admin=True)['comments'], [])
        with self.assertRaises(CommunityValidationError):
            self.store.listing('a_one', root=root, admin=True)

    def test_approval_requires_all_ancestors_published(self):
        root=self.create()
        middle=self.create(parent_id=root)
        leaf=self.create(parent_id=middle)
        self.store.manage('a_one',root,'rejected')
        for ident in (middle,leaf):
            with self.assertRaises(CommunityValidationError):self.store.manage('a_one',ident,'published')
        self.assertEqual(self.store.listing('a_one')['count'],0)
        self.store.manage('a_one',root,'published')
        with self.assertRaises(CommunityValidationError):self.store.manage('a_one',leaf,'published')
        self.store.manage('a_one',middle,'published')
        self.store.manage('a_one',leaf,'published')
        self.assertEqual(self.store.listing('a_one')['count'],3)
        self.store.manage('a_one',middle,'deleted')
        with self.assertRaises(CommunityValidationError):self.store.manage('a_one',leaf,'published')

    def test_history_truncation_keeps_recent_comments(self):
        from sleepy_app.community.moderation import CommentModerationService
        from unittest.mock import patch
        for i in range(23):self.create(content=f'留言{i:02d} '+('内容'*350))
        history=self.store.history('actor')
        self.assertEqual(len(history),20)
        self.assertTrue(history[0]['content'].startswith('留言03'))
        self.assertTrue(history[-1]['content'].startswith('留言22'))
        with patch.dict('os.environ',{'SLEEPY_COMMENT_HISTORY_CHARS':'2000'}):
            result=CommentModerationService._history_payload(page='article:a_one',nickname='访客',content='新评论',reply_to_name='',history=history)
        self.assertTrue(result['same_email_history']['truncated'])
        self.assertTrue(result['same_email_history']['items'][-1]['content'].startswith('留言22'))

    def test_route_uses_existing_identity_moderation_and_quota(self):
        from flask import request
        class Moderator:
            def moderate(self,**kwargs):return ModerationResult('review','test','test')
        app=Flask(__name__)
        services={'community_store':self.community,'verify_admin_secret':lambda:request.headers.get('X-Admin-Secret')=='test-admin',
                  'get_community_owner_hash':lambda r:r.headers.get('X-Community-Identity',''),
                  'get_community_actor_hash':lambda email:'actor','get_community_rate_limit_keys':lambda r:('ip','client'),
                  'community_comment_limiter':CommunityBurstLimiter(30),'comment_moderator':Moderator()}
        register_article_comments(app,services)
        app.extensions['article_comments'].manifest_path=self.manifest
        client=app.test_client()
        url='/blog/community/articles/a_one/comments'
        result=client.post(url,json=self.payload,headers={'X-Community-Identity':'shared-cookie-token'}).get_json()
        self.assertEqual(result['status'],'pending')
        self.assertEqual(client.get(url).get_json()['comments'],[])
        admin={'X-Admin-Secret':'test-admin'}
        self.assertEqual(client.get(url,headers={'X-Admin-Secret':'wrong'}).status_code,401)
        self.assertEqual(client.patch(url+'/'+str(result['id']),json={'status':'published'},headers=admin).status_code,200)
        public=client.get(url,headers={'X-Community-Identity':'shared-cookie-token'}).get_json()
        self.assertTrue(public['comments'][0]['owned'])
        self.assertEqual(client.get(url+'?before=oops').status_code,400)
        self.assertEqual(client.delete(url+'/'+str(result['id'])).status_code,401)
        self.assertEqual(client.post(url,data='x'*8193,content_type='application/json').status_code,413)
        self.assertEqual(client.post(url,json={**self.payload,'parent_id':[]}).status_code,400)
        for parent in (10**100,1.5,True,{},'1.5','-1'):
            with self.subTest(parent=parent):
                self.assertEqual(client.post(url,json={**self.payload,'parent_id':parent}).status_code,400)
        for body in ([1],{'status':[]},{'status':{}},None):
            with self.subTest(body=body):
                self.assertEqual(client.patch(url+'/'+str(result['id']),json=body,headers=admin).status_code,400)
        for method in ('patch','delete'):
            self.assertEqual(getattr(client,method)(url+'/'+str(10**100),json={'status':'published'},headers=admin).status_code,400)
        self.assertEqual(client.get('/blog/community/articles/a_one/avatar/'+str(10**100)).status_code,404)

    def test_moderation_receives_merged_history_in_time_order(self):
        from unittest.mock import patch
        captured=[]
        class Moderator:
            def moderate(self,**kwargs):
                captured.extend(kwargs['history'])
                return ModerationResult('review','test','test')
        self.create(content='文章旧留言')
        app=Flask(__name__)
        services={'community_store':self.community,'verify_admin_secret':lambda:False,
                  'get_community_owner_hash':lambda r:'owner','get_community_actor_hash':lambda email:'actor',
                  'get_community_rate_limit_keys':lambda r:('ip','client'),
                  'community_comment_limiter':CommunityBurstLimiter(30),'comment_moderator':Moderator()}
        register_article_comments(app,services)
        app.extensions['article_comments'].manifest_path=self.manifest
        room_history=[{'content':'未来旧群聊','status':'published','created_at':'2099-01-01T00:00:00+00:00'},
                      {'content':'过去旧群聊','status':'published','created_at':'2000-01-01T00:00:00+00:00'}]
        with patch.object(self.community,'actor_history',return_value=room_history):
            response=app.test_client().post('/blog/community/articles/a_one/comments',json=self.payload)
        self.assertEqual(response.status_code,200)
        self.assertEqual([h['content'] for h in captured],['过去旧群聊','文章旧留言','未来旧群聊'])

if __name__=='__main__':unittest.main()
