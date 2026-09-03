/**
 * Naming helpers for multi-deployment support.
 *
 * The solution can be deployed more than once in the same account and region,
 * one deployment per target RDS cluster/instance. Each deployment is
 * identified by a short `prefix` (the cluster `key` in cdk.json). Every
 * account/region-global physical name (event bus, SQS queue, SSM parameter,
 * CloudFormation export) must therefore be namespaced by that prefix.
 *
 * An empty prefix intentionally yields the original, un-prefixed names so an
 * existing single-cluster deployment keeps its resources unchanged.
 */

/** Physical resource / CloudFormation export name, e.g. `sales-SSO-RDS-Sync-Target`. */
export function resourceName(prefix: string, base: string): string {
  return prefix ? `${prefix}-${base}` : base;
}

/** SSM parameter path, e.g. `/ssotordssync/sales/rdsDBPort`. */
export function ssmPath(prefix: string, base: string): string {
  return prefix ? `/ssotordssync/${prefix}/${base}` : `/ssotordssync/${base}`;
}

/** CDK stack construct id, e.g. `sales-EventBridgeLambdaRDS`. */
export function stackId(prefix: string, base: string): string {
  return prefix ? `${prefix}-${base}` : base;
}

/**
 * Name of the single central CloudWatch log group all components of a
 * deployment write to, e.g. `/sso-rds-sync/sales/central` (or
 * `/sso-rds-sync/central` for the default deployment). Computed identically
 * in every stack so they share one group.
 */
export function centralLogGroupName(prefix: string): string {
  return prefix ? `/sso-rds-sync/${prefix}/central` : `/sso-rds-sync/central`;
}
