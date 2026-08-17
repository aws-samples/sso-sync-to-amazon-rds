import logging
import connection_manager
from sql_executor import SQLExecutor as SE

logger = logging.getLogger()
logger.setLevel(logging.INFO)
DB_CONN = None
DB_ENGINE = None
DDB_TABLE = None

def handler(event, context):
    """Handler function, entry point for Lambda"""

    global DB_CONN
    global DB_ENGINE
    global DDB_TABLE

    details = event['detail']

    # Required details
    user_name = details.get("user_name")
    user_id = details.get("user_id")
    role_name = details.get("role_name")

    # User does not exist or not in the specified group ID
    if not all([user_name, user_id, role_name]):
        logger.error("Event missing required parameter")
        logger.error(details)
        raise ValueError("Username, id or role name is missing in the event")

    # Init DynamoDB table if doesn't exist
    if DDB_TABLE is None:
        DDB_TABLE = connection_manager.get_ddb_table()

    # Init DB connection if doesn't exist
    if DB_CONN is None:
        DB_CONN, DB_ENGINE = connection_manager.get_db_connection()

    # Init DB executor
    executor = SE(DB_CONN, DB_ENGINE)

    # Check if the user exists in the db
    managed_user = False
    user_exists = check_if_user_exists(user_name, executor)

    # Check if managed (exists in DynamoDB) only when exists in the db
    if user_exists:
        managed_user = check_if_managed_user(user_id, user_name, DDB_TABLE)

    # If user exists but not managed, don't modify it. This is raised (not
    # swallowed) so it reaches the failure destination: the Identity Center
    # user will silently never get database access until an operator
    # resolves the name collision
    if user_exists and not managed_user:
        logger.error("User already exists in the database, but not managed. Exiting")
        raise Exception(f"Database user {user_name} already exists but is not managed "
                        "by this solution; the Identity Center user will not get "
                        "database access until the collision is resolved")

    # A user that already exists and is managed only needs the new role
    # granted (e.g. membership in an additional group) - don't recreate it,
    # and never drop it during rollback
    fresh_user = not user_exists
    safe_to_delete = fresh_user

    if user_exists and managed_user:
        logger.info("User already managed by this solution, granting role only")

    # Create user in the db (only when it doesn't exist yet)
    if fresh_user:
        try:
            create_db_user(user_name, executor)
        except Exception as err:
            logger.error("Failed to create user in the db")
            logger.error(err)
            raise Exception("Failed to create user in the db") from err

    # Grant role to the user
    try:
        grant_role(user_name, role_name, executor)
    except Exception as err:
        logger.error("Failed to grant role. Does the role %s exist in the DB?", role_name)
        logger.error(err)
        # Rollback if user didn't exist before
        if safe_to_delete:
            rollback(user_name, executor)
            logger.info("Changes rolled back")
        # Otherwise it's not safe to delete user
        else:
            logger.info("Not safe to rollback. Not deleting the user")
        raise Exception("Failed to grant role") from err

    # Record the mapping and the granted role. Runs for managed users too,
    # so membership in additional groups accumulates in the roles map and
    # can later be revoked individually
    try:
        upsert_user_mapping(user_id=user_id, user_name=user_name,
                            role_name=role_name,
                            group_id=details.get("group_id"),
                            membership_id=details.get("membership_id"),
                            event_time=details.get("event_time"),
                            ddb_table=DDB_TABLE)
    # Rollback on error
    except Exception as err:
        if safe_to_delete:
            logger.info("Rolling back changes")
            rollback(user_name, executor)
        logger.error(err)
        raise Exception("Failed to record user mapping in DynamoDB") from err

    return {"status": "Success"}

def rollback(user_name, executor):
    """
    Deletes database user
    """

    logger.info("Deleting user %s from the DB", user_name)
    executor.drop(user_name, friendly_name="drop user")
    logging.info("Deleted user from the database")

def grant_role(user_name, role, executor):
    """
    Grants role to the user
    """

    logger.info("Granting role %s to user %s", role, user_name)
    executor.grant(user_name, role, friendly_name="grant role")
    logger.info("Successfully granted role to the user")

def create_db_user(user_name, executor):
    """
    Creates MySQL user
    Grants role to the user
    """

    logger.info("Creating user %s in the DB", user_name)
    executor.create(user_name, friendly_name="create user")
    logger.info("Created RDS user %s", user_name)

def check_if_user_exists(user_name, executor):
    """
    Checks if user exists in the database
    """

    user_exists = False

    try:
        row_count = executor.count_rows(user_name, friendly_name="select user")
        if row_count >= 1:
            user_exists = True
    except Exception:
        logger.warning("Couldn't determine whether the user already exists in the DB")
        logger.warning("Assuming user exists as a fail-safe")
        user_exists = True

    return user_exists

def check_if_managed_user(user_id, user_name, ddb_table):
    """
    Checks if user mapping already exists in DynamoDB
    This allows to determine whether the user is managed by the solution or not
    """

    logger.info("Fetching user %s from DDB", user_name)
    managed_user = False

    try:
        resp = ddb_table.get_item(
            Key={
                'userID': user_id
            }
        )
        user_data = resp.get('Item')
        # If record exists in DDB, the user is managed
        if user_data is not None:
            managed_user = True
    # Keep user as not managed as a fail-safe
    except Exception as err:
        logger.error("Failed to get user mapping from DDB")
        logger.error(err)
        logger.warning("Assuming the user is not managed")

    return managed_user

def upsert_user_mapping(user_id, user_name, role_name, group_id, membership_id,
                        event_time, ddb_table):
    """
    Creates or updates the user mapping in DynamoDB, recording the granted
    role in the item's roles map:
        {userID, username, lastSyncTime, roles: {roleName: {groupId, membershipId?}}}
    lastSyncTime carries the source event's timestamp and is used to fence
    out stale delete events (e.g. retries of a failed removal that would
    otherwise run after a newer re-add and destroy the fresh user).
    Raises exception if not successful
    """

    logger.info("Recording role %s for user %s in DDB", role_name, user_name)

    try:
        resp = ddb_table.get_item(Key={'userID': user_id})
        item = resp.get('Item') or {'userID': user_id}
        item['username'] = user_name
        if event_time:
            item['lastSyncTime'] = event_time
        roles = item.get('roles') or {}
        entry = {'groupId': group_id or 'unknown'}
        if membership_id:
            entry['membershipId'] = membership_id
        roles[role_name] = entry
        item['roles'] = roles
        ddb_table.put_item(Item=item)
        # Membership lookup item: lets DeleteGroupMembership events (which
        # only carry a membership ID) resolve back to this user and role
        if membership_id:
            ddb_table.put_item(Item={'userID': f'm#{membership_id}',
                                     'targetUserID': user_id,
                                     'roleName': role_name})
    except Exception as err:
        logger.error("Failed to save user mapping to DDB")
        logger.error(err)
        raise Exception("Failed to save user mapping to DDB") from err

    logger.info("Successfully recorded user mapping")
