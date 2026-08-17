import logging
import connection_manager
from sql_executor import SQLExecutor as SE

logger = logging.getLogger()
logger.setLevel(logging.INFO)
DB_CONN = None
DB_ENGINE = None
DDB_TABLE = None

# Key prefix for membership lookup items in the mapping table. They allow
# identitystore DeleteGroupMembership events (which carry only a membership
# ID) to be resolved back to a user and role.
MEMBERSHIP_KEY = 'm#{}'

def handler(event, context):
    """Handler function, entry point for Lambda"""

    global DB_CONN
    global DB_ENGINE
    global DDB_TABLE

    details = event['detail']

    user_id = details.get("user_id")
    event_name = details.get("event_type")
    role_name = details.get("role_name")
    membership_id = details.get("membership_id")

    # Event type is required
    if event_name is None:
        logger.error("Event type not found")
        logger.error(details)
        raise ValueError("Event type is required but not found")

    # Inint DynamoDB table if doesn't exist
    if DDB_TABLE is None:
        DDB_TABLE = connection_manager.get_ddb_table()

    # Membership-only events (identitystore DeleteGroupMembership) resolve
    # to a user and role through the lookup item written at creation time;
    # from there they are handled exactly like RemoveMemberFromGroup
    if user_id is None and membership_id:
        m_item = get_item(MEMBERSHIP_KEY.format(membership_id), DDB_TABLE)
        if m_item is None:
            logger.warning("Membership %s is not tracked by this solution, nothing to delete",
                           membership_id)
            return {"status": "Success"}
        user_id = m_item['targetUserID']
        role_name = m_item.get('roleName')
        event_name = 'RemoveMemberFromGroup'

    # User does not exist or not in the specified group ID
    if user_id is None:
        logger.info("User doesn't belong to the specified group, skipping")
        return {"status": "Success"}

    # Get user mapping from DynamoDB
    user_item = get_item(user_id, DDB_TABLE)

    # Users without a mapping were never provisioned by this solution
    # (e.g. group member that pre-dates the deployment). Nothing to do -
    # raising here would only queue retries that can race a later re-add.
    if user_item is None:
        logger.warning("User ID %s is not managed by this solution, nothing to delete", user_id)
        return {"status": "Success"}

    user_name = user_item['username']

    # Fence out stale delete events: async retries of a failed removal can
    # execute after a newer add has re-provisioned the user, silently
    # destroying it. A delete older than the user's last sync is ignored.
    event_time = details.get("event_time")
    last_sync = user_item.get('lastSyncTime')
    if event_time and last_sync and event_time < last_sync:
        logger.warning("Ignoring stale delete event for user %s "
                       "(event time %s predates last sync %s)",
                       user_name, event_time, last_sync)
        return {"status": "Success"}

    # Init DB connection if doesn't exist
    if DB_CONN is None:
        DB_CONN, DB_ENGINE = connection_manager.get_db_connection()

    # Init DB executor
    executor = SE(DB_CONN, DB_ENGINE)

    # Removal from a single group only revokes that group's role; the user
    # is dropped only when no solution-managed roles remain. Deleting the
    # user in IAM Identity Center always drops the database user.
    if event_name == 'RemoveMemberFromGroup':
        remaining_roles = revoke_group_role(user_item, role_name, executor, DDB_TABLE)
        if remaining_roles:
            logger.info("User %s still holds mapped roles %s, keeping the user",
                        user_name, sorted(remaining_roles))
            DDB_TABLE.put_item(Item=user_item)
            return {"status": "Success"}
        logger.info("No mapped roles left for user %s, dropping the user", user_name)

    # Delete user from SQL DB and DDB (including membership lookup items)
    delete_db_user(user_name, executor)
    delete_membership_items(user_item, DDB_TABLE)
    delete_user_mapping(user_id, DDB_TABLE)

    return {"status": "Success"}

def revoke_group_role(user_item, role_name, executor, ddb_table):
    """
    Revokes the role mapped to the group the user was removed from, removes
    it from the item's roles map and deletes its membership lookup item.
    Returns the roles remaining after revocation (empty dict when the
    user holds no other mapped roles and should be dropped).
    """

    user_name = user_item['username']
    roles = user_item.get('roles') or {}

    if role_name and role_name in roles:
        logger.info("Revoking role %s from user %s", role_name, user_name)
        executor.revoke(user_name, role_name, friendly_name="revoke role")
        removed = roles.pop(role_name)
        user_item['roles'] = roles
        removed_membership = removed.get('membershipId')
        if removed_membership:
            delete_item(MEMBERSHIP_KEY.format(removed_membership), ddb_table)
    elif role_name:
        logger.warning("Role %s is not recorded for user %s, skipping revoke",
                       role_name, user_name)
    else:
        # Events forwarded by an older version carry no role_name; fall back
        # to the legacy behavior of dropping the user
        logger.warning("No role name in event, falling back to full user removal")
        roles = {}

    return roles

def get_item(key, ddb_table):
    """
    Returns an item from the DynamoDB table if it exists
    Returns None otherwise
    Raises exceptions on errors
    """

    logger.info("Retrieving key %s from DynamoDB", key)

    try:
        resp = ddb_table.get_item(
            Key={
                'userID': key
            }
        )
        data = resp['Item']
        logger.info(data)
    except KeyError:
        logger.warning("Key %s not found in DDB", key)
        return None
    except Exception as err:
        raise Exception("Failed to get item from DDB") from err

    return data

def delete_item(key, ddb_table):
    """
    Deletes a single item from the DynamoDB table, logging failures without
    raising (lookup items are best-effort bookkeeping)
    """

    try:
        ddb_table.delete_item(Key={'userID': key})
        logger.info("Deleted item %s from DynamoDB", key)
    except Exception as err:
        logger.warning("Failed to delete item %s from DynamoDB: %s", key, err)

def delete_membership_items(user_item, ddb_table):
    """
    Deletes all membership lookup items referenced by the user's roles map
    """

    for role_entry in (user_item.get('roles') or {}).values():
        membership_id = role_entry.get('membershipId')
        if membership_id:
            delete_item(MEMBERSHIP_KEY.format(membership_id), ddb_table)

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

    logger.info("Deleting user ID %s from DynamoDB", user_id)

    try:
        ddb_table.delete_item(
            Key={
                'userID': user_id
            }
        )
    except Exception as err:
        raise Exception("Failed to delete user mapping from DDB") from err

    logger.info("Deleted user mapping from DynamoDB")
