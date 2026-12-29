# -*- coding: utf-8 -*-

from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from hashlib import pbkdf2_hmac
from http.client import HTTPConnection
from io import BytesIO
from os import listdir, remove
from os.path import dirname, exists, join
from socket import create_server
from sqlite3 import connect
from threading import Event, Semaphore, Thread
from time import sleep
from typing import Dict, Tuple
from unittest.mock import patch

from backend.base.custom_exceptions import InvalidDatabaseFile
from backend.base.definitions import Constants
from backend.internals.db import get_db
from backend.internals.db_backup_import import (create_database_copy,
                                                get_upload_filepath,
                                                remove_db_uploads,
                                                validate_db_file)
from backend.internals.server import Server, WebSocket
from backend.internals.settings import Settings

from ..app_case import PASSWORD, USERNAME, AppTestCase


class SetupTests(AppTestCase):
    def test_everything_refused_until_setup(self):
        public = self.call('GET', '/public')
        self.assertEqual(public.status_code, 200)
        self.assertTrue(public.json['result']['setup_required'])
        self.assertNotIn(self.initial_api_key, public.text)

        response = self.call('POST', '/auth', json={})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json['error'], 'SetupRequired')
        self.assertNotIn(self.initial_api_key, response.text)

        for endpoint in ('/settings', '/volumes', '/system/logs'):
            response = self.call('GET', endpoint, self.initial_api_key)
            self.assertEqual(response.status_code, 401)

    def test_every_endpoint_needs_key(self):
        self.setup_auth()
        checked = 0
        for rule in self.app.url_map.iter_rules():
            if (
                not rule.endpoint.startswith('api.')
                or rule.endpoint in (
                    'api.api_public', 'api.api_auth', 'api.api_auth_setup'
                )
            ):
                continue
            url = rule.build({a: 1 for a in rule.arguments})
            assert url is not None
            for method in (rule.methods or set()) - {'HEAD', 'OPTIONS'}:
                with self.subTest(rule.rule, method=method):
                    checked += 1
                    self.assertEqual(
                        self.client.open(url[1], method=method).status_code,
                        401
                    )
        self.assertGreater(checked, 50)

    def test_setup_once(self):
        api_key = self.setup_auth()
        self.assertNotEqual(api_key, self.initial_api_key)
        self.assertEqual(len(api_key), 32)
        self.assertEqual(self.call('GET', '/settings', api_key).status_code, 200)
        self.assertEqual(
            self.call('GET', '/settings', self.initial_api_key).status_code, 401
        )

        response = self.call('POST', '/auth/setup', json={
            'username': 'other', 'password': 'another password'
        })
        self.assertEqual(response.status_code, 403)

    def test_setup_input(self):
        for body in (
            {'username': 'a', 'password': 'short'},
            {'username': 'a', 'password': ''},
            {'username': 1, 'password': PASSWORD},
            {'password': [PASSWORD]},
            {'password': PASSWORD, 'regenerate_api_key': 'no'},
            []
        ):
            with self.subTest(body):
                self.assertEqual(
                    self.call('POST', '/auth/setup', json=body).status_code,
                    400
                )

    def test_keep_api_key(self):
        response = self.call('POST', '/auth/setup', json={
            'username': '', 'password': PASSWORD, 'regenerate_api_key': False
        })
        self.assertEqual(response.json['result']['api_key'], self.initial_api_key)


class LoginTests(AppTestCase):
    def login(self, username, password, **kwargs):
        return self.call('POST', '/auth', json={
            'username': username, 'password': password
        }, **kwargs)

    def test_login(self):
        api_key = self.setup_auth()
        for username, password in (
            (USERNAME, 'wrong'), ('wrong', PASSWORD), ('', PASSWORD),
            (USERNAME, '')
        ):
            response = self.login(username, password)
            self.assertEqual(response.status_code, 401)
            self.assertNotIn(api_key, response.text)

        response = self.login(USERNAME, PASSWORD)
        self.assertEqual(response.json['result']['api_key'], api_key)

    def test_rate_limit(self):
        self.setup_auth()
        for _ in range(Constants.LOGIN_MAX_ATTEMPTS):
            self.assertEqual(self.login(USERNAME, 'wrong').status_code, 401)

        # Also not with the correct password, or by claiming another address
        for headers in ({}, {'X-Forwarded-For': '203.0.113.7'}):
            response = self.login(USERNAME, PASSWORD, headers=headers)
            self.assertEqual(response.status_code, 429)
            self.assertGreater(response.json['result']['retry_after'], 0)

        response = self.login(
            USERNAME, PASSWORD, environ_overrides={'REMOTE_ADDR': '192.0.2.9'}
        )
        self.assertEqual(response.status_code, 200)

    def test_shared_address(self):
        "Someone else with the same address can't lock out the owner"
        self.setup_auth()
        self.assertEqual(self.login(USERNAME, PASSWORD).status_code, 200)
        attacker = self.app.test_client()

        def attack(username: str) -> int:
            return attacker.post(f'{Constants.API_PREFIX}/auth', json={
                'username': username, 'password': 'wrong'
            }).status_code

        for _ in range(Constants.LOGIN_MAX_ATTEMPTS):
            self.assertEqual(attack(USERNAME), 401)
        self.assertEqual(attack(USERNAME), 429)
        # The browser is recognised
        self.assertEqual(self.login(USERNAME, PASSWORD).status_code, 200)

        # A new browser only has to wait for a moment
        response = attacker.post(f'{Constants.API_PREFIX}/auth', json={
            'username': USERNAME, 'password': PASSWORD
        })
        self.assertLessEqual(
            response.json['result']['retry_after'], Constants.LOGIN_SLOWDOWN
        )

    def test_device_cookie_gives_no_access(self):
        self.setup_auth()
        response = self.login(USERNAME, PASSWORD)
        cookie = response.headers['Set-Cookie']
        for attribute in ('HttpOnly', 'SameSite=Strict', 'Path=/api/auth'):
            self.assertIn(attribute, cookie)
        self.assertEqual(self.login(USERNAME, 'wrong').status_code, 401)
        self.assertEqual(self.call('GET', '/settings').status_code, 401)
        for _ in range(Constants.LOGIN_MAX_ATTEMPTS):
            response = self.login(USERNAME, 'wrong')
        self.assertEqual(response.status_code, 429)

    def test_only_access_stops_revert(self):
        api_key = self.setup_auth()
        with patch(
            'frontend.api.StartTypeHandlers.diffuse_timer'
        ) as diffuse_timer:
            self.call('GET', '/public')
            self.call('GET', '/settings')
            self.call('POST', '/auth', json={})
            self.call('POST', '/auth/setup', json={})
            self.login(USERNAME, 'wrong')
            diffuse_timer.assert_not_called()

            self.login(USERNAME, PASSWORD)
            self.assertEqual(diffuse_timer.call_count, 2)
            self.call('GET', '/settings', api_key)
            self.assertEqual(diffuse_timer.call_count, 4)

    def test_old_hash_is_accepted_and_replaced(self):
        "Hashes as created by Kapowarr"
        self.setup_auth()
        salt = b'0' * 32

        def old_hash(value: str) -> str:
            return urlsafe_b64encode(
                pbkdf2_hmac('sha256', value.encode(), salt, 100_000)
            ).decode()

        with self.app.app_context():
            Settings()._Settings__store({ # type: ignore
                'auth_salt': salt,
                'auth_username': old_hash(USERNAME),
                'auth_password': old_hash(PASSWORD)
            })

        self.assertEqual(self.login(USERNAME, 'wrong').status_code, 401)
        self.assertEqual(self.login(USERNAME, PASSWORD).status_code, 200)
        with self.app.app_context():
            sv = Settings().sv
            for value in (sv.auth_username, sv.auth_password):
                self.assertTrue(value.startswith('pbkdf2_sha256$600000$'))
        self.assertEqual(self.login(USERNAME, 'wrong').status_code, 401)
        self.assertEqual(self.login(USERNAME, PASSWORD).status_code, 200)

    def test_api_key(self):
        api_key = self.setup_auth()
        prefix = Constants.API_PREFIX
        self.assertEqual(self.call('GET', '/settings', api_key).status_code, 200)
        self.assertEqual(self.client.get(
            f'{prefix}/settings?api_key={api_key}'
        ).status_code, 200)
        for wrong in ('', 'abc', 'é', api_key[:-1], api_key.upper() + 'A'):
            self.assertEqual(
                self.client.get(
                    f'{prefix}/settings', query_string={'api_key': wrong}
                ).status_code,
                401
            )

        # Not accepted as cookie, so CSRF isn't possible
        self.client.set_cookie('api_key', api_key)
        self.assertEqual(self.call('GET', '/settings').status_code, 401)

        new = self.call('POST', '/settings/api_key', api_key)
        new_api_key = new.json['result']['api_key']
        self.assertNotEqual(new_api_key, api_key)
        self.assertEqual(self.call('GET', '/settings', api_key).status_code, 401)
        self.assertEqual(
            self.call('GET', '/settings', new_api_key).status_code, 200
        )

    def test_settings_do_not_leak_or_disable_password(self):
        api_key = self.setup_auth()
        settings = self.call('GET', '/settings', api_key)
        self.assertNotIn('pbkdf2', settings.text)
        self.assertNotIn('auth_salt', settings.json['result'])

        # Sending back what we got doesn't change the password
        with self.app.app_context():
            before = Settings().sv.auth_password
        for body in (
            {'auth_password': settings.json['result']['auth_password']},
            {'auth_password': ''}, {'auth_password': 'short'}
        ):
            self.call('PUT', '/settings', api_key, json=body)
            with self.app.app_context():
                self.assertEqual(Settings().sv.auth_password, before)

    def test_password_and_key_not_logged(self):
        with self.assertLogs('Inkwell', 'DEBUG') as logs:
            api_key = self.setup_auth()
            self.call('PUT', '/settings', api_key, json={
                'auth_password': 'new password 1', 'proxy_password': 'S3CRET'
            })
            self.login(USERNAME, 'new password 1')
        output = '\n'.join(logs.output)
        for secret in (api_key, PASSWORD, 'new password 1', 'S3CRET'):
            self.assertNotIn(secret, output)


class NoAuthTests(AppTestCase):
    env = {'INKWELL_ALLOW_NO_AUTH': '1'}

    def test_no_password_needed(self):
        self.assertFalse(
            self.call('GET', '/public').json['result']['setup_required']
        )
        response = self.call('POST', '/auth', json={})
        api_key = response.json['result']['api_key']
        self.assertEqual(self.call('GET', '/settings', api_key).status_code, 200)
        # The API key is still needed, against CSRF
        self.assertEqual(self.call('GET', '/settings').status_code, 401)


class ServerTests(AppTestCase):
    def test_headers_everywhere(self):
        for path in (
            '/', '/login', '/nonexistent', '/static/css/general.css',
            Constants.API_PREFIX + '/public', Constants.API_PREFIX + '/nope'
        ):
            with self.subTest(path), self.client.get(path) as response:
                self.assertIn(
                    "default-src 'self'",
                    response.headers['Content-Security-Policy']
                )
                self.assertEqual(
                    response.headers['X-Content-Type-Options'], 'nosniff'
                )
        self.assertEqual(
            self.call('GET', '/public').headers['Cache-Control'], 'no-store'
        )

    def test_body_size(self):
        api_key = self.setup_auth()
        with patch.dict(self.app.config, {'MAX_CONTENT_LENGTH': 100}):
            response = self.call(
                'PUT', '/settings', api_key,
                json={'proxy_host': 'a' * 200}
            )
        self.assertEqual(response.status_code, 413)

    def test_websocket(self):
        api_key = self.setup_auth()
        url = f'{Constants.API_PREFIX}/socket.io/?EIO=4&transport=polling'
        headers = {'X-Api-Key': api_key}
        response = self.client.get(
            url, headers={'Origin': 'http://evil.example', **headers}
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('Access-Control-Allow-Origin', response.headers)

        for key, accepted in ((api_key, True), ('wrong', False)):
            response = self.client.get(
                url, headers={'Origin': 'http://localhost', **headers}
            )
            self.assertEqual(response.status_code, 200)
            sid = response.text.split('"sid":"')[1].split('"')[0]
            self.client.post(
                f'{url}&sid={sid}', data=f'40{{"api_key":"{key}"}}',
                headers=headers
            )
            response = self.client.get(f'{url}&sid={sid}', headers=headers)
            self.assertEqual(response.text.startswith('40'), accepted)

    def test_websocket_needs_key(self):
        self.setup_auth()
        url = f'{Constants.API_PREFIX}/socket.io/?EIO=4&transport=polling'
        for suffix, headers in (
            ('', {}), ('', {'X-Api-Key': 'wrong'}), ('&api_key=wrong', {}),
            ('&sid=abc', {})
        ):
            for method in ('GET', 'POST'):
                response = self.client.open(
                    url + suffix, method=method, headers=headers
                )
                self.assertEqual(response.status_code, 401)
        self.assertEqual(WebSocket().client_count, 0)

    def test_new_key_disconnects_websockets(self):
        api_key = self.setup_auth()
        url = f'{Constants.API_PREFIX}/socket.io/?EIO=4&transport=polling'
        response = self.client.get(url, headers={'X-Api-Key': api_key})
        sid = response.text.split('"sid":"')[1].split('"')[0]
        self.assertEqual(WebSocket().client_count, 1)

        new = self.call('POST', '/settings/api_key', api_key)
        self.assertEqual(WebSocket().client_count, 0)
        for key, status in (
            (api_key, 401), (new.json['result']['api_key'], 400)
        ):
            response = self.client.get(
                f'{url}&sid={sid}', headers={'X-Api-Key': key}
            )
            self.assertEqual(response.status_code, status)

    def test_manual_searches_do_not_occupy_all_threads(self):
        api_key = self.setup_auth()
        finish = Event()
        started = Semaphore(0)

        def search(*_):
            started.release()
            finish.wait(10)
            return []

        def request() -> int:
            return self.app.test_client().get(
                f'{Constants.API_PREFIX}/volumes/1/manualsearch',
                headers={'X-Api-Key': api_key}
            ).status_code

        with patch('frontend.api.manual_search', search), \
                patch('frontend.api.Library.get_volume'), \
                ThreadPoolExecutor() as pool:
            running = [
                pool.submit(request)
                for _ in range(Constants.MAX_MANUAL_SEARCHES)
            ]
            try:
                for _ in running:
                    self.assertTrue(started.acquire(timeout=10))
                self.assertEqual(request(), 429)
            finally:
                finish.set()
            self.assertEqual({r.result() for r in running}, {200})
            self.assertEqual(request(), 200)

    def test_mass_assignment(self):
        api_key = self.setup_auth()
        root = join(self.folder, 'library')
        with self.app.app_context():
            cursor = get_db()
            cursor.execute(
                "INSERT INTO root_folders(id, folder) VALUES (1, ?);", (root,)
            )
            cursor.execute("""
                INSERT INTO volumes(
                    id, comicvine_id, title, root_folder, folder, description
                )
                VALUES (1, 1, 'A', 1, ?, '<p onclick="a">b</p><script>c</script>');
                """, (join(root, 'A'),)
            )
            cursor.connection.commit()

        for body in (
            {'folder': '/etc'}, {'id': 5}, {'volume_folder': '../../etc'},
            {'volume_folder': '/etc'}
        ):
            with self.subTest(body):
                response = self.call('PUT', '/volumes/1', api_key, json=body)
                self.assertEqual(response.status_code, 400)

        volume = self.call('GET', '/volumes/1', api_key).json['result']
        self.assertEqual(volume['folder'], join(root, 'A'))
        self.assertEqual(volume['description'], '<p>b</p>')

    def test_library_import_outside_root_folder(self):
        api_key = self.setup_auth()
        root = join(self.folder, 'library')
        with self.app.app_context():
            cursor = get_db()
            cursor.execute(
                "INSERT INTO root_folders(id, folder) VALUES (1, ?);", (root,)
            )
            cursor.connection.commit()

        for filepath in ('/etc/passwd', f'{root}/../secret.cbz'):
            response = self.call('POST', '/libraryimport', api_key, json=[
                {'id': 1, 'filepath': filepath}
            ])
            self.assertEqual(response.status_code, 400)

    def test_root_folder_with_database(self):
        api_key = self.setup_auth()
        for folder in (self.db_folder, self.folder):
            response = self.call(
                'POST', '/rootfolder', api_key, json={'folder': folder}
            )
            self.assertGreaterEqual(response.status_code, 400)


class LiveServerTests(AppTestCase):
    "Against the actual webserver"

    def setUp(self) -> None:
        super().setUp()
        self.api_key = self.setup_auth()
        with create_server(('127.0.0.1', 0)) as s:
            self.port = s.getsockname()[1]

        server = Server()
        original_app = server.app.wsgi_app
        self.addCleanup(setattr, server.app, 'wsgi_app', original_app)
        thread = Thread(target=server.run, args=('127.0.0.1', self.port, ''))
        thread.start()

        def stop() -> None:
            with patch('builtins.print'):
                server._Server__trigger_server_shutdown() # type: ignore
            thread.join()

        self.addCleanup(stop)
        for _ in range(100):
            try:
                self.connect().close()
                return
            except OSError:
                sleep(0.05)

    def connect(self) -> HTTPConnection:
        connection = HTTPConnection('127.0.0.1', self.port, timeout=5)
        connection.connect()
        self.addCleanup(connection.close)
        return connection

    def request(self, method: str, path: str, **kwargs) -> Tuple[int, str]:
        connection = self.connect()
        with suppress(ConnectionError):
            # A refusal closes the connection, even if still being sent to.
            # The response is available nonetheless.
            connection.request(method, Constants.API_PREFIX + path, **kwargs)
        response = connection.getresponse()
        return response.status, response.read().decode()

    def poll(self, headers: Dict[str, str]) -> int:
        "Connect to the websocket and wait for events, without waiting on that"
        path = '/socket.io/?EIO=4&transport=polling'
        status, body = self.request('GET', path, headers=headers)
        if status == 200:
            sid = body.split('"sid":"')[1].split('"')[0]
            self.connect().request(
                'GET', f'{Constants.API_PREFIX}{path}&sid={sid}',
                headers=headers
            )
        return status

    def test_polls_do_not_occupy_all_threads(self):
        amount = Constants.HOSTING_THREADS + 5
        self.assertEqual({self.poll({}) for _ in range(amount)}, {401})
        self.assertEqual(self.request('GET', '/public')[0], 200)

        headers = {'X-Api-Key': self.api_key}
        results = [self.poll(headers) for _ in range(amount)]
        allowed = Constants.WS_MAX_CLIENTS
        self.assertEqual(results[:allowed], [200] * allowed)
        self.assertEqual(set(results[allowed:]), {503})
        self.assertEqual(self.request('GET', '/public')[0], 200)

        # Makes room again, and lets the waiting requests end
        WebSocket().disconnect_all()
        self.assertEqual(self.poll(headers), 200)
        WebSocket().disconnect_all()

    def send_body(self, size: int, headers: Dict[str, str]) -> int:
        "Get the response after sending only the headers"
        connection = self.connect()
        connection.putrequest('POST', f'{Constants.API_PREFIX}/settings')
        for key, value in {'Content-Length': str(size), **headers}.items():
            connection.putheader(key, value)
        connection.endheaders()
        return connection.getresponse().status

    def test_large_body_is_refused_upfront(self):
        maximum = Constants.MAX_REQUEST_SIZE
        headers = {'X-Api-Key': self.api_key}
        self.assertEqual(self.send_body(200 * 1024 ** 2, {}), 413)
        self.assertEqual(self.send_body(maximum, {'X-Api-Key': 'x'}), 413)
        self.assertEqual(self.send_body(maximum + 1, headers), 413)

        limit = Constants.MAX_UNAUTHENTICATED_REQUEST_SIZE
        for size, sent_headers, status in (
            (limit, {}, 401), (limit + 1, {}, 413), (maximum, headers, 400)
        ):
            self.assertEqual(self.request(
                'POST', '/system/tasks', body=b' ' * size,
                headers={'Content-Type': 'application/json', **sent_headers}
            )[0], status)

    def test_large_chunked_body_is_refused(self):
        self.assertEqual(self.request(
            'POST', '/settings',
            body=iter([b' ' * 40_000] * 2), encode_chunked=True,
            headers={'Transfer-Encoding': 'chunked'}
        )[0], 413)


class DatabaseTests(AppTestCase):
    def upload(self, api_key: str, content: bytes, filename='a.db'):
        return self.call(
            'POST', '/system/database', api_key,
            data={
                'file': (BytesIO(content), filename),
                'copy_hosting_settings': 'true'
            },
            content_type='multipart/form-data'
        )

    def test_invalid_upload(self):
        api_key = self.setup_auth()
        before = set(listdir(self.db_folder))
        for content in (b'', b'text', b'SQLite format 3\x00' + b'\x01' * 5000):
            response = self.upload(api_key, content, '../../evil.db')
            self.assertEqual(response.status_code, 400)
        self.assertEqual(set(listdir(self.db_folder)), before)
        self.assertFalse(exists(join(dirname(self.folder), 'evil.db')))

    def test_valid_upload_and_download(self):
        api_key = self.setup_auth()
        with self.call('GET', '/system/database', api_key) as response:
            self.assertEqual(response.status_code, 200)
            content = response.data
        self.assertTrue(content.startswith(b'SQLite format 3\x00'))

        with patch('backend.internals.server.Server.restart') as restart:
            self.assertEqual(self.upload(api_key, content).status_code, 200)
        restart.assert_called_once()

    def upload_in_chunks(self, api_key: str, content: bytes, size: int) -> str:
        start = self.call('POST', '/system/database/uploads', api_key)
        upload_id = start.json['result']['id']
        for offset in range(0, len(content), size):
            response = self.call(
                'PUT', f'/system/database/uploads/{upload_id}?offset={offset}',
                api_key, data=content[offset:offset + size]
            )
            self.assertEqual(response.status_code, 200)
        return upload_id

    def test_upload_in_chunks(self):
        api_key = self.setup_auth()
        with self.call('GET', '/system/database', api_key) as response:
            content = response.data
        upload_id = self.upload_in_chunks(api_key, content, 50_000)

        def finish(upload_id):
            return self.call('POST', '/system/database', api_key, json={
                'upload_id': upload_id, 'copy_hosting_settings': False
            })

        for wrong in ('../Inkwell', upload_id[:-1] + '*', None, 'a' * 32):
            self.assertEqual(finish(wrong).status_code, 400)
        with patch('backend.internals.server.Server.restart') as restart:
            self.assertEqual(finish(upload_id).status_code, 200)
        restart.assert_called_once()

    def test_invalid_chunks(self):
        api_key = self.setup_auth()
        before = set(listdir(self.db_folder))
        first = self.upload_in_chunks(api_key, b'a' * 10, 10)
        upload_id = self.upload_in_chunks(api_key, b'a' * 10, 10)

        def put(upload_id, offset, key=api_key):
            return self.call(
                'PUT', f'/system/database/uploads/{upload_id}?offset={offset}',
                key, data=b'b' * 10
            ).status_code

        self.assertEqual(put(first, 10), 400)
        self.assertEqual(put(upload_id, 0), 400)
        self.assertEqual(put(upload_id, 20), 400)
        self.assertEqual(put(upload_id, 10, ''), 401)
        with patch.object(Constants, 'MAX_DB_UPLOAD_SIZE', 15):
            self.assertEqual(put(upload_id, 10), 413)
        self.assertEqual(set(listdir(self.db_folder)), before)

        self.upload_in_chunks(api_key, b'a', 1)
        with self.app.app_context():
            remove_db_uploads()
        self.assertEqual(set(listdir(self.db_folder)), before)

    def test_validation(self):
        def check(*queries: str) -> None:
            with self.app.app_context():
                file = create_database_copy(self.folder)
            connection = connect(file)
            for query in queries:
                connection.execute(query)
            connection.commit()
            connection.close()
            try:
                validate_db_file(file)
            finally:
                remove(file)

        check()
        for query in (
            "CREATE TRIGGER t AFTER INSERT ON volumes BEGIN DELETE FROM files; END;",
            "CREATE VIEW v AS SELECT 1;",
            "DROP TABLE volumes;",
            "DELETE FROM config WHERE key = 'database_version';",
            "UPDATE config SET value = 100000 WHERE key = 'database_version';"
        ):
            with self.subTest(query), self.assertRaises(InvalidDatabaseFile):
                check(query)
        self.assertEqual(dirname(get_upload_filepath()), self.db_folder)

    def test_adopted_database_without_password(self):
        "Password of Kapowarr was optional, but it's required now"
        with self.app.app_context():
            self.assertTrue(Settings().is_setup_required())

    def test_removed_formats(self):
        api_key = self.setup_auth()
        with self.app.app_context():
            Settings()._Settings__store({ # type: ignore
                'format_preference': 'cbr,cbz,rar'
            })
            self.assertEqual(
                list(Settings().sv.format_preference), ['cbz']
            )
        formats = self.call('GET', '/settings/availableformats', api_key)
        self.assertNotIn('cbr', formats.json['result'])
