import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import { PythonLayerVersion } from '@aws-cdk/aws-lambda-python-alpha';
import * as events_targets from 'aws-cdk-lib/aws-events-targets';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as ssm from 'aws-cdk-lib/aws-ssm';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as logs from 'aws-cdk-lib/aws-logs';
import { Queue } from 'aws-cdk-lib/aws-sqs';
import { SqsDestination } from 'aws-cdk-lib/aws-lambda-destinations';
import { Vpc, SecurityGroup, InterfaceVpcEndpoint, InterfaceVpcEndpointService, Port, GatewayVpcEndpoint, GatewayVpcEndpointAwsService } from 'aws-cdk-lib/aws-ec2';
import { Construct } from 'constructs';
import { CfnOutput, Duration } from 'aws-cdk-lib';
import { EventBus, Rule, Schedule } from 'aws-cdk-lib/aws-events';
import { Runtime } from 'aws-cdk-lib/aws-lambda';
import { ImportedIamIdc } from './imported-iam-idc';
import { resourceName, ssmPath, centralLogGroupName } from './naming';

interface NewSSOUserProps extends cdk.StackProps {
  // Name prefix for this deployment (empty for the default un-prefixed one)
  prefix: string;
  // Identity Center account allowed to put events on this deployment's bus
  idcAccountId: string;
  // Comma-separated IdC group names this deployment reconciles
  groupNames: string;
  onFailureDest: lambda.IDestination | undefined;
  // SNS topic for operational alerts (undefined when notifications are off)
  notificationTopicArn?: string;
  /* Whether this deployment creates the shared VPC endpoints (identitystore,
     DynamoDB, SNS). A VPC can only have one gateway route / private-DNS
     interface endpoint per service, so additional deployments sharing a VPC
     must set this false and reuse the first deployment's endpoints.
     Defaults to true. */
  createVpcEndpoints?: boolean;
}

export class NewSSOUserToRDS extends cdk.Stack {
  constructor(scope: Construct, id: string, props: NewSSOUserProps) {
    super(scope, id, props);

    const { prefix, idcAccountId: idcAccountID } = props;

    // RDS, DDB and Lambda account and region
    const accountID = cdk.Stack.of(this).account;
    const region = cdk.Stack.of(this).region;

    // Import values from stack
    const rdsClusterEPAddr = cdk.Fn.importValue(resourceName(prefix, 'rdsClusterEPAddr'));
    const dbSgID = cdk.Fn.importValue(resourceName(prefix, 'dbSgID'));
    const rdsEngine = cdk.Fn.importValue(resourceName(prefix, 'rdsEngine'));

    // Import values from parameter store
    const vpcID = ssm.StringParameter.valueFromLookup(this, ssmPath(prefix, "rdsVpcId"));
    const rdsDBPort = ssm.StringParameter.valueFromLookup(this, ssmPath(prefix, "rdsDBPort"));
    const rdsLambdaDBUser = ssm.StringParameter.valueFromLookup(this, ssmPath(prefix, "rdsLambdaDBUser"));

    // Existing RDS Security Group (first available is selected)
    const dbSG = SecurityGroup.fromSecurityGroupId(this, 'dbSG', dbSgID, {
      mutable: true
    });

    // Custom bus for cross-account event routing
    const ssoBus = new EventBus(this, "ssoBus", {
      eventBusName: resourceName(prefix, "SSO-RDS-Sync-Target"),
    });

    // IAM policy for the target bus
    const grantPutToIDCBus = new iam.PolicyStatement({
      sid: "AllowFromIDCAccount",
      actions: ['events:PutEvents'],
      principals: [
        new iam.AccountPrincipal(idcAccountID),
      ],
      resources: [ssoBus.eventBusArn]
    });
    
    // Grant put to the EventBus from IDC account
    ssoBus.addToResourcePolicy(grantPutToIDCBus);
    
    // Existing VPC
    const lambdaVPC = Vpc.fromLookup(this, 'lambdaVPC', {
      vpcId: vpcID
    });

    // New SG for Lambda
    const lambdaSG = new SecurityGroup(this, "lambdaSG", {
      vpc: lambdaVPC,
      allowAllOutbound: true,
      description: "Create/Delete RDS User Lambda Function SG",
    });

    // Allow DB port from Lambda
    dbSG.connections.allowFrom(lambdaSG, Port.tcp(+rdsDBPort), 'Allow DB from Lambda');

    /* DynamoDB table to store user ID to user name mappings
       This table is needed because the IAM Identity Center events don't contain user details
       And when users are deleted, there's no way to query for details
    */
    const rdsUserTable = new dynamodb.Table(this, 'ssoUserTable', {
      partitionKey: {name: 'userID', type: dynamodb.AttributeType.STRING},
      // On-demand absorbs bulk SCIM churn without throttling; PITR protects
      // the mapping records the de-provisioning path depends on
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      pointInTimeRecovery: true,
    });

    // Lambda layer with boto3 and db clients for python Function
    const coreLayer = new PythonLayerVersion(this, "PL", {
      entry: path.join(__dirname, '../functions/layer'),
      compatibleRuntimes: [Runtime.PYTHON_3_12]
    });

    /* Single central CloudWatch log group. Every component of this
       deployment (the sync Lambdas here, plus the Identity Center-side
       forwarders and the SNS notifier in their stacks) writes to this one
       group for a consolidated audit trail, with an explicit retention. */
    const centralLogGroup = new logs.LogGroup(this, 'centralLogGroup', {
      logGroupName: centralLogGroupName(prefix),
      retention: logs.RetentionDays.THREE_MONTHS,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    /* Failed sync events must never disappear silently. Executions that
       still fail after retries land in this queue (unless an SNS
       notification destination is configured), and events EventBridge
       cannot deliver to the functions land in the delivery DLQ. Both can
       be redriven manually after the cause is fixed. */
    const failedEventsQueue = new Queue(this, 'failedEventsQueue', {
      queueName: resourceName(prefix, 'SSO-RDS-Sync-Failed-Events'),
      retentionPeriod: Duration.days(14),
    });
    const deliveryDLQ = new Queue(this, 'deliveryDLQ', {
      queueName: resourceName(prefix, 'SSO-RDS-Sync-Delivery-DLQ'),
      retentionPeriod: Duration.days(14),
    });
    const onFailureDest = props?.onFailureDest ?? new SqsDestination(failedEventsQueue);

    /* Lambda function triggered by a IAM IdC user creation
       Creates a new RDS user
       If a new SSO user is in a specific group
       Username in RDS equals to SSO username
    */
    const createRDSUserFunction: lambda.Function = new lambda.Function(this, 'createRDSUserFunction', {
      memorySize: 128,
      timeout: Duration.seconds(10),
      runtime: Runtime.PYTHON_3_12,
      handler: 'handler.handler',
      vpc: lambdaVPC,
      allowPublicSubnet: true, // Not needed with private subnets
      securityGroups: [lambdaSG],
      layers: [coreLayer],
      onFailure: onFailureDest,
      maxEventAge: Duration.hours(1),
      retryAttempts: 2,
      environment: {
        RDS_DB_USER: rdsLambdaDBUser,
        RDS_DB_EP: rdsClusterEPAddr,
        RDS_DB_PORT: rdsDBPort,
        RDS_DB_ENGINE: rdsEngine,
        DDB_TABLE: rdsUserTable.tableName,
      },
      logGroup: centralLogGroup,
      code: lambda.Code.fromAsset(path.join(__dirname, '../functions/create-user-function'))
    });

    /* Lambda function triggered by a IAM IdC user deletion
       Deletes a user from RDS
       If a new SSO user was in a specific group
       Username in RDS equals to SSO username
    */
    const deleteRDSUserFunction: lambda.Function = new lambda.Function(this, 'deleteRDSUserFunction', {
        memorySize: 128,
        timeout: Duration.seconds(10),
        runtime: Runtime.PYTHON_3_12,
        handler: 'handler.handler',
        vpc: lambdaVPC,
        allowPublicSubnet: true, // Not needed with private subnets
        securityGroups: [lambdaSG],
        layers: [coreLayer],
        onFailure: onFailureDest,
        maxEventAge: Duration.hours(1),
        retryAttempts: 2,
        environment: {
          RDS_DB_USER: rdsLambdaDBUser,
          RDS_DB_EP: rdsClusterEPAddr,
          RDS_DB_PORT: rdsDBPort,
          RDS_DB_ENGINE: rdsEngine,
          DDB_TABLE: rdsUserTable.tableName,
        },
        logGroup: centralLogGroup,
        code: lambda.Code.fromAsset(path.join(__dirname, '../functions/delete-user-function'))
      });

    /* Lambda function triggered by an IAM IdC user update (rename)
       Renames the RDS user in place to match the new Identity Center
       username, keeping its grants and avoiding an orphaned old user
    */
    const updateRDSUserFunction: lambda.Function = new lambda.Function(this, 'updateRDSUserFunction', {
        memorySize: 128,
        timeout: Duration.seconds(10),
        runtime: Runtime.PYTHON_3_12,
        handler: 'handler.handler',
        vpc: lambdaVPC,
        allowPublicSubnet: true, // Not needed with private subnets
        securityGroups: [lambdaSG],
        layers: [coreLayer],
        onFailure: onFailureDest,
        maxEventAge: Duration.hours(1),
        retryAttempts: 2,
        environment: {
          RDS_DB_USER: rdsLambdaDBUser,
          RDS_DB_EP: rdsClusterEPAddr,
          RDS_DB_PORT: rdsDBPort,
          RDS_DB_ENGINE: rdsEngine,
          DDB_TABLE: rdsUserTable.tableName,
          NOTIFICATION_TOPIC_ARN: props.notificationTopicArn ?? '',
        },
        logGroup: centralLogGroup,
        code: lambda.Code.fromAsset(path.join(__dirname, '../functions/update-user-function'))
      });

    // Grant Lambda functions RW access to DDB
    const actions = [
      'dynamodb:PutItem',
      'dynamodb:GetItem',
      'dynamodb:DeleteItem'
    ];
    rdsUserTable.grant(createRDSUserFunction, ...actions);
    rdsUserTable.grant(deleteRDSUserFunction, ...actions);
    rdsUserTable.grant(updateRDSUserFunction, ...actions);

    /* Policy for Lambda to connect to the DB
       RDS must have preconfigured IAM Authentication and user
       RDS user must have at least CREATE USER permissions
    */
    const lambdaToRDSConnectPolicy = new iam.PolicyStatement({
      actions: [
        'rds-db:connect'
      ],
      resources: [
        `arn:aws:rds-db:${region}:${accountID}:dbuser:*/${rdsLambdaDBUser}`,
      ]
    });

    // RDS Connect policy
    const rdsConnectIamPolicy = new iam.Policy(this, 'lambda-to-rds-db-policy', {
      statements: [lambdaToRDSConnectPolicy]
    });

    // Grant the Lambda functions access to RDS DB
    createRDSUserFunction.role?.attachInlinePolicy(rdsConnectIamPolicy);
    deleteRDSUserFunction.role?.attachInlinePolicy(rdsConnectIamPolicy);
    updateRDSUserFunction.role?.attachInlinePolicy(rdsConnectIamPolicy);

    // Default bus rule to match new IAM Identity Center users events
    const createSSOUserRule = new Rule(this, 'AddUserToGroupRule', {
      description: 'Add RDS user when an IAM Identity Center user is added to a group',
      eventPattern: {
        source: ["Lambda function: forward-create-event"],
      },
      eventBus: ssoBus,
    });

    // Default bus rule to match delete IAM Identity Center user events
    const deleteSSOUserRule = new Rule(this, 'DeleteSSOUserRule', {
      description: 'Deletes RDS user when user is deleted from IAM Identity Center',
      eventPattern: {
        source: ["Lambda function: forward-delete-event"],
      },
      eventBus: ssoBus,
    });

    // Rule to match IAM Identity Center username-change (rename) events
    const updateSSOUserRule = new Rule(this, 'UpdateSSOUserRule', {
      description: 'Renames RDS user when an IAM Identity Center username changes',
      eventPattern: {
        source: ["Lambda function: forward-update-event"],
      },
      eventBus: ssoBus,
    });

    // Add Lambda Functions as targets to the respective EventBridge Rules
    const deleteFunctionTarget = new events_targets.LambdaFunction(deleteRDSUserFunction, {
      deadLetterQueue: deliveryDLQ,
    });
    createSSOUserRule.addTarget(new events_targets.LambdaFunction(createRDSUserFunction, {
      deadLetterQueue: deliveryDLQ,
    }));
    deleteSSOUserRule.addTarget(deleteFunctionTarget);
    updateSSOUserRule.addTarget(new events_targets.LambdaFunction(updateRDSUserFunction, {
      deadLetterQueue: deliveryDLQ,
    }));

    // Minimal operational alarms: sync execution failures and dead letters.
    // Wire alarm actions to your alerting SNS topic as needed.
    new cloudwatch.Alarm(this, 'createUserErrorsAlarm', {
      alarmDescription: 'SSO-to-RDS user provisioning Lambda is failing',
      metric: createRDSUserFunction.metricErrors({ period: Duration.minutes(5) }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    new cloudwatch.Alarm(this, 'deleteUserErrorsAlarm', {
      alarmDescription: 'SSO-to-RDS user de-provisioning Lambda is failing',
      metric: deleteRDSUserFunction.metricErrors({ period: Duration.minutes(5) }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    new cloudwatch.Alarm(this, 'updateUserErrorsAlarm', {
      alarmDescription: 'SSO-to-RDS username-change (rename) Lambda is failing',
      metric: updateRDSUserFunction.metricErrors({ period: Duration.minutes(5) }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    new cloudwatch.Alarm(this, 'failedEventsAlarm', {
      alarmDescription: 'SSO-to-RDS sync events have been dead-lettered',
      metric: failedEventsQueue.metricApproximateNumberOfMessagesVisible({ period: Duration.minutes(5) }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    /* Reconciliation: scheduled convergence of the database to Identity
       Center. Provides the initial bulk sync of pre-existing group members
       and heals drift from missed or failed events. Resolves the identity
       store at deploy time; in cross-account deployments replace this with
       a reader role in the Identity Center account. */
    const identityStoreID = new ImportedIamIdc(this, "importedIdcRds", {
      TargetRegion: region,
    }).idcID;

    const reconcileFunction: lambda.Function = new lambda.Function(this, 'reconcileFunction', {
      memorySize: 256,
      timeout: Duration.minutes(5),
      runtime: Runtime.PYTHON_3_12,
      handler: 'handler.handler',
      vpc: lambdaVPC,
      allowPublicSubnet: true, // Not needed with private subnets
      securityGroups: [lambdaSG],
      layers: [coreLayer],
      environment: {
        RDS_DB_USER: rdsLambdaDBUser,
        RDS_DB_EP: rdsClusterEPAddr,
        RDS_DB_PORT: rdsDBPort,
        RDS_DB_ENGINE: rdsEngine,
        DDB_TABLE: rdsUserTable.tableName,
        IDENTITYSTORE_ID: identityStoreID,
        IAM_IDC_GROUP_NAMES: props.groupNames,
        NOTIFICATION_TOPIC_ARN: props.notificationTopicArn ?? '',
      },
      logGroup: centralLogGroup,
      code: lambda.Code.fromAsset(path.join(__dirname, '../functions/reconcile-function'))
    });

    rdsUserTable.grantReadWriteData(reconcileFunction);
    reconcileFunction.role?.attachInlinePolicy(new iam.Policy(this, 'reconcile-rds-db-policy', {
      statements: [lambdaToRDSConnectPolicy],
    }));
    reconcileFunction.role?.attachInlinePolicy(new iam.Policy(this, 'reconcile-identitystore-policy', {
      statements: [new iam.PolicyStatement({
        actions: [
          'identitystore:ListGroups',
          'identitystore:ListGroupMemberships',
          'identitystore:DescribeUser',
        ],
        resources: [
          'arn:aws:identitystore:::user/*',
          'arn:aws:identitystore:::membership/*',
          'arn:aws:identitystore:::group/*',
          `arn:aws:identitystore::${accountID}:identitystore/${identityStoreID}`,
        ],
      })],
    }));

    new Rule(this, 'reconcileSchedule', {
      description: 'Periodic SSO-to-RDS reconciliation',
      schedule: Schedule.rate(Duration.hours(1)),
      targets: [new events_targets.LambdaFunction(reconcileFunction, {
        deadLetterQueue: deliveryDLQ,
      })],
    });

    new cloudwatch.Alarm(this, 'reconcileErrorsAlarm', {
      alarmDescription: 'SSO-to-RDS reconciliation Lambda is failing',
      metric: reconcileFunction.metricErrors({ period: Duration.minutes(5) }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    /* Operational alerts: the update and reconcile functions publish an SNS
       alert when a username change deletes a pre-existing legacy database
       user. Grant publish whenever a notification topic is configured. */
    if (props.notificationTopicArn) {
      const snsPublish = new iam.PolicyStatement({
        actions: ['sns:Publish'],
        resources: [props.notificationTopicArn],
      });
      updateRDSUserFunction.addToRolePolicy(snsPublish);
      reconcileFunction.addToRolePolicy(snsPublish);
    }

    /* VPC endpoints let the in-VPC Lambdas reach AWS services without a NAT.
       A VPC can only have one gateway route / private-DNS interface endpoint
       per service, so only the first deployment in a VPC creates them;
       additional same-VPC deployments set createVpcEndpoints: false and reuse
       the shared endpoints. */
    if (props.createVpcEndpoints !== false) {
      // Interface endpoint for IAM Identity Center Store
      const vpeIDC = new InterfaceVpcEndpoint(this, 'VpcEpIDC', {
        vpc: lambdaVPC,
        service: new InterfaceVpcEndpointService(`com.amazonaws.${region}.identitystore`),
        privateDnsEnabled: true,
        open: false,
        subnets: {
          availabilityZones: lambdaVPC.availabilityZones.slice(0,2),
        }
      });

      // Gateway endpoint for DynamoDB
      new GatewayVpcEndpoint(this, 'VpcEpDDB', {
        vpc: lambdaVPC,
        service: GatewayVpcEndpointAwsService.DYNAMODB
      });

      vpeIDC.connections.allowDefaultPortFrom(lambdaSG, 'Allow from Lambda');

      // Interface endpoint for SNS (alerts), only when notifications are on
      if (props.notificationTopicArn) {
        const vpeSNS = new InterfaceVpcEndpoint(this, 'VpcEpSNS', {
          vpc: lambdaVPC,
          service: new InterfaceVpcEndpointService(`com.amazonaws.${region}.sns`),
          privateDnsEnabled: true,
          open: false,
          subnets: {
            availabilityZones: lambdaVPC.availabilityZones.slice(0, 2),
          }
        });
        vpeSNS.connections.allowDefaultPortFrom(lambdaSG, 'Allow from Lambda');
      }
    }

    // Output Lambda SG and RDS SG changed by CDK
    new CfnOutput(this, 'lambdaSGOut', { value: lambdaSG.securityGroupId });
    new CfnOutput(this, 'rdsSGOut', { value: dbSG.securityGroupId });

  }
}
