# -*- coding: utf-8 -*-

from base64 import urlsafe_b64encode
from hashlib import pbkdf2_hmac
from io import BytesIO
from os import listdir, remove
from os.path import dirname, exists, join
from sqlite3 import connect
from unittest.mock import patch

from backend.base.custom_exceptions import InvalidDatabaseFile
from backend.base.definitions import Constants
from backend.internals.db import get_db
from backend.internals.db_backup_import import (create_database_copy,
                                                get_upload_filepath,
                                                validate_db_file)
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
        response = self.client.get(url, headers={'Origin': 'http://evil.example'})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('Access-Control-Allow-Origin', response.headers)

        for key, accepted in ((api_key, True), ('wrong', False)):
            response = self.client.get(
                url, headers={'Origin': 'http://localhost'}
            )
            self.assertEqual(response.status_code, 200)
            sid = response.text.split('"sid":"')[1].split('"')[0]
            self.client.post(
                f'{url}&sid={sid}', data=f'40{{"api_key":"{key}"}}'
            )
            response = self.client.get(f'{url}&sid={sid}')
            self.assertEqual(response.text.startswith('40'), accepted)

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
