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

    def revoke(self, user_name: str, role: str, friendly_name="") -> None:
        validate_identifier(user_name)
        validate_identifier(role)
        query = f"REVOKE '{role}' FROM '{user_name}'@'%';"
        self.write(query, friendly_name)

    def drop(self, user_name: str, friendly_name=""):
        validate_identifier(user_name)
        query = f"DROP USER IF EXISTS '{user_name}';"
        self.write(query, friendly_name)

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

    def drop(self, user_name: str, friendly_name=""):
        validate_identifier(user_name)
        query = pgsql.SQL('DROP USER IF EXISTS {};').format(pgsql.Identifier(user_name))
        self.write(query, friendly_name)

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
