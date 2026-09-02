import logging
import connection_manager
import notifier
from sql_executor import SQLExecutor as SE

logger = logging.getLogger()
logger.setLevel(logging.INFO)
DB_CONN = None
DB_ENGINE = None
DDB_TABLE = None

def handler(event, context):
    """
    Handles Identity Center UpdateUser events.

    When a user's username changes in Identity Center, the database user
    (whose name mirrors the Identity Center username) must be renamed to
    match, otherwise the renamed identity loses database access and the old
    database user is left behind. The user is tracked by its stable
    Identity Center user id, so the rename is detected by comparing the
    recorded username with the current one.
    """

    global DB_CONN
    global DB_ENGINE
    global DDB_TABLE

    details = event['detail']

    user_id = details.get("user_id")
    new_name = details.get("user_name")

    if user_id is None:
        logger.info("Update event without a user id, nothing to do")
        return {"status": "Success"}

    if DDB_TABLE is None:
        DDB_TABLE = connection_manager.get_ddb_table()

    # Only users provisioned by this solution have a mapping; others are
    # ignored (they get provisioned on their next group add / reconcile)
    user_item = get_item(user_id, DDB_TABLE)
    if user_item is None:
        logger.info("User id %s is not managed by this solution, nothing to rename", user_id)
        return {"status": "Success"}

    old_name = user_item.get('username')

    if not new_name:
        logger.warning("Update event carried no username for user id %s, skipping", user_id)
        return {"status": "Success"}

    if old_name == new_name:
        logger.info("Username for user id %s unchanged (%s), nothing to rename",
                    user_id, old_name)
        return {"status": "Success"}

    # Fence out stale update events: an async retry of an older rename must
    # not run after a newer change has already been applied
    event_time = details.get("event_time")
    last_sync = user_item.get('lastSyncTime')
    if event_time and last_sync and event_time < last_sync:
        logger.warning("Ignoring stale update event for user id %s "
                       "(event time %s predates last sync %s)",
                       user_id, event_time, last_sync)
        return {"status": "Success"}

    if DB_CONN is None:
        DB_CONN, DB_ENGINE = connection_manager.get_db_connection()
    executor = SE(DB_CONN, DB_ENGINE)

    outcome = rename_db_user(old_name, new_name, executor)

    # Record the new username, preserving the roles map
    user_item['username'] = new_name
    if event_time:
        user_item['lastSyncTime'] = event_time
    DDB_TABLE.put_item(Item=user_item)
    logger.info("Updated user id %s from %s to %s (%s)",
                user_id, old_name, new_name, outcome)

    # A pre-existing user under the new name meant the old user was deleted
    # rather than renamed - alert operators with the deleted username
    if outcome == "dropped_legacy":
        notifier.send_legacy_user_deleted_alert(old_name, new_name, user_id)

    return {"status": "Success"}

def rename_db_user(old_name, new_name, executor):
    """
    Renames the database user in place. If a user under the new name already
    exists (e.g. a race with a group-add or reconcile already created it),
    the legacy old-named user is dropped instead so it is not left behind.

    Returns the outcome: "dropped_legacy", "renamed", or "noop".
    """

    if executor.count_rows(new_name, friendly_name="check new user exists") >= 1:
        logger.info("User %s already exists; dropping legacy user %s", new_name, old_name)
        executor.drop(old_name, friendly_name="drop legacy user")
        return "dropped_legacy"

    if executor.count_rows(old_name, friendly_name="check old user exists") == 0:
        logger.info("Neither %s nor %s exists in the DB; nothing to rename",
                    old_name, new_name)
        return "noop"

    logger.info("Renaming DB user %s to %s", old_name, new_name)
    executor.rename(old_name, new_name, friendly_name="rename user")
    return "renamed"

def get_item(key, ddb_table):
    """Returns an item from DynamoDB if it exists, else None; raises on errors"""

    logger.info("Retrieving key %s from DynamoDB", key)
    try:
        resp = ddb_table.get_item(Key={'userID': key})
        data = resp['Item']
        logger.info(data)
    except KeyError:
        logger.warning("Key %s not found in DDB", key)
        return None
    except Exception as err:
        raise Exception("Failed to get item from DDB") from err

    return data
