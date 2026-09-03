import os
import logging
import json
import boto3


logger = logging.getLogger()
logger.setLevel(logging.INFO)

def handler(event, context):
    """Handler function, entry point for Lambda"""

    target_bus = os.environ.get('DEST_BUS_NAME')

    # Target bus is required in env
    if target_bus is None:
        logger.info("Missing target event bus in ENV")
        raise ValueError("Target bus not specified")

    # identitystore DeleteGroupMembership events identify the membership
    # only by its ID - the target function resolves user and role from the
    # membership records it stored at creation time
    if event['detail']['eventName'] == 'DeleteGroupMembership':
        modified_event = {
            "membership_id": event['detail']['requestParameters']['membershipId'],
            "event_type": 'DeleteGroupMembership',
            "event_time": event['detail'].get('eventTime') or event.get('time')
        }
        publish_event(modified_event, target_bus)
        logger.info("Forwarded delete event for membership id %s",
                    modified_event["membership_id"])
        return {"status": "Success"}

    # One specific group will trigger RDS user creation
    user_id = get_user_id(event['detail'])

    # User does not exist or not in the specified group ID
    if user_id is None:
        logger.info("User doesn't belong to the specified group, skipping")
        return {"status": "Success"}

    event_name = event['detail']['eventName']
    modified_event = {
        "user_id": user_id,
        "event_type": event_name,
        "event_time": event['detail'].get('eventTime') or event.get('time')
    }

    # For group removals, resolve the mapped database role so the target
    # account can revoke just that role instead of dropping the whole user
    if event_name == 'RemoveMemberFromGroup':
        group_id = event['detail']['requestParameters']['groupId']
        group_ids = json.loads(os.environ.get('IDENTITYSTORE_GROUP_IDS') or '{}')
        modified_event['group_id'] = group_id
        modified_event['role_name'] = group_ids.get(group_id)

    # Send the event to the target bus
    publish_event(modified_event, target_bus)
    logger.info("Forwarded delete event for user id %s", user_id)

    return {"status": "Success"}

def get_user_id(event_details):
    """
    Parses the event details
    Returns user_id if the group is unknown or the user belongs to the configured group
    Returns None if user doesn't belong to the configured group (no need to delete)
    """

    event_type = event_details['eventName']
    check_group = True
    group_matches = True

    group_ids = json.loads(os.environ.get('IDENTITYSTORE_GROUP_IDS'))

    # Can't check group membership if group ID is not specified
    if group_ids is None:
        logger.warning("Group ID is not specified in env, skipping group checks")
        check_group = False

    # Removing user from a group
    if event_type == 'RemoveMemberFromGroup' and check_group:
        user_id = event_details['requestParameters']['memberId']
        event_name = "remove user from group"

        # Check group membership when group ID is configured
        if check_group:
            _group_id = event_details['requestParameters']['groupId']
            group_matches = _group_id in group_ids.keys()
    # Deleting user
    else:
        user_id = event_details['requestParameters']['userId']
        event_name = "delete user"

    logger.info("Received new %s event with user_id %s", event_name, user_id)

    if not group_matches:
        logger.info("Configured group doesn't match")
        return None

    logger.info("Succesfully parsed user ID")
    return user_id

def publish_event(modified_event, bus_name):
    """
    Forwards event to the specified event bus
    """
    event_client = boto3.client('events')
    logger.info("Forwarding user details to the event bus")
    event_client.put_events(
            Entries=[
                {
                    'Source': 'Lambda function: forward-delete-event',
                    'DetailType': 'New SSO to RDS delete event recieved',
                    'Detail': json.dumps(modified_event),
                    'EventBusName': bus_name
                },
            ]
        )
