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

    user_name, user_id = get_user_info(event['detail'])

    # Without a user id there is nothing to correlate to a managed user
    if user_id is None:
        logger.info("Could not determine user id from update event, skipping")
        return {"status": "Success"}

    modified_event = {
        "user_name": user_name,
        "user_id": user_id,
        "event_type": event['detail']['eventName'],
        "event_time": event['detail'].get('eventTime') or event.get('time')
    }

    # Send event to the target bus
    publish_event(modified_event, target_bus)
    logger.info("Forwarded update event for user id %s (name %s)", user_id, user_name)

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
                    'Source': 'Lambda function: forward-update-event',
                    'DetailType': modified_event['event_type'],
                    'Detail': json.dumps(modified_event),
                    'EventBusName': bus_name
                },
            ]
        )

def get_user_info(event_details):
    """
    Resolves the user id from an UpdateUser event and looks up the current
    (post-change) username from Identity Center.

    identitystore API UpdateUser carries requestParameters.userId; the
    sso-directory (console/SCIM) variant nests it differently, so a couple of
    shapes are probed. Returns (username, user_id); either may be None when it
    cannot be determined.
    """

    request_params = event_details.get('requestParameters') or {}

    # identitystore API: {"userId": "...", "identityStoreId": "..."}
    # sso-directory:     {"user": {"userId": "..."}} or {"userId": "..."}
    user_id = (request_params.get('userId')
               or (request_params.get('user') or {}).get('userId'))
    identity_store_id = request_params.get('identityStoreId')

    if not user_id or not identity_store_id:
        logger.warning("Update event missing userId or identityStoreId: %s", request_params)
        return None, user_id

    logger.info("Received update event for user id %s", user_id)

    client = boto3.client('identitystore')
    try:
        user_data = client.describe_user(
            IdentityStoreId=identity_store_id,
            UserId=user_id
        )
    except Exception as err:
        # The user may have been deleted between the event and this lookup;
        # deletion is handled by the delete path, so just skip here
        logger.warning("Could not describe user %s: %s", user_id, err)
        return None, user_id

    return user_data.get('UserName'), user_id
