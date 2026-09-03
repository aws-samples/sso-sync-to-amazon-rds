import os
import logging
import boto3

logger = logging.getLogger()

# SNS topic to publish operational alerts to. Empty when notifications are
# not configured (NOTIFICATION_EMAIL unset), in which case alerts are skipped.
SNS_TOPIC_ARN = os.environ.get('NOTIFICATION_TOPIC_ARN')


def send_legacy_user_deleted_alert(old_name, new_name, user_id):
    """
    Emails an alert (via the configured SNS topic) that, during an Identity
    Center username change, a database user already existed under the new
    name, so the OLD database user was DELETED rather than renamed.

    Best effort: a failed publish is logged, never raised - the rename work
    has already succeeded and must not be rolled back by an alert failure.
    """
    if not SNS_TOPIC_ARN:
        logger.info("No notification topic configured; skipping legacy-user-deleted alert")
        return

    subject = "SSO to RDS: old database user deleted after username change"
    message = (
        "An Identity Center username change was processed. A database user "
        "already existed under the NEW name, so the OLD database user was "
        "DELETED (not renamed).\n\n"
        f"Deleted OLD database user:  {old_name}\n"
        f"Retained NEW database user: {new_name}\n"
        f"Identity Center user ID:    {user_id}\n\n"
        "The deleted user's owned objects were reassigned to the provisioning "
        "role during the drop. Review whether the old user owned any database "
        "objects that need reattributing."
    )

    try:
        boto3.client('sns').publish(
            TopicArn=SNS_TOPIC_ARN, Subject=subject, Message=message)
        logger.info("Sent legacy-user-deleted alert (deleted old user %s)", old_name)
    except Exception as err:
        logger.warning("Failed to send legacy-user-deleted alert: %s", err)
