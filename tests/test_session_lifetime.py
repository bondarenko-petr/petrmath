import hashlib
import time
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
import accounts
from main import app
from tests import test_accounts as account_tests
from tests import test_lessons


class SessionLifetimeTests(unittest.TestCase):
    setUp = account_tests.AccountTests.setUp
    tearDown = account_tests.AccountTests.tearDown
    post = account_tests.AccountTests.post

    def login(self):
        response = self.post('login', self.data)
        self.assertEqual(response.status_code, 200)
        token = self.client.cookies.get(accounts.COOKIE)
        return token, {'Cookie': accounts.COOKIE+'='+token, **self.headers}

    def state(self, token):
        with accounts.database() as (c,p):
            c.execute('SELECT s.expires_at,a.* FROM sessions s JOIN session_activity a ON s.token_hash=a.token_hash WHERE s.token_hash=?',
                      (hashlib.sha256(token.encode()).hexdigest(),))
            return dict(c.fetchone())

    def test_activity_renews_server_and_cookie_without_changing_token(self):
        token,headers=self.login();old=self.state(token)
        with patch('accounts.time.time',return_value=old['expires_at']-60):
            response=self.client.post('/api/auth/session/activity',json={'active':True},headers=headers)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['expires_at'],old['expires_at']-60+accounts.TTL)
            self.assertIn('Max-Age=604800',response.headers['set-cookie'])
            self.assertEqual(self.client.cookies.get(accounts.COOKIE),token)
            self.assertEqual(response.json()['absolute_expires_at'],old['absolute_expires_at'])
        self.assertGreater(self.state(token)['expires_at'],old['expires_at'])

    def test_background_requests_and_reads_do_not_extend_session(self):
        token,headers=self.login();old=self.state(token)
        with patch('accounts.time.time',return_value=old['created_at']+3600):
            self.assertEqual(self.client.get('/api/auth/me',headers=headers).status_code,200)
            response=self.client.post('/api/auth/session/activity',json={'active':False},headers=headers)
            self.assertEqual(response.json()['expires_at'],old['expires_at'])
        self.assertEqual(self.state(token)['last_activity_at'],old['last_activity_at'])

    def test_short_requests_are_throttled_and_limits_enforced(self):
        token,headers=self.login();old=self.state(token)
        for elapsed in [1,100,299]:
            with patch('accounts.time.time',return_value=old['created_at']+elapsed):
                self.assertEqual(self.client.post('/api/auth/session/activity',json={'active':True},headers=headers).json()['expires_at'],old['expires_at'])
        for elapsed,reason in [(accounts.TTL+1,'idle_expired'),(30*86400+1,'absolute_expired')]:
            with patch('accounts.time.time',return_value=old['created_at']+elapsed):
                response=self.client.post('/api/auth/session/activity',json={'active':True},headers=headers)
                self.assertEqual(response.status_code,401)
                self.assertEqual(response.headers['x-session-reason'],reason)
                self.assertNotIn('set-cookie',response.headers)

    def test_renewal_never_crosses_absolute_deadline(self):
        token,headers=self.login();old=self.state(token)
        now=old['absolute_expires_at']-300
        with accounts.database() as(c,p):c.execute('UPDATE sessions SET expires_at=?',(now+120,))
        with patch('accounts.time.time',return_value=now):
            response=self.client.post('/api/auth/session/activity',json={'active':True},headers=headers)
            self.assertEqual(response.json()['expires_at'],old['absolute_expires_at'])
            self.assertIn('Max-Age=300',response.headers['set-cookie'])

    def test_legacy_session_migrates_without_changing_original_login_date(self):
        token,headers=self.login();old=self.state(token)
        with accounts.database() as(c,p):c.execute('DELETE FROM session_activity')
        with patch('accounts.time.time',return_value=old['created_at']+3600):
            self.assertEqual(self.client.post('/api/auth/session/activity',json={'active':True},headers=headers).status_code,200)
        new=self.state(token)
        self.assertEqual(new['created_at'],old['created_at'])
        self.assertEqual(new['absolute_expires_at'],old['absolute_expires_at'])

    def test_two_devices_logout_and_logout_all(self):
        token,headers=self.login();other=TestClient(app)
        self.assertEqual(other.post('/api/auth/login',json=self.data,headers=self.headers).status_code,200)
        other.post('/api/auth/logout',json={},headers=self.headers)
        self.assertEqual(self.client.get('/api/auth/me').status_code,200)
        other.post('/api/auth/login',json=self.data,headers=self.headers)
        self.assertEqual(self.client.post('/api/auth/logout-all',json={},headers=self.headers).status_code,200)
        self.assertEqual(other.get('/api/auth/me').status_code,401)
        self.assertEqual(self.client.post('/api/auth/session/activity',json={'active':True},headers=headers).status_code,401)
        with accounts.database() as(c,p):
            c.execute('SELECT COUNT(*) AS n FROM session_activity');self.assertEqual(c.fetchone()['n'],0)

    def test_manual_reauthentication_and_csrf(self):
        token,headers=self.login();old=self.state(token)
        payload={**self.data,'expected_user_id':self.id}
        self.assertEqual(self.client.post('/api/auth/session/activity',json={'active':True}).status_code,403)
        self.assertEqual(self.client.post('/api/auth/session/reauthenticate',json=payload|{'expected_user_id':self.id+1},headers=headers).status_code,401)
        with patch('accounts.time.time',return_value=old['expires_at']+60):
            response=self.client.post('/api/auth/session/reauthenticate',json=payload,headers=headers)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(self.client.get('/api/auth/me').status_code,200)
        self.assertNotEqual(token,self.client.cookies.get(accounts.COOKIE))
        self.assertEqual(self.client.get('/api/auth/me',headers=headers).status_code,401)

    def test_cookie_is_host_only_secure_and_http_only(self):
        import os
        with patch.dict(os.environ, {'COOKIE_SECURE':'true'}):
            response=self.post('login',self.data)
        cookie=response.headers['set-cookie']
        self.assertIn('Secure',cookie)
        self.assertIn('HttpOnly',cookie)
        self.assertIn('SameSite=lax',cookie)
        self.assertIn('Path=/',cookie)
        self.assertNotIn('Domain=',cookie)

    def test_session_diagnostics_never_log_cookie_or_hash(self):
        token,headers=self.login()
        with accounts.database() as(c,p):c.execute('DELETE FROM sessions')
        with self.assertLogs('petrmath.auth',level='INFO') as captured:
            self.assertEqual(self.client.get('/api/auth/session',headers=headers).status_code,401)
        messages=' '.join(captured.output)
        self.assertIn('revoked_or_unknown',messages)
        self.assertNotIn(token,messages)
        self.assertNotIn(hashlib.sha256(token.encode()).hexdigest(),messages)


class SessionLessonTests(unittest.TestCase):
    setUp=test_lessons.LessonTests.setUp
    tearDown=test_lessons.LessonTests.tearDown
    post=test_lessons.LessonTests.post
    create=test_lessons.LessonTests.create

    def test_prepare_warns_before_absolute_limit_and_call_counts_only_during_lesson(self):
        lesson_id=self.create().json()['ids'][0]
        token=self.client.cookies.get(accounts.COOKIE);hashed=hashlib.sha256(token.encode()).hexdigest();now=int(time.time())
        with accounts.database() as(c,p):
            c.execute('UPDATE lessons SET starts_at=?,ends_at=? WHERE id=?',(now-60,now+3600,lesson_id))
            c.execute('UPDATE session_activity SET last_activity_at=?,absolute_expires_at=? WHERE token_hash=?',(now-3600,now+1200,hashed))
        path='/api/auth/session/activity'
        response=self.client.post(path,json={'lesson_id':lesson_id,'prepare':True},headers=self.headers)
        self.assertEqual(response.status_code,409)
        self.assertEqual(response.headers['x-session-reason'],'reauth_required')
        with accounts.database() as(c,p):c.execute('UPDATE session_activity SET absolute_expires_at=? WHERE token_hash=?',(now+86400,hashed))
        response=self.client.post(path,json={'lesson_id':lesson_id,'in_call':True},headers=self.headers)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['expires_at'],now+86400)
        with accounts.database() as(c,p):
            c.execute('UPDATE sessions SET expires_at=?',(now+1000,))
            c.execute('UPDATE session_activity SET last_activity_at=?',(now-3600,))
            c.execute('UPDATE lessons SET ends_at=? WHERE id=?',(now-1,lesson_id))
        response=self.client.post(path,json={'lesson_id':lesson_id,'in_call':True},headers=self.headers)
        self.assertEqual(response.json()['expires_at'],now+1000)

    def test_other_student_cannot_use_lesson_activity(self):
        lesson_id=self.create().json()['ids'][0]
        from tests.test_accounts import seed_user
        seed_user('Other','outsider','Outsider password 2026!')
        self.post('logout',{});self.post('login',{'username':'outsider','password':'Outsider password 2026!'})
        self.assertEqual(self.client.post('/api/auth/session/activity',json={'lesson_id':lesson_id,'prepare':True},headers=self.headers).status_code,404)


class ExpiredBoardShellTests(unittest.TestCase):
    def test_expired_session_can_load_login_shell_but_not_private_scene(self):
        import tempfile
        from pathlib import Path
        from fastapi import HTTPException
        from starlette.websockets import WebSocketDisconnect
        from board.app import create_app, atomic
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);static=root/'static';static.mkdir()
            (static/'index.html').write_text('<div id="root"></div>')
            room='a'*48
            atomic(root/'boards'/room/'scene.json',{'elements':[],'background':'#ffffff','revision':0,'created':int(time.time())})
            def deny(*args):raise HTTPException(401,'Expired')
            client=TestClient(create_app(root/'boards','http://testserver',static,lesson_access=deny))
            self.assertEqual(client.get('/room/'+room).status_code,200)
            self.assertEqual(client.get('/api/rooms/'+room+'/snapshot').status_code,401)
            with self.assertRaises(WebSocketDisconnect) as error:
                with client.websocket_connect('/ws/'+room):pass
            self.assertEqual(error.exception.code,1008)
