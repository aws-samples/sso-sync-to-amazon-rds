"""
Reconciliation function: converges the database to IAM Identity Center.

The event-driven sync path can miss changes (dropped events, outages,
memberships that pre-date deployment). This function computes the desired
state from Identity Center group memberships and applies the difference:

- creates missing database users and grants missing roles
- revokes roles no longer backed by a group membership
- drops managed users that no longer hold any mapped membership
- repairs the DynamoDB mapping records (including membership lookup items)

It never touches database users it did not create (no DynamoDB record).
Group names are resolved to IDs at runtime, so groups recreated in
Identity Center under a new ID keep working.

Runs on a schedule and can be invoked manually (e.g. for the initial bulk
sync of existing group members). Note: the identitystore API must be
reachable from this account - in cross-account deployments, front these
calls with a reader role in the Identity Center account.
"""

import os
import logging
import datetime

import boto3
import connection_manager
import notifier
from sql_executor import SQLExecutor as SE

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MEMBERSHIP_KEY = 'm#{}'


def handler(event, context):
    """Handler function, entry point for Lambda"""

    store_id = os.environ['IDENTITYSTORE_ID']
    group_names = [g.strip() for g in os.environ['IAM_IDC_GROUP_NAMES'].split(',') if g.strip()]

    ids_client = boto3.client('identitystore')
    ddb_table = connection_manager.get_ddb_table()

    desired = get_desired_state(ids_client, store_id, group_names)
    managed = get_managed_state(ddb_table)

    db_conn, db_engine = connection_manager.get_db_connection()
    executor = SE(db_conn, db_engine)

    now = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    summary = {"ensured": 0, "granted": 0, "revoked": 0,
               "dropped": 0, "renamed": 0, "collisions": 0}

    # Converge every user that should exist according to Identity Center
    for user_id, want in desired.items():
        user_name = want['username']
        have_item = managed.pop(user_id, None)

        # A database user with this name that we don't manage is a collision;
        # never adopt or modify it
        if have_item is None and executor.count_rows(user_name, "check user exists") >= 1:
            logger.error("Database user %s exists but is not managed, skipping "
                         "(Identity Center user %s will not get access)",
                         user_name, user_id)
            summary["collisions"] += 1
            continue

        # A managed user whose recorded name differs from the current Identity
        # Center username was renamed while events were missed. Rename in place
        # so access is preserved and no old-named user is left behind.
        recorded_name = (have_item or {}).get('username')
        if have_item is not None and recorded_name and recorded_name != user_name:
            if executor.count_rows(user_name, "check new user exists") >= 1:
                logger.info("User %s already exists; dropping legacy user %s",
                            user_name, recorded_name)
                executor.drop(recorded_name, friendly_name="reconcile drop legacy user")
                notifier.send_legacy_user_deleted_alert(recorded_name, user_name, user_id)
            elif executor.count_rows(recorded_name, "check old user exists") >= 1:
                logger.info("Renaming user %s to %s (Identity Center rename)",
                            recorded_name, user_name)
                executor.rename(recorded_name, user_name, friendly_name="reconcile rename user")
            summary["renamed"] += 1

        # Idempotent: creates the user if missing and ensures rds_iam
        executor.create(user_name, friendly_name="reconcile create user")
        summary["ensured"] += 1

        have_roles = (have_item or {}).get('roles') or {}

        # Grant every desired role (re-granting held roles is a no-op)
        for role in want['roles']:
            executor.grant(user_name, role, friendly_name="reconcile grant role")
            if role not in have_roles:
                summary["granted"] += 1

        # Revoke previously recorded roles that lost their membership
        for role, entry in have_roles.items():
            if role not in want['roles']:
                logger.info("Revoking role %s from user %s (membership gone)", role, user_name)
                executor.revoke(user_name, role, friendly_name="reconcile revoke role")
                summary["revoked"] += 1
                delete_item(MEMBERSHIP_KEY.format(entry['membershipId']), ddb_table) \
                    if entry.get('membershipId') else None

        # Rewrite the mapping records to match reality
        ddb_table.put_item(Item={'userID': user_id, 'username': user_name,
                                 'lastSyncTime': now, 'roles': want['roles']})
        for role, entry in want['roles'].items():
            if entry.get('membershipId'):
                ddb_table.put_item(Item={'userID': MEMBERSHIP_KEY.format(entry['membershipId']),
                                         'targetUserID': user_id, 'roleName': role})

    # Whatever remains in managed has no mapped membership left - drop it
    for user_id, have_item in managed.items():
        user_name = have_item.get('username')
        logger.info("Dropping user %s (no remaining group membership)", user_name)
        executor.drop(user_name, friendly_name="reconcile drop user")
        for entry in (have_item.get('roles') or {}).values():
            if entry.get('membershipId'):
                delete_item(MEMBERSHIP_KEY.format(entry['membershipId']), ddb_table)
        delete_item(user_id, ddb_table)
        summary["dropped"] += 1

    logger.info("Reconciliation finished: %s", summary)
    return summary


def get_desired_state(ids_client, store_id, group_names):
    """
    Builds the desired state from Identity Center:
    {userId: {username, roles: {roleName: {groupId, membershipId}}}}
    """

    desired = {}

    for name in group_names:
        resp = ids_client.list_groups(
            IdentityStoreId=store_id,
            Filters=[{'AttributePath': 'DisplayName', 'AttributeValue': name}],
            MaxResults=1
        )
        groups = resp.get('Groups') or []
        if not groups:
            logger.warning("Group %s not found in Identity Center, skipping", name)
            continue
        group_id = groups[0]['GroupId']

        next_token = None
        while True:
            kwargs = {'IdentityStoreId': store_id, 'GroupId': group_id}
            if next_token:
                kwargs['NextToken'] = next_token
            page = ids_client.list_group_memberships(**kwargs)
            for membership in page.get('GroupMemberships', []):
                user_id = membership['MemberId']['UserId']
                entry = desired.setdefault(user_id, {'roles': {}})
                entry['roles'][name] = {'groupId': group_id,
                                        'membershipId': membership['MembershipId']}
            next_token = page.get('NextToken')
            if not next_token:
                break

    for user_id, entry in desired.items():
        user = ids_client.describe_user(IdentityStoreId=store_id, UserId=user_id)
        entry['username'] = user['UserName']

    logger.info("Desired state: %d user(s) across %d group(s)", len(desired), len(group_names))
    return desired


def get_managed_state(ddb_table):
    """
    Returns all managed user items from DynamoDB: {userID: item}
    Membership lookup items (m#...) are excluded.
    """

    items = []
    kwargs = {}
    while True:
        resp = ddb_table.scan(**kwargs)
        items.extend(resp.get('Items', []))
        if 'LastEvaluatedKey' not in resp:
            break
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']

    managed = {i['userID']: i for i in items if not i['userID'].startswith('m#')}
    logger.info("Managed state: %d user(s) in DynamoDB", len(managed))
    return managed


def delete_item(key, ddb_table):
    """Best-effort delete of a single mapping item"""

    try:
        ddb_table.delete_item(Key={'userID': key})
    except Exception as err:
        logger.warning("Failed to delete item %s: %s", key, err)
