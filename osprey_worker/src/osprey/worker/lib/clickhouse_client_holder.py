import threading
from typing import TYPE_CHECKING

import clickhouse_connect
from osprey.worker.lib.singleton import Singleton
from osprey.worker.lib.singletons import CONFIG

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client
    from osprey.worker.lib.config import Config


class ClickhouseClientHolder:
    def __init__(self):
        self._local = threading.local()
        self._host: str | None = None
        self._port: int | None = None
        self._user: str | None = None
        self._password: str | None = None
        self._database: str | None = None
        self._table: str | None = None
        CONFIG.instance().register_configuration_callback(self.init_from_config)

    def init_from_config(self, config: Config) -> None:
        self._host = config.get_str('OSPREY_CLICKHOUSE_HOST', 'localhost')
        self._port = config.get_int('OSPREY_CLICKHOUSE_PORT', 8123)
        self._user = config.get_str('OSPREY_CLICKHOUSE_USER', 'default')
        self._password = config.get_str('OSPREY_CLICKHOUSE_PASSWORD', 'clickhouse')
        self._database = config.get_str('OSPREY_CLICKHOUSE_DB', 'default')
        self._table = config.get_str('OSPREY_CLICKHOUSE_TABLE', 'osprey_execution_results')

    @property
    def client(self) -> Client:
        if not hasattr(self._local, 'client'):
            if not self._host:
                raise Exception('Clickhouse client not configured')
            self._local.client = clickhouse_connect.get_client(
                host=self._host,
                port=self._port,
                username=self._user,
                password=self._password,
            )
        return self._local.client

    @property
    def database(self) -> str:
        if not self._database:
            raise Exception('Clickhouse datasource not configured')
        return self._database

    @property
    def table(self) -> str:
        if not self._table:
            raise Exception('Clickhouse table not configured')
        return self._table


CLICKHOUSE: Singleton[ClickhouseClientHolder] = Singleton(ClickhouseClientHolder)
