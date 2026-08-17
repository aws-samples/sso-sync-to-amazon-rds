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

    # One specific group will trigger RDS user creation
    user_id = details.get("user_id")

    # User does not exist or not in the specified group ID
    if user_id is None:
        logger.info("User doesn't belong to the specified group, skipping")
        return {"status": "Success"}

    event_name = details.get("event_type")

    # Event type is required
    if event_name is None:
        logger.error("Event type not found")
        logger.error(details)
        raise ValueError("Event type is required but not found")

    # Inint DynamoDB table if doesn't exist
    if DDB_TABLE is None:
        DDB_TABLE = connection_manager.get_ddb_table()

    # Get user mapping from DynamoDB
    user_item = get_user_item(user_id, DDB_TABLE)

    # Users without a mapping were never provisioned by this solution
    # (e.g. group member that pre-dates the deployment). Nothing to do -
    # raising here would only queue retries that can race a later re-add.
    if user_item is None:
        logger.warning("User ID %s is not managed by this solution, nothing to delete", user_id)
        return {"status": "Success"}

    user_name = user_item['username']

    # Init DB connection if doesn't exist
    if DB_CONN is None:
        DB_CONN, DB_ENGINE = connection_manager.get_db_connection()

    # Init DB executor
    executor = SE(DB_CONN, DB_ENGINE)

    # Removal from a single group only revokes that group's role; the user
    # is dropped only when no solution-managed roles remain. Deleting the
    # user in IAM Identity Center always drops the database user.
    if event_name == 'RemoveMemberFromGroup':
        role_name = details.get("role_name")
        remaining_roles = revoke_group_role(user_item, role_name, executor)
        if remaining_roles:
            logger.info("User %s still holds mapped roles %s, keeping the user",
                        user_name, sorted(remaining_roles))
            DDB_TABLE.put_item(Item=user_item)
            return {"status": "Success"}
        logger.info("No mapped roles left for user %s, dropping the user", user_name)

    # Delete user from SQL DB and DDB
    delete_db_user(user_name, executor)
    delete_user_mapping(user_id, DDB_TABLE)

    return {"status": "Success"}

def revoke_group_role(user_item, role_name, executor):
    """
    Revokes the role mapped to the group the user was removed from and
    removes it from the item's roles map.
    Returns the roles remaining after revocation (empty dict when the
    user holds no other mapped roles and should be dropped).
    """

    user_name = user_item['username']
    roles = user_item.get('roles') or {}

    if role_name and role_name in roles:
        logger.info("Revoking role %s from user %s", role_name, user_name)
        executor.revoke(user_name, role_name, friendly_name="revoke role")
        del roles[role_name]
        user_item['roles'] = roles
    elif role_name:
        logger.warning("Role %s is not recorded for user %s, skipping revoke",
                       role_name, user_name)
    else:
        # Events forwarded by an older version carry no role_name; fall back
        # to the legacy behavior of dropping the user
        logger.warning("No role name in event, falling back to full user removal")
        roles = {}

    return roles

def get_user_item(user_id, ddb_table):
    """
    Returns the user mapping item from DynamoDB table if it exists
    Returns None otherwise
    Raises exceptions on errors
    """

    logger.info("Retrieving user ID %s from DynamoDB", user_id)

    try:
        resp = ddb_table.get_item(
            Key={
                'userID': user_id
            }
        )
        data = resp['Item']
        logger.info(data)
    except KeyError:
        logger.warning("User ID %s not found in DDB", user_id)
        return None
    except Exception as err:
        raise Exception("Failed to get user mapping from DDB") from err

    logger.info("Found username %s", data.get('username'))
    return data

def delete_db_user(user_name, executor):
    """
    Deletes user from the database if exists
    """

    logger.info("Deleting user %s from the DB", user_name)
    executor.drop(user_name, friendly_name="drop user")
    logger.info("Deleted RDS user %s", user_name)

def delete_user_mapping(user_id, ddb_table):
    """
    Deletes user ID to username mapping from DynamoDB
    Raises exceptions on errors
    """

    logger.info("Retrieving user ID %s from DynamoDB", user_id)

    try:
        ddb_table.delete_item(
            Key={
                'userID': user_id
            }
        )
    except Exception as err:
        raise Exception("Failed to delete user mapping from DDB") from err

    logger.info("Deleted user mapping from DynamoDB")
