import os
import logging
import json
import boto3


logger = logging.getLogger()
logger.setLevel(logging.INFO)

def handler(event, context):
    """Handler function, entry point for Lambda"""

    group_ids = json.loads(os.environ.get('IDENTITYSTORE_GROUP_IDS'))
    event_group_id = event['detail']['requestParameters']['groupId']
    user_name, user_id = get_user_info(event['detail'])
    role_name = group_ids[event_group_id]

    target_bus = os.environ.get('DEST_BUS_NAME')

    # Target bus is required in env
    if target_bus is None:
        logger.info("Missing target event bus in ENV")
        raise ValueError("Target bus not specified")

    # User does not exist or not in the specified group ID
    if user_name is None:
        logger.info("Not adding user to RDS")
        return {"status": "Success"}

    membership_id = get_membership_id(event['detail'], event_group_id, user_id)

    modified_event = {
        "user_name": user_name,
        "user_id": user_id,
        "role_name": role_name,
        "group_id": event_group_id,
        "membership_id": membership_id,
        "event_type": event['detail']['eventName'],
        "event_time": event['detail'].get('eventTime') or event.get('time')
    }

    # Send event to the target bus
    publish_event(modified_event, target_bus)
    logger.info("Forwarded create event for user %s", user_name)

    return {"status": "Success"}

def publish_event(modified_event, bus_name):
    """
    Forwards event to the specified event bus
    """
    event_client = boto3.client('events')
    logger.info("Forwarding user details to the event bus")
    event_client.put_events(
            Entries=[
                {
                    'Source': 'Lambda function: forward-create-event',
                    'DetailType': modified_event['event_type'],
                    'Detail': json.dumps(modified_event),
                    'EventBusName': bus_name
                },
            ]
        )

def get_membership_id(event_details, group_id, user_id):
    """
    Resolves the membership ID for the (group, user) pair. identitystore API
    events carry it in responseElements; sso-directory (console/SCIM) events
    don't, so it is fetched from the Identity Store. The membership ID is the
    only identifier present in DeleteGroupMembership events, so recording it
    at creation time is what makes API-driven de-provisioning resolvable.
    Returns None when it cannot be determined (sync continues without it).
    """

    membership_id = (event_details.get('responseElements') or {}).get('membershipId')
    if membership_id:
        return membership_id

    try:
        client = boto3.client('identitystore')
        resp = client.get_group_membership_id(
            IdentityStoreId=event_details['requestParameters']['identityStoreId'],
            GroupId=group_id,
            MemberId={'UserId': user_id}
        )
        return resp.get('MembershipId')
    except Exception as err:
        logger.warning("Could not resolve membership ID: %s", err)
        return None

def get_user_info(event_details):
    """
    Gets user details from IAM Identity Center using user_id
    Returns username and user ID if user exists and belongs to a certain group
    Returns None and user ID otherwise
    """

    request_params = event_details['requestParameters']

    # sso-directory AddMemberToGroup nests the user under member.memberId;
    # identitystore CreateGroupMembership uses memberId.userId
    if 'member' in request_params:
        user_id = request_params['member']['memberId']
    else:
        user_id = request_params['memberId']['userId']

    logger.info("Received new add user to group event with user_id %s", user_id)

    identitystore_id = event_details['requestParameters']['identityStoreId']
    client = boto3.client('identitystore')

    logger.info("Fetching user ID from Identity Store")
    user_data = client.describe_user(
        IdentityStoreId=identitystore_id,
        UserId=user_id
    )

    if not user_data:
        logger.error("Failed to get user data for user id %s", user_id)
        return None, user_id

    user_name = user_data.get('UserName', None)

    return user_name, user_id
