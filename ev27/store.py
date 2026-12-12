"""Isolated SQLite/MySQL store. One bot process owns each database."""
import json
from pathlib import Path
import sqlite3
import uuid
import time

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError as SQLAlchemyIntegrityError

from .mysql import schema_for


class StoreIntegrityError(Exception):
    """A database uniqueness or integrity constraint was violated."""


class Store:
    def __init__(self, path):
        self.engine = None
        if '://' in path:
            url = make_url(path)
            if url.drivername not in {'mysql', 'mysql+pymysql'} or not url.database:
                raise ValueError('Use a SQLite path or mysql+pymysql URL with a database name')
            url = url.set(drivername='mysql+pymysql')
            if 'charset' not in url.query:
                url = url.update_query_dict({'charset': 'utf8mb4'})
            self.engine = create_engine(
                url, pool_pre_ping=True, pool_recycle=1800, hide_parameters=True,
                connect_args={'connect_timeout': 10, 'read_timeout': 15, 'write_timeout': 15},
            )
            try:
                with self.engine.begin() as connection:
                    collations = {row[0] for row in connection.exec_driver_sql(
                        "SHOW COLLATION WHERE Collation IN ('utf8mb4_0900_bin','utf8mb4_nopad_bin')")}
                    for statement in schema_for(collations):
                        connection.exec_driver_sql(statement)
            except Exception:
                self.engine.dispose()
                raise
            return
        if path != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS appointments (
                candidate INTEGER NOT NULL, manager INTEGER NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending','active','revoked')),
                PRIMARY KEY(candidate, manager));
            CREATE TABLE IF NOT EXISTS invitations (
                token TEXT PRIMARY KEY, candidate INTEGER NOT NULL,
                manager INTEGER NOT NULL, message_id INTEGER,
                UNIQUE(candidate,manager));
            CREATE TABLE IF NOT EXISTS identities (
                discord_id INTEGER PRIMARY KEY, calendar_id TEXT NOT NULL UNIQUE);
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, data TEXT NOT NULL, message_id INTEGER);
            CREATE TABLE IF NOT EXISTS reminders (
                event_id TEXT NOT NULL, kind TEXT NOT NULL,
                PRIMARY KEY(event_id, kind));
            CREATE TABLE IF NOT EXISTS operations (
                id TEXT PRIMARY KEY, event_id TEXT NOT NULL, candidate INTEGER NOT NULL,
                calendar_id TEXT NOT NULL, actor INTEGER NOT NULL,
                desired INTEGER NOT NULL, state TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            CREATE UNIQUE INDEX IF NOT EXISTS one_pending_operation
                ON operations(event_id,candidate) WHERE state='pending';
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                actor INTEGER, action TEXT NOT NULL, details TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS operation_requests (
                id TEXT PRIMARY KEY, payload TEXT NOT NULL, api_base TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, next_poll REAL, last_error TEXT);
            CREATE TABLE IF NOT EXISTS event_messages (
                message_id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, channel_id INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS event_messages_event ON event_messages(event_id);
            PRAGMA user_version=4;
        ''')

    def bind_guild(self, guild_id):
        value = str(guild_id)
        self.execute("INSERT IGNORE INTO metadata VALUES('guild_id',?)" if self.engine else
                     "INSERT OR IGNORE INTO metadata VALUES('guild_id',?)", (value,))
        stored = self.rows("SELECT value FROM metadata WHERE `key`='guild_id'")[0]['value']
        if stored != value:
            raise ValueError('This EV27 database belongs to another Discord server')

    def rows(self, query, args=()):
        if self.engine:
            with self.engine.connect() as connection:
                return [dict(row) for row in connection.exec_driver_sql(
                    query.replace('?', '%s'), tuple(args)).mappings()]
        return [dict(row) for row in self.conn.execute(query, args).fetchall()]

    def execute(self, query, args=()):
        try:
            if self.engine:
                with self.engine.begin() as connection:
                    return connection.exec_driver_sql(query.replace('?', '%s'), tuple(args))
            with self.conn:
                return self.conn.execute(query, args)
        except (sqlite3.IntegrityError, SQLAlchemyIntegrityError) as error:
            raise StoreIntegrityError('Database constraint violated') from error

    def audit(self, actor, action, **details):
        self.execute('INSERT INTO audit(actor,action,details) VALUES(?,?,?)',
                     (actor, action, json.dumps(details, ensure_ascii=False)))

    def appoint(self, candidate, manager):
        if self.engine:
            self.execute("""INSERT INTO appointments(candidate,manager,state) VALUES(?,?,'pending')
                ON DUPLICATE KEY UPDATE state=IF(state='revoked','pending',state)""", (candidate, manager))
            return
        self.execute('''INSERT INTO appointments VALUES(?,?,'pending')
            ON CONFLICT(candidate,manager) DO UPDATE SET state='pending'
            WHERE appointments.state='revoked' ''', (candidate, manager))

    def state(self, candidate, manager):
        rows = self.rows('SELECT state FROM appointments WHERE candidate=? AND manager=?', (candidate, manager))
        return rows[0]['state'] if rows else None

    def invite(self, candidate, manager):
        if self.state(candidate, manager) != 'pending':
            raise ValueError('Invitation requires a pending appointment')
        token = uuid.uuid4().hex
        if self.engine:
            self.execute("""INSERT INTO invitations(token,candidate,manager) VALUES(?,?,?)
                ON DUPLICATE KEY UPDATE token=?,message_id=NULL""", (token, candidate, manager, token))
        else:
            self.execute("""INSERT INTO invitations(token,candidate,manager) VALUES(?,?,?)
                ON CONFLICT(candidate,manager) DO UPDATE SET token=excluded.token,message_id=NULL""",
                         (token, candidate, manager))
        return token

    def invitation(self, token):
        rows = self.rows('SELECT * FROM invitations WHERE token=?', (token,))
        return rows[0] if rows else None

    def invitations(self):
        return self.rows("""SELECT i.* FROM invitations i JOIN appointments a
            ON a.candidate=i.candidate AND a.manager=i.manager
            WHERE a.state IN ('pending','active')""")

    def invitation_message(self, token, message_id):
        self.execute('UPDATE invitations SET message_id=? WHERE token=?', (message_id, token))

    def accept(self, candidate, manager):
        return self.execute("UPDATE appointments SET state='active' WHERE candidate=? AND manager=? AND state='pending'",
                            (candidate, manager)).rowcount == 1

    def revoke(self, candidate, manager):
        self.execute("UPDATE appointments SET state='revoked' WHERE candidate=? AND manager=?", (candidate, manager))
        self.execute('DELETE FROM invitations WHERE candidate=? AND manager=?', (candidate, manager))

    def appointments(self):
        return self.rows("SELECT * FROM appointments WHERE state != 'revoked'")

    def active_count(self, manager):
        return self.rows("SELECT COUNT(*) AS n FROM appointments WHERE manager=? AND state='active'", (manager,))[0]['n']

    def invalidate_member(self, member, candidate_only=False):
        where = 'candidate=?' if candidate_only else 'candidate=? OR manager=?'
        args = (member,) if candidate_only else (member, member)
        self.execute(f"UPDATE appointments SET state='revoked' WHERE {where}", args)
        self.execute(f'DELETE FROM invitations WHERE {where}', args)

    def targets(self, actor):
        return [row['candidate'] for row in self.rows(
            "SELECT candidate FROM appointments WHERE manager=? AND state='active'", (actor,))]

    def map_identity(self, member, calendar_id):
        if self.rows("SELECT id FROM operations WHERE candidate=? AND state='pending'", (member,)):
            raise ValueError('Keskeneräinen ilmoittautuminen estää tunnisteen vaihtamisen.')
        old = self.identity(member)
        if old and old != calendar_id and self.rows('SELECT id FROM operations WHERE candidate=?', (member,)):
            raise ValueError('Käytettyä kalenteritunnistetta ei voi vaihtaa; korjaa ensin kalenterin tiedot.')
        if self.engine:
            if old is None:
                self.execute('INSERT INTO identities(discord_id,calendar_id) VALUES(?,?)', (member, calendar_id))
            else:
                self.execute('UPDATE identities SET calendar_id=? WHERE discord_id=?', (calendar_id, member))
        else:
            self.execute('INSERT INTO identities VALUES(?,?) ON CONFLICT(discord_id) DO UPDATE SET calendar_id=excluded.calendar_id',
                         (member, calendar_id))

    def identity(self, member):
        rows = self.rows('SELECT calendar_id FROM identities WHERE discord_id=?', (member,))
        return rows[0]['calendar_id'] if rows else None

    def save_event(self, event):
        data = json.dumps(event)
        if self.engine:
            self.execute('INSERT INTO events(id,data) VALUES(?,?) ON DUPLICATE KEY UPDATE data=?',
                         (event['id'], data, data))
        else:
            self.execute('INSERT INTO events(id,data) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                         (event['id'], data))

    def events(self):
        return self.rows('SELECT * FROM events')

    def event(self, event_id):
        rows = self.rows('SELECT * FROM events WHERE id=?', (event_id,))
        return rows[0] if rows else None

    def message(self, event_id, message_id):
        self.execute('UPDATE events SET message_id=? WHERE id=?', (message_id, event_id))

    def add_event_message(self, event_id, message_id, channel_id):
        self.execute('INSERT INTO event_messages(message_id,event_id,channel_id) VALUES(?,?,?)',
                     (message_id, event_id, channel_id))

    def event_messages(self, event_id=None):
        if event_id is None:
            return self.rows('SELECT * FROM event_messages')
        return self.rows('SELECT * FROM event_messages WHERE event_id=?', (event_id,))

    def is_event_message(self, event_id, message_id, channel_id):
        return bool(self.rows('SELECT message_id FROM event_messages WHERE event_id=? AND message_id=? AND channel_id=?',
                              (event_id, message_id, channel_id)))

    def remove_event_message(self, message_id):
        self.execute('DELETE FROM event_messages WHERE message_id=?', (message_id,))

    def claim_reminder(self, event_id, kind):
        query = 'INSERT IGNORE INTO reminders VALUES(?,?)' if self.engine else 'INSERT OR IGNORE INTO reminders VALUES(?,?)'
        return self.execute(query, (event_id, kind)).rowcount == 1

    def pending(self, event_id=None, candidate=None):
        query = """SELECT o.*, r.payload, r.api_base, r.attempts, r.next_poll, r.last_error
                   FROM operations o LEFT JOIN operation_requests r ON o.id=r.id
                   WHERE o.state='pending'"""
        if event_id is None:
            return self.rows(query)
        rows = self.rows(query + ' AND o.event_id=? AND o.candidate=?', (event_id, candidate))
        return rows[0] if rows else None

    def begin(self, event_id, candidate, calendar_id, actor, desired, payload=None, api_base=None):
        existing = self.pending(event_id, candidate)
        if existing:
            return existing
        op = dict(id=str(uuid.uuid4()), event_id=event_id, candidate=candidate,
                  calendar_id=calendar_id, actor=actor, desired=int(desired), state='pending')
        statements = [('INSERT INTO operations(id,event_id,candidate,calendar_id,actor,desired,state) VALUES(?,?,?,?,?,?,?)', tuple(op.values()))]
        if payload is not None:
            statements.append(('INSERT INTO operation_requests(id,payload,api_base) VALUES(?,?,?)',
                               (op['id'], json.dumps(payload), api_base)))
        if self.engine:
            with self.engine.begin() as connection:
                for query, args in statements:
                    connection.exec_driver_sql(query.replace('?', '%s'), args)
        else:
            with self.conn:
                for query, args in statements:
                    self.conn.execute(query, args)
        return self.pending(event_id, candidate)

    def defer_operation(self, op, interval, error=None, blocked=False):
        attempts = min((op.get('attempts') or 0) + 1, 16)
        due = None if blocked else time.time() + min(interval * 2 ** (attempts - 1), 900)
        self.execute('UPDATE operation_requests SET attempts=?,next_poll=?,last_error=? WHERE id=?',
                     (attempts, due, error, op['id']))

    def finish(self, operation, state):
        if state not in {'confirmed', 'failed'}:
            raise ValueError('Invalid terminal operation state')
        self.execute('UPDATE operations SET state=? WHERE id=?', (state, operation))

    def close(self):
        if self.engine:
            self.engine.dispose()
        else:
            self.conn.close()
