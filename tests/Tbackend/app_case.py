# -*- coding: utf-8 -*-

from os import environ
from os.path import join
from tempfile import TemporaryDirectory
from typing import Any, Dict
from unittest import TestCase
from unittest.mock import patch

from backend.base.definitions import Constants
from backend.base.helpers import Singleton
from backend.base.security import (ENV_ALLOW_NO_AUTH, ENV_ALLOWED_ORIGINS,
                                   ENV_FRAME_ANCESTORS, ENV_TRUSTED_PROXIES)
from backend.internals.db import (DBConnection, DBConnectionManager,
                                  set_db_location, setup_db)
from backend.internals.server import Server, WebSocket
from backend.internals.settings import Settings

USERNAME = 'reader'
PASSWORD = 'correct horse'


class AppTestCase(TestCase):
    "Runs every test with a new database and the complete Flask app"

    env: Dict[str, str] = {}

    def setUp(self) -> None:
        env = patch.dict(environ, self.env)
        env.start()
        self.addCleanup(env.stop)
        for name in (
            ENV_ALLOW_NO_AUTH, ENV_ALLOWED_ORIGINS,
            ENV_FRAME_ANCESTORS, ENV_TRUSTED_PROXIES
        ):
            if name not in self.env:
                environ.pop(name, None)

        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.db_folder = join(folder.name, 'db')

        original_file = DBConnection.default_file
        self.addCleanup(setattr, DBConnection, 'default_file', original_file)
        self.addCleanup(DBConnectionManager.close_connection_of_thread)

        DBConnectionManager.close_connection_of_thread()
        set_db_location(self.db_folder)
        self.app = Server().app
        with self.app.app_context():
            # The settings are only put in the database on creation
            Singleton._instances.pop('backend.internals.settings.Settings', 0)
            Settings.get_settings.cache_clear()
            Settings.get_public_settings.cache_clear()
            setup_db()
            self.initial_api_key = Settings().sv.api_key

        from frontend.api import login_rate_limiter
        login_rate_limiter.reset()
        self.addCleanup(WebSocket().disconnect_all)

        self.client = self.app.test_client()
        return

    def call(self, method: str, endpoint: str, api_key='', **kwargs) -> Any:
        headers = kwargs.pop('headers', {})
        if api_key:
            headers['X-Api-Key'] = api_key
        return self.client.open(
            Constants.API_PREFIX + endpoint,
            method=method, headers=headers, **kwargs
        )

    def setup_auth(self) -> str:
        response = self.call('POST', '/auth/setup', json={
            'username': USERNAME, 'password': PASSWORD
        })
        self.assertEqual(response.status_code, 201)
        return response.json['result']['api_key']
