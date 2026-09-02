import * as path from "path";
import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as events_targets from "aws-cdk-lib/aws-events-targets";
import { Queue } from "aws-cdk-lib/aws-sqs";
import { Construct } from "constructs";
import { Duration } from "aws-cdk-lib";
import { EventBus, Rule } from "aws-cdk-lib/aws-events";
import { Runtime } from "aws-cdk-lib/aws-lambda";
import { ImportedIamIdc, ImportedIamIdcGroup } from "./imported-iam-idc";
import * as logs from "aws-cdk-lib/aws-logs";
import { resourceName, centralLogGroupName } from "./naming";

interface EventBridgeSSOLambdaProps extends cdk.StackProps {
  // Name prefix for this deployment (empty for the default un-prefixed one)
  prefix: string;
  // Target RDS account/region this deployment forwards events to
  rdsAccountId: string;
  rdsRegion: string;
  // Comma-separated IdC group names this deployment routes
  groupNames: string;
}

export class EventBridgeSSOLambda extends cdk.Stack {
  constructor(scope: Construct, id: string, props: EventBridgeSSOLambdaProps) {
    super(scope, id, props);

    const { prefix } = props;

    // RDS account and region
    const rdsAccountID = props.rdsAccountId;
    const rdsRegion = props.rdsRegion;

    // Identity Center region and account
    const region = cdk.Stack.of(this).region;
    const accountID = cdk.Stack.of(this).account;

    // Specify comma separated list of groups or just a single group
    const groupNames = props.groupNames.split(",");

    // Shared central log group (owned by the RDS stack) - all forwarders
    // write here so every component logs to one place for audit
    const centralLogGroup = logs.LogGroup.fromLogGroupName(
      this, "centralLogGroup", centralLogGroupName(prefix));

    // Get IAM IdC Store ID
    const identityStoreID = new ImportedIamIdc(this, "importedIdc", {
      TargetRegion: region,
    }).idcID;

    // Empty object for group membership data
    let groups: { [groupID: string]: string } = {};
    let groupIDs: string[] = [];

    // Get data for each configured group name
    for (let groupName of groupNames) {
      // Existing Group ID to check against when adding new user to RDS (ex.: DBA group)
      const groupID = new ImportedIamIdcGroup(
        this,
        "iamIdcGroupId" + groupName,
        {
          TargetRegion: region,
          TargetIDC: identityStoreID,
          GroupName: groupName,
        },
      ).groupID;

      // Populate group objects
      groups[groupID] = groupName;
      groupIDs.push(groupID);
    }

    // Existing default EventBridge bus
    const defaultBus = EventBus.fromEventBusName(this, "defaultBus", "default");

    // Custom bus for cross-account event routing
    const ssoBus = new EventBus(this, "ssoBus", {
      eventBusName: resourceName(prefix, "SSO-RDS-Sync-Source"),
    });

    // Default bus rule to match new IAM Identity Center users events
    const createSSOUserRule = new Rule(this, "AddUserToGroupRule", {
      description:
        "Add RDS user when an IAM Identity Center user is added to a group",
      eventPattern: {
        source: ["aws.sso-directory"],
        detail: {
          eventSource: ["sso-directory.amazonaws.com"],
          eventName: ["AddMemberToGroup"],
          requestParameters: {
            groupId: groupIDs, // Only matches a specific set of groups
          },
        },
      },
      eventBus: defaultBus,
    });

    // Default bus rule to match delete IAM Identity Center user events
    const deleteSSOUserRule = new Rule(this, "DeleteSSOUserRule", {
      description:
        "Deletes RDS user when user is deleted from IAM Identity Center",
      eventPattern: {
        source: ["aws.sso-directory"],
        detail: {
          eventSource: ["sso-directory.amazonaws.com"],
          eventName: ["DeleteUser"],
        },
      },
      eventBus: defaultBus,
    });

    // Default bus rule to match remove IAM Identity Center user from group events
    const removeSSOUserFromGroupoRule = new Rule(
      this,
      "RemoveUserFromGroupRule",
      {
        description:
          "Deletes RDS user when user is deleted from an IAM Identity Center group",
        eventPattern: {
          source: ["aws.sso-directory"],
          detail: {
            eventSource: ["sso-directory.amazonaws.com"],
            eventName: ["RemoveMemberFromGroup"],
            requestParameters: {
              groupId: groupIDs, // Only matches a specific set of groups
            },
          },
        },
        eventBus: defaultBus,
      },
    );

    // Lambda function triggered by a IAM IdC user creation
    const forwardCreateFunction: lambda.Function = new lambda.Function(
      this,
      "forwardCreateEvent",
      {
        memorySize: 128,
        timeout: Duration.seconds(10),
        runtime: Runtime.PYTHON_3_12,
        handler: "handler.handler",
        code: lambda.Code.fromAsset(
          path.join(__dirname, "../functions/forward-create-event"),
        ),
        logGroup: centralLogGroup,
        environment: {
          DEST_BUS_NAME: ssoBus.eventBusName,
          IDENTITYSTORE_GROUP_IDS: JSON.stringify(groups)
        },
      },
    );

    // Lambda function triggered by a IAM IdC user deletion
    const forwardDeleteFunction: lambda.Function = new lambda.Function(
      this,
      "forwardDeleteEvent",
      {
        memorySize: 128,
        timeout: Duration.seconds(10),
        runtime: Runtime.PYTHON_3_12,
        handler: "handler.handler",
        code: lambda.Code.fromAsset(
          path.join(__dirname, "../functions/forward-delete-event"),
        ),
        logGroup: centralLogGroup,
        environment: {
          DEST_BUS_NAME: ssoBus.eventBusName,
          IDENTITYSTORE_GROUP_IDS: JSON.stringify(groups)
        },
      },
    );

    // Lambda function triggered by a IAM IdC user attribute update (rename)
    const forwardUpdateFunction: lambda.Function = new lambda.Function(
      this,
      "forwardUpdateEvent",
      {
        memorySize: 128,
        timeout: Duration.seconds(10),
        runtime: Runtime.PYTHON_3_12,
        handler: "handler.handler",
        code: lambda.Code.fromAsset(
          path.join(__dirname, "../functions/forward-update-event"),
        ),
        logGroup: centralLogGroup,
        environment: {
          DEST_BUS_NAME: ssoBus.eventBusName,
        },
      },
    );

    // Policy that allows read access to IAM Identity Center Store
    const lambdaToIAMIdCAccessPolicy = new iam.PolicyStatement({
      actions: [
        "identitystore:DescribeUser", // To get username
        "identitystore:IsMemberInGroups", // To check group membership
        "identitystore:GetGroupMembershipId", // To track memberships for API-driven deletions
      ],
      resources: [
        "arn:aws:identitystore:::user/*",
        "arn:aws:identitystore:::membership/*",
        `arn:aws:identitystore:::group/*`,
        `arn:aws:identitystore::${accountID}:identitystore/${identityStoreID}`,
      ],
    });

    // Grant Lambda function read access to IAM Identity Center Store
    forwardCreateFunction.role?.attachInlinePolicy(
      new iam.Policy(this, "lambda-to-iam-identitycenter-policy", {
        statements: [lambdaToIAMIdCAccessPolicy],
      }),
    );

    // The update forwarder also needs to resolve the current username
    forwardUpdateFunction.role?.attachInlinePolicy(
      new iam.Policy(this, "lambda-update-to-iam-identitycenter-policy", {
        statements: [lambdaToIAMIdCAccessPolicy],
      }),
    );

    // Add Lambda Functions as targets to the default bus create rule
    const forwardCreateFuncTarget = new events_targets.LambdaFunction(
      forwardCreateFunction,
    );
    const forwardDeleteFuncTarget = new events_targets.LambdaFunction(
      forwardDeleteFunction,
    );

    createSSOUserRule.addTarget(forwardCreateFuncTarget);
    deleteSSOUserRule.addTarget(forwardDeleteFuncTarget);
    removeSSOUserFromGroupoRule.addTarget(forwardDeleteFuncTarget);

    /* The rules above only match sso-directory events, which are emitted by
       console and SCIM operations. Changes made through the public
       identitystore API (CLI, SDK, Terraform) are logged with a different
       event source and names, so they need their own rules. */
    const createIdsApiRule = new Rule(this, "CreateGroupMembershipApiRule", {
      description:
        "Add RDS user when a membership is created via the identitystore API",
      eventPattern: {
        source: ["aws.identitystore"],
        detail: {
          eventSource: ["identitystore.amazonaws.com"],
          eventName: ["CreateGroupMembership"],
          requestParameters: {
            groupId: groupIDs, // Only matches a specific set of groups
          },
        },
      },
      eventBus: defaultBus,
    });
    createIdsApiRule.addTarget(forwardCreateFuncTarget);

    /* DeleteGroupMembership events carry only a membershipId (no group or
       user), so they cannot be filtered by group here; the target function
       resolves the membership from its DynamoDB records and ignores
       memberships it doesn't know. */
    const deleteIdsApiRule = new Rule(this, "DeleteMembershipOrUserApiRule", {
      description:
        "Remove RDS role or user when a membership or user is deleted via the identitystore API",
      eventPattern: {
        source: ["aws.identitystore"],
        detail: {
          eventSource: ["identitystore.amazonaws.com"],
          eventName: ["DeleteGroupMembership", "DeleteUser"],
        },
      },
      eventBus: defaultBus,
    });
    deleteIdsApiRule.addTarget(forwardDeleteFuncTarget);

    /* Username changes: a rename in Identity Center must be mirrored to the
       database user, otherwise the renamed identity loses access and the old
       database user is orphaned. UpdateUser is emitted by both the
       sso-directory (console/SCIM) and identitystore API sources. It is not
       group-scoped, so it cannot be filtered by group id here; the target
       function ignores users it does not manage. */
    const forwardUpdateFuncTarget = new events_targets.LambdaFunction(
      forwardUpdateFunction,
    );

    const updateSSOUserRule = new Rule(this, "UpdateSSOUserRule", {
      description:
        "Rename RDS user when an IAM Identity Center user is updated (console/SCIM)",
      eventPattern: {
        source: ["aws.sso-directory"],
        detail: {
          eventSource: ["sso-directory.amazonaws.com"],
          eventName: ["UpdateUser"],
        },
      },
      eventBus: defaultBus,
    });
    updateSSOUserRule.addTarget(forwardUpdateFuncTarget);

    const updateIdsApiRule = new Rule(this, "UpdateUserApiRule", {
      description:
        "Rename RDS user when a user is updated via the identitystore API",
      eventPattern: {
        source: ["aws.identitystore"],
        detail: {
          eventSource: ["identitystore.amazonaws.com"],
          eventName: ["UpdateUser"],
        },
      },
      eventBus: defaultBus,
    });
    updateIdsApiRule.addTarget(forwardUpdateFuncTarget);

    // Allow Lambda to put events
    ssoBus.grantPutEventsTo(forwardCreateFunction);
    ssoBus.grantPutEventsTo(forwardDeleteFunction);
    ssoBus.grantPutEventsTo(forwardUpdateFunction);

    // DLQ for forward all rule
    const forwardAllDLQ = new Queue(this, 'forwardAllDLQ', {
      queueName: resourceName(prefix, 'SSO-RDS-Sync-DLQ')
    });

    // Forward all events to RDS account
    const forwardAllTarget = new events_targets.EventBus(
      EventBus.fromEventBusArn(
        this,
        "rdsAccountCustomBus",
        `arn:aws:events:${rdsRegion}:${rdsAccountID}:event-bus/${resourceName(prefix, "SSO-RDS-Sync-Target")}`,
      ), {
        deadLetterQueue: forwardAllDLQ
      }
    );

    new Rule(this, "ForwardAll", {
      description: "Forwards all event to RDS account",
      eventPattern: {
        source: [{ prefix: "" }] as any[],
      },
      eventBus: ssoBus,
      targets: [forwardAllTarget],
    });
  }
}
