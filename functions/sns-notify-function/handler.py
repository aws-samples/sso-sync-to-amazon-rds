import os
import logging
import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

def handler(event, context):
    """Handler function, entry point for Lambda"""

    logger.info("Received new event")

    # Parse the Lambda asynchronous invocation failure destination envelope:
    # requestContext/requestPayload/responseContext/responsePayload. The
    # forwarded sync events carry event_type (not eventName) and identify
    # the subject by user_name, user_id or membership_id.
    try:
        detail = (event.get('requestPayload') or {}).get('detail') or {}
        request_ctx = event.get('requestContext') or {}
        response_ctx = event.get('responseContext') or {}
        response = event.get('responsePayload') or {}

        event_name = detail.get('event_type') or detail.get('eventName') or 'unknown'
        subject = (detail.get('user_name') or detail.get('user_id')
                   or detail.get('membership_id') or 'unknown')
        condition = request_ctx.get('condition', 'unknown')
        function_arn = request_ctx.get('functionArn', 'unknown')
        function_error = response_ctx.get('functionError', '')
        function_status_code = response_ctx.get('statusCode', '')
        if isinstance(response, dict):
            error_message = response.get('errorMessage', str(response))
        else:
            error_message = str(response)
    except Exception as err:
        logger.error("Unexpected error when parsing the event")
        logger.error(err)
        raise

    subj_failure = "SSO to RDS user sync failed"
    msg = f"""\
    Lambda function failed when synchronizing SSO users to RDS.

    Event type: {event_name}
    User/membership: {subject}
    Failure condition: {condition}
    Function: {function_arn}
    Function error: {function_error} (status code {function_status_code})

    Error message: {error_message}

    Check the Lambda function logs to find out more
    """

    send_sns_message(msg, subj_failure)


def send_sns_message(msg, subj):
    """
    Sends e-mail notifications if operation is failed
    SNS_ARN must be present in ENV
    Otherwise assume no notifications configured
    """

    sns_arn = os.environ.get("SNS_ARN", None)
    if sns_arn is None:
        logger.warning("No SNS ARN configured. Exiting")
        return

    client = boto3.client('sns')
    try:
        client.publish(TopicArn=sns_arn, Message=msg, Subject=subj)
    except Exception as err:
        logger.error("Failed to send SNS notification")
        logger.error(err)
        return

    logger.info("Sent SNS notification with subject: %s", subj)
