from collections.abc import Iterator  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from contextlib import contextmanager
from typing import TYPE_CHECKING

import sqlalchemy
from osprey.worker.lib.singletons import CONFIG
from sqlalchemy import MetaData
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.scoping import ThreadLocalRegistry  # type: ignore # missing stub

metadata = MetaData()
Model = declarative_base(name='Model', metadata=metadata)

if TYPE_CHECKING:
    from osprey.worker.lib.config import Config

    SessionMaker = sessionmaker[Session]
else:
    SessionMaker = sessionmaker

sessions: dict[str, SessionMaker] = {}
session_registries: dict[str, ThreadLocalRegistry] = {}


def _get_or_init_session(database: str) -> SessionMaker:
    if not sessions.get(database):
        sessions[database] = SessionMaker()
    if not session_registries.get(database):
        session_registries[database] = ThreadLocalRegistry(createfunc=sessions[database])
    return sessions[database]


def init_from_config(database: str) -> None:
    def _init(config: Config) -> None:
        if not config['POSTGRES_HOSTS'].get(database):
            raise Exception(f'Database {database} was not specified in the config!')
        connstr = config['POSTGRES_HOSTS'][database].replace('postgresql://', 'postgresql+psycopg2://')
        Session = _get_or_init_session(database)
        old_engine = Session.kw.get('bind')
        if old_engine:
            if old_engine.url == make_url(connstr):
                return
            old_engine.dispose()
        new_engine = sqlalchemy.create_engine(
            connstr,
            pool_pre_ping=False,
            pool_size=5,
            max_overflow=5,
            pool_recycle=300,
        )
        Session.configure(bind=new_engine)

        # Import all models to ensure they're registered with metadata
        from . import (  # noqa: F401
            bulk_action_task,
            temporary_ability_token,
        )

        # Create all tables defined in the metadata.
        # Handle race condition where concurrent workers may both attempt to
        # CREATE TYPE for PostgreSQL enums between the checkfirst query and
        # the DDL execution. On retry the types already exist, so checkfirst
        # skips them and table creation proceeds normally.
        try:
            metadata.create_all(new_engine)
        except IntegrityError:
            metadata.create_all(new_engine)

    CONFIG.instance().register_configuration_callback(_init)


@contextmanager
def scoped_session(commit: bool = False, database: str = 'osprey_db') -> Iterator[Session]:
    """Context manager to ensure your session gets closed.
    Safe to nest, the root most level will close the session. Nested calls to this function will implicitly
    use the Session that was created for this thread local's scope.
    :param commit: if True, commits the session when this context manager exits.
    :param database: Returns the session responsible for the specified database. Defaults to 'osprey_db'
    """

    if not session_registries.get(database):
        raise Exception(f'Database {database} has not yet been initialized!')
    session_registry: ThreadLocalRegistry = session_registries[database]

    should_close_session = not session_registry.has()
    session = session_registry()

    try:
        yield session

        if commit:
            session.commit()
    finally:
        if should_close_session:
            session.close()
            session_registry.clear()
