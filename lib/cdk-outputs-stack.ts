import * as cdk from 'aws-cdk-lib';
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from 'constructs';
import { ImportedRDSCluster } from './imported-rds-cluster';
import { resourceName, ssmPath } from './naming';

interface OutputsStackProps extends cdk.StackProps {
    // Name prefix for this deployment (empty for the default un-prefixed one)
    readonly prefix: string;
    readonly rdsClusterId: string;
    readonly rdsDbUser: string;
    readonly rdsAccountId: string;
    readonly rdsRegion: string;
}

export class OutputsStack extends cdk.Stack {
    constructor(scope: Construct, id: string, props: OutputsStackProps) {
      super(scope, id, props);

      const { prefix, rdsClusterId, rdsDbUser, rdsAccountId, rdsRegion } = props;

      // Existing RDS Cluster to get info from
      const existingRdsCluster = new ImportedRDSCluster(this, 'existingRDS', {
        TargetRegion: rdsRegion,
        TargetAccount: rdsAccountId,
        DBClusterIdentifier: rdsClusterId
      });

      // SSM parameters to hold exported values
      // Needed for values that are required at synth time
      new ssm.StringParameter(this, "vpcIdString", {
        parameterName: ssmPath(prefix, "rdsVpcId"),
        stringValue: existingRdsCluster.vpc
      });

      new ssm.StringParameter(this, "rdsDBPortString", {
        parameterName: ssmPath(prefix, "rdsDBPort"),
        stringValue: existingRdsCluster.port
      });

      new ssm.StringParameter(this, "rdsLambdaDBUser", {
        parameterName: ssmPath(prefix, "rdsLambdaDBUser"),
        stringValue: rdsDbUser
      });

      // Cfn outputs to hold exported values
      new cdk.CfnOutput(this, 'rdsClusterEPAddr', {
        value: existingRdsCluster.endpoint,
        exportName: resourceName(prefix, 'rdsClusterEPAddr')
      });

      new cdk.CfnOutput(this, 'dbSgID', {
        value: existingRdsCluster.vpcSgId,
        exportName: resourceName(prefix, 'dbSgID')
      });

      new cdk.CfnOutput(this, 'rdsDBPort', {
        value: existingRdsCluster.port,
        exportName: resourceName(prefix, 'rdsDBPort')
      });

      new cdk.CfnOutput(this, 'rdsVpcID', {
        value: existingRdsCluster.vpc,
        exportName: resourceName(prefix, 'rdsVpcID')
      });

      new cdk.CfnOutput(this, 'rdsEngine', {
        value: existingRdsCluster.engine,
        exportName: resourceName(prefix, 'rdsEngine')
      });

    }
}