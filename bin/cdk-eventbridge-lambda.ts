#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib';
import { NewSSOUserToRDS } from '../lib/cdk-eventbridge-lambda-stack';
import { EventBridgeSSOLambda } from '../lib/cdk-eventbridge-idc-stack';
import { LambdaSNSFailureNotification } from '../lib/cdk-lambda-sns-stack';
import { OutputsStack } from '../lib/cdk-outputs-stack';
import { stackId } from '../lib/naming';

const app = new cdk.App();

const env = process.env.CDK_ENV || "dev";
const context = app.node.tryGetContext(env);

if (!context) {
    throw new Error(`No context found for environment "${env}" in cdk.json`);
}

// Identity Center account and region (shared across all target clusters)
const idcAccountID = context.IDC_ACCOUNT_ID;
const idcRegion = context.IDC_REGION;
const envIDC = { region: idcRegion, account: idcAccountID };

/* Multiple deployments: one full stack-set per target RDS cluster/instance.
   Each cluster entry carries its own key (name prefix), account/region,
   cluster id, provisioner user, group mapping and notification email. An
   empty key reproduces the original un-prefixed names, so an existing
   single-cluster deployment is left untouched. */
const clusters = (context.clusters ?? []) as any[];
if (clusters.length === 0) {
    throw new Error(`No clusters configured for environment "${env}" in cdk.json`);
}

const seenKeys = new Set<string>();
for (const cluster of clusters) {
    const prefix: string = cluster.key ?? "";

    // Keys become part of physical resource names and SSM paths, so keep them
    // simple and guarantee uniqueness across deployments in the same account.
    if (!/^[a-zA-Z0-9]*$/.test(prefix)) {
        throw new Error(`Invalid cluster key "${prefix}": use only letters and digits (empty allowed for the default deployment)`);
    }
    if (seenKeys.has(prefix)) {
        throw new Error(`Duplicate cluster key "${prefix}" in cdk.json; keys must be unique`);
    }
    seenKeys.add(prefix);

    const envRDS = { region: cluster.RDS_REGION, account: cluster.RDS_ACCOUNT_ID };

    let notificationDestination = undefined;
    if (cluster.NOTIFICATION_EMAIL != null) {
        notificationDestination = new LambdaSNSFailureNotification(app, stackId(prefix, 'LambdaSNSFailureNotificationStack'), {
            env: envRDS,
            prefix,
            email: cluster.NOTIFICATION_EMAIL,
        });
    }

    const outputsStack = new OutputsStack(app, stackId(prefix, 'Outputs'), {
        env: envRDS,
        prefix,
        rdsClusterId: cluster.RDS_CLUSTER_ID,
        rdsDbUser: cluster.RDS_DB_USER,
        rdsAccountId: cluster.RDS_ACCOUNT_ID,
        rdsRegion: cluster.RDS_REGION,
    });

    new EventBridgeSSOLambda(app, stackId(prefix, 'EventBridgeSSOLambda'), {
        env: envIDC,
        prefix,
        rdsAccountId: cluster.RDS_ACCOUNT_ID,
        rdsRegion: cluster.RDS_REGION,
        groupNames: cluster.IAM_IDC_GROUP_NAMES,
    });

    const rdsStack = new NewSSOUserToRDS(app, stackId(prefix, 'EventBridgeLambdaRDS'), {
        env: envRDS,
        prefix,
        idcAccountId: idcAccountID,
        groupNames: cluster.IAM_IDC_GROUP_NAMES,
        onFailureDest: notificationDestination?.notifyFailureDest,
        notificationTopicArn: notificationDestination?.topicArn,
        createVpcEndpoints: cluster.CREATE_VPC_ENDPOINTS,
    });

    rdsStack.addDependency(outputsStack);
}
