import logging
import re

import psycopg2
from psycopg2 import sql as pgsql
from psycopg2 import errors as pgerrors
from mysql import connector

logger = logging.getLogger()

# Usernames come from the identity provider (e.g. Entra ID UPNs) and role
# names from Identity Center group names; both end up in SQL identifiers.
# Reject anything outside a conservative charset before building statements.
IDENTIFIER_RE = re.compile(r'^[A-Za-z0-9@._+ -]{1,63}$')


def validate_identifier(name: str) -> None:
    """Raises ValueError if name is not safe to use as a SQL identifier"""
    if not isinstance(name, str) or not IDENTIFIER_RE.match(name):
        raise ValueError(f"Refusing to use unsafe SQL identifier: {name!r}")


class SQLExecutor:
    def __init__(self, conn, engine):
        if engine == 'mysql':
            self.executor = MySQLExecutor(conn)
        if engine == 'postgres':
            self.executor = PGExecutor(conn)

    def drop(self, user_name, friendly_name):
        self.executor.drop(user_name, friendly_name)

    def grant(self, user_name, role, friendly_name):
        self.executor.grant(user_name, role, friendly_name)

    def revoke(self, user_name, role, friendly_name):
        self.executor.revoke(user_name, role, friendly_name)

    def create(self, user_name, friendly_name):
        self.executor.create(user_name, friendly_name)

    def rename(self, old_name, new_name, friendly_name):
        self.executor.rename(old_name, new_name, friendly_name)

    def count_rows(self, user_name, friendly_name) -> int:
        return self.executor.count_rows(user_name, friendly_name)

class MySQLExecutor:
    """
    Executes MySQL queries using existing connection
    Methods support friendly_name for human readable errors
    """
    def __init__(self, conn):
        self.conn = conn

    def create(self, user_name: str, friendly_name="") -> None:
        validate_identifier(user_name)
        query = f"CREATE USER IF NOT EXISTS '{user_name}' IDENTIFIED WITH AWSAuthenticationPlugin as 'RDS';"
        self.write(query, friendly_name)

    def grant(self, user_name: str, role: str, friendly_name="") -> None:
        validate_identifier(user_name)
        validate_identifier(role)
        query = f"GRANT '{role}' TO '{user_name}'@'%';"
        self.write(query, friendly_name)
        # Granted roles are inert in MySQL until activated - make all granted
        # roles active by default so synced users get their permissions at
        # login without needing SET ROLE
        query = f"SET DEFAULT ROLE ALL TO '{user_name}'@'%';"
        self.write(query, friendly_name)

    def revoke(self, user_name: str, role: str, friendly_name="") -> None:
        validate_identifier(user_name)
        validate_identifier(role)
        # IF EXISTS (MySQL 8.0.16+) keeps revocation idempotent, matching
        # the PostgreSQL path where revoking a non-held role is a no-op
        query = f"REVOKE IF EXISTS '{role}' FROM '{user_name}'@'%';"
        self.write(query, friendly_name)

    def rename(self, old_name: str, new_name: str, friendly_name="") -> None:
        """
        Renames a user in place, preserving its grants and identity. Used when
        the Identity Center username changes, so no legacy user is orphaned.
        """
        validate_identifier(old_name)
        validate_identifier(new_name)
        query = f"RENAME USER '{old_name}'@'%' TO '{new_name}'@'%';"
        self.write(query, friendly_name)

    def drop(self, user_name: str, friendly_name=""):
        validate_identifier(user_name)
        # Disconnect the user first - a dropped user's existing sessions
        # would otherwise stay alive until they disconnect
        self.terminate_sessions(user_name)
        query = f"DROP USER IF EXISTS '{user_name}';"
        self.write(query, friendly_name)

    def terminate_sessions(self, user_name: str) -> None:
        """
        Kills all active sessions belonging to the user (best effort)
        """
        cursor = self.conn.cursor()
        try:
            cursor.execute(
                "SELECT id FROM information_schema.processlist WHERE user = %s;",
                (user_name,))
            session_ids = [row[0] for row in cursor.fetchall()]
            for session_id in session_ids:
                try:
                    cursor.execute(f"KILL {int(session_id)};")
                except connector.errors.Error as err:
                    logger.warning("Could not kill session %s of user %s: %s",
                                   session_id, user_name, err.msg)
            if session_ids:
                logger.info("Terminated %d active session(s) of user %s",
                            len(session_ids), user_name)
        except connector.errors.Error as err:
            logger.warning("Could not enumerate sessions of %s: %s", user_name, err.msg)
        finally:
            cursor.close()

    def write(self, query: str, friendly_name="") -> None:
        """
        Executes SQL queries
        Raises exception on errors
        Doesn't return results
        """

        try:
            cursor = self.conn.cursor()
            cursor.execute(query)
        except connector.errors.Error as err:
            raise Exception(f"Failed to execute {friendly_name} query: {err.msg}") from err
        finally:
            cursor.close()

    def count_rows(self, user_name: str, friendly_name="") -> int:
        """
        Executes SQL queries
        Raises exception on errors
        Returns number of rows
        """

        query = "SELECT user FROM mysql.user WHERE user = %s;"

        try:
            cursor = self.conn.cursor()
            cursor.execute(query, (user_name,))
            cursor.fetchall()
            row_count = cursor.rowcount
        except connector.errors.Error as err:
            raise Exception(f"Failed to execute {friendly_name} query: {err.msg}") from err
        finally:
            cursor.close()

        return row_count

class PGExecutor:
    """
    Executes PostgreSQL queries using existing connection
    Methods support friendly_name for human readable errors
    """
    def __init__(self, conn):
        self.conn = conn
        self.conn.autocommit = True

    def create(self, user_name: str, friendly_name="") -> None:
        """
        Creates the user if it doesn't exist and ensures rds_iam is granted.
        Idempotent: PostgreSQL has no CREATE USER IF NOT EXISTS, so a
        duplicate role error (e.g. user added to a second group, or a
        concurrent invocation) is treated as success.
        """
        validate_identifier(user_name)
        query = pgsql.SQL('CREATE USER {};').format(pgsql.Identifier(user_name))
        self.write(query, friendly_name, ignore_errors=(pgerrors.DuplicateObject,))
        # Re-granting rds_iam to an existing member is a no-op notice in PG
        query = pgsql.SQL('GRANT rds_iam TO {};').format(pgsql.Identifier(user_name))
        self.write(query, friendly_name)

    def grant(self, user_name: str, role: str, friendly_name="") -> None:
        validate_identifier(user_name)
        validate_identifier(role)
        query = pgsql.SQL('GRANT {} TO {};').format(
            pgsql.Identifier(role), pgsql.Identifier(user_name))
        self.write(query, friendly_name)

    def revoke(self, user_name: str, role: str, friendly_name="") -> None:
        validate_identifier(user_name)
        validate_identifier(role)
        query = pgsql.SQL('REVOKE {} FROM {};').format(
            pgsql.Identifier(role), pgsql.Identifier(user_name))
        self.write(query, friendly_name)

    def rename(self, old_name: str, new_name: str, friendly_name="") -> None:
        """
        Renames a user in place, preserving its grants and owned objects. Used
        when the Identity Center username changes, so no legacy user is
        orphaned.
        """
        validate_identifier(old_name)
        validate_identifier(new_name)
        query = pgsql.SQL('ALTER USER {} RENAME TO {};').format(
            pgsql.Identifier(old_name), pgsql.Identifier(new_name))
        self.write(query, friendly_name)

    def drop(self, user_name: str, friendly_name=""):
        """
        Drops the user after terminating its active sessions and handing
        its owned objects to the provisioner. Without this, DROP USER fails
        with DependentObjectsStillExist whenever the user created or owns
        anything, and open connections would outlive de-provisioning.
        """
        validate_identifier(user_name)

        if self.count_rows(user_name, friendly_name="check user exists") == 0:
            logger.info("User %s does not exist, nothing to drop", user_name)
            return

        # Disconnect the user immediately - a dropped user's existing
        # sessions would otherwise stay alive until they disconnect
        self.terminate_sessions(user_name)

        # Transfer object ownership to the provisioning user and drop
        # remaining privileges so DROP USER cannot fail on dependencies.
        # REASSIGN OWNED requires membership in the source role - on RDS the
        # provisioner is not a superuser, it only holds ADMIN on roles it
        # created (PostgreSQL 16 CREATEROLE), so grant itself membership first
        ident = pgsql.Identifier(user_name)
        self.write(pgsql.SQL('GRANT {} TO CURRENT_USER;').format(ident),
                   "grant dropped role to provisioner",
                   ignore_errors=(pgerrors.UndefinedObject,))
        self.write(pgsql.SQL('REASSIGN OWNED BY {} TO CURRENT_USER;').format(ident),
                   "reassign owned objects",
                   ignore_errors=(pgerrors.UndefinedObject,))
        self.write(pgsql.SQL('DROP OWNED BY {};').format(ident),
                   "drop owned privileges",
                   ignore_errors=(pgerrors.UndefinedObject,))

        query = pgsql.SQL('DROP USER IF EXISTS {};').format(ident)
        self.write(query, friendly_name)

    def terminate_sessions(self, user_name: str) -> None:
        """
        Terminates all active backend sessions belonging to the user
        """
        query = ("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                 "WHERE usename = %s AND pid <> pg_backend_pid();")
        cursor = self.conn.cursor()
        try:
            cursor.execute(query, (user_name,))
            terminated = cursor.rowcount
            if terminated > 0:
                logger.info("Terminated %d active session(s) of user %s",
                            terminated, user_name)
        except psycopg2.Error as err:
            # Best effort - failing to kill sessions must not block the drop
            logger.warning("Could not terminate sessions of %s: %s",
                           user_name, str(err).strip())
        finally:
            cursor.close()

    def write(self, query, friendly_name="", ignore_errors=()) -> None:
        """
        Executes SQL queries
        Benign error classes listed in ignore_errors are logged and swallowed
        Raises exception on any other database error
        Doesn't return results
        """

        cursor = self.conn.cursor()
        try:
            cursor.execute(query)
        except ignore_errors as err:
            logger.info("Ignoring benign error on %s: %s", friendly_name, str(err).strip())
        except psycopg2.Error as err:
            raise Exception(f"Failed to execute {friendly_name} query: {str(err).strip()}") from err
        finally:
            cursor.close()

    def count_rows(self, user_name: str, friendly_name="") -> int:
        """
        Executes SQL queries
        Raises exception on errors
        Returns number of rows
        """

        # pg_roles covers both login users and NOLOGIN roles, either of which
        # would make CREATE USER fail with a duplicate error
        query = "SELECT rolname FROM pg_catalog.pg_roles WHERE rolname = %s;"

        try:
            cursor = self.conn.cursor()
            cursor.execute(query, (user_name,))
            cursor.fetchall()
            row_count = cursor.rowcount
        except psycopg2.Error as err:
            raise Exception(f"Failed to execute {friendly_name} query: {str(err).strip()}") from err
        finally:
            cursor.close()

        return row_count
