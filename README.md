# Welcome to SSO sync to Amazon RDS project (v2 fork)

This solution syncs SSO users from AWS IAM Identity Center to Amazon RDS databases.

## Changes in this fork

This fork hardens the upstream sample for production use. All changes were
verified end-to-end against Aurora PostgreSQL with real CloudTrail-driven
events:

1. **Multiple groups per user work on PostgreSQL.** User creation is
   idempotent and membership in additional groups grants additional roles.
   Removal from one group revokes only that group's role; the database user
   is dropped only when the last mapped membership is removed or the user is
   deleted from Identity Center.
2. **identitystore API changes sync too.** New EventBridge rules cover
   `CreateGroupMembership` / `DeleteGroupMembership` / `DeleteUser` from the
   public identitystore API (CLI, SDK, Terraform), in addition to the
   console/SCIM (`sso-directory`) events. Membership IDs are tracked in
   DynamoDB so membership deletions (which carry only a membership ID) can be
   resolved.
3. **Robust de-provisioning.** Drops terminate the user's active sessions
   and reassign owned objects to the provisioner first, so `DROP USER` no
   longer fails with dependency errors and leaves orphaned active accounts.
4. **Stale-event fencing.** Delete events older than the user's last
   successful sync are ignored, closing a race where retried removals could
   destroy a user re-provisioned moments earlier.
5. **Scheduled reconciliation.** An hourly Lambda converges the database to
   Identity Center: initial bulk sync of pre-existing members, healing of
   missed events, revocation of stale roles, and removal of orphaned managed
   users. Invoke it manually for onboarding.
6. **No silent failures.** Executions that exhaust retries land in the SNS
   notification (now properly formatted) or a `SSO-RDS-Sync-Failed-Events`
   queue; EventBridge delivery failures dead-letter; CloudWatch alarms cover
   sync errors and dead letters. Username collisions with unmanaged database
   users alert instead of silently skipping.
7. **Hardening.** SQL identifiers are composed safely and validated
   (identity-provider names are untrusted input); DynamoDB uses on-demand
   billing with point-in-time recovery.
8. **MySQL parity.** All of the above works on Aurora MySQL as well:
   granted roles are activated via `SET DEFAULT ROLE ALL` (previously synced
   users got inert roles until they ran `SET ROLE` manually), revocation
   uses `REVOKE IF EXISTS` for idempotency, and drops kill the user's
   active sessions first. Verified end-to-end against Aurora MySQL 3
   (IAM-auth login with roles active at connect, selective revocation,
   session-killing drops, and reconciliation).
9. **Username changes sync to the database.** A username change in Identity
   Center (`UpdateUser`, via console/SCIM or the identitystore API) renames
   the database user in place instead of leaving the renamed identity without
   access and the old user orphaned. Reconciliation renames rather than
   orphaning too. If a user already exists under the new name, the old user is
   deleted (not renamed) and an email alert names the deleted user.
10. **Centralized, retained logging.** Every component — the Identity
    Center-side forwarders, the create/delete/update and reconcile functions,
    and the SNS notifier — logs to a single CloudWatch log group with an
    explicit retention, instead of scattered per-function groups that never
    expired.
11. **Enforced TLS with certificate validation.** Lambda-to-database
    connections require TLS and validate the server certificate and hostname
    against the bundled RDS CA (`global-bundle.pem`) — PostgreSQL
    `sslmode=verify-full`, MySQL `ssl_verify_identity` — closing a gap where
    the connection set no SSL mode at all.
12. **Multiple deployments in one account/region.** The stacks can be deployed
    once per target RDS cluster/instance in the same account and region. Each
    deployment is namespaced by a short key (prefix) applied to every shared
    physical name — event buses, queues, SSM parameters, exports, the central
    log group — and to the stack IDs, so deployments never collide. An empty
    key reproduces the original un-prefixed names for a single-cluster
    deployment.

## Fork changes in detail, with examples

The examples below use a user `jane.doe` (Identity Center user ID
`44c84468-...`), two Identity Center groups `DBA` and `Analytics` mapped via
`"IAM_IDC_GROUP_NAMES": "DBA,Analytics"`, and matching pre-created database
roles.

### 1. Multiple groups per user (PostgreSQL)

**Upstream behavior:** adding a user who already has a database account to a
second mapped group crashed with `role "jane.doe" already exists`, because
PostgreSQL has no `CREATE USER IF NOT EXISTS` and the handler always ran
`CREATE USER`. After three failed attempts the event was dropped and the
second role was never granted.

**Now:** creation is idempotent and existing managed users take a
grant-only path.

```
# jane.doe is already in DBA and synced; add her to Analytics:
aws identitystore create-group-membership \
  --identity-store-id d-9067eff6d4 \
  --group-id <analytics-group-id> \
  --member-id UserId=44c84468-...

# create-user function log:
#   User already managed by this solution, granting role only
#   Granting role Analytics to user jane.doe

-- PostgreSQL result (both roles accumulate):
SELECT ARRAY(SELECT b.rolname FROM pg_auth_members m
             JOIN pg_roles b ON m.roleid=b.oid WHERE m.member=r.oid)
FROM pg_roles r WHERE r.rolname='jane.doe';
--  {rds_iam,DBA,Analytics}
```

### 2. Group removal revokes a role instead of dropping the user

**Upstream behavior:** removal from *any* mapped group executed `DROP USER`,
even when the user was still a member of other mapped groups — one group
change destroyed all of the user's database access.

**Now:** the DynamoDB mapping records which roles the solution granted:

```
{ "userID": "44c84468-...", "username": "jane.doe",
  "lastSyncTime": "2026-08-17T09:00:00Z",
  "roles": { "DBA":       {"groupId": "...", "membershipId": "..."},
             "Analytics": {"groupId": "...", "membershipId": "..."} } }
```

Removal from one group revokes only that group's role; the user is dropped
only when the last mapped role is removed (or the Identity Center user is
deleted):

```
# Remove jane.doe from Analytics (console, SCIM, or API):
#   delete-user function log:
#     Revoking role Analytics from user jane.doe
#     User jane.doe still holds mapped roles ['DBA'], keeping the user

# Remove jane.doe from DBA as well:
#     Revoking role DBA from user jane.doe
#     No mapped roles left for user jane.doe, dropping the user
```

Removal events for users this solution never provisioned (e.g. members that
pre-date deployment) are now a logged no-op instead of an error:

```
#   User ID 44c84468-... is not managed by this solution, nothing to delete
```

### 3. Changes made through the identitystore API sync too

**Upstream behavior:** the EventBridge rules only matched CloudTrail events
from `sso-directory.amazonaws.com`, which the console and SCIM emit. Changes
made with the CLI, SDKs, or Terraform are logged as
`identitystore.amazonaws.com` events (`CreateGroupMembership`,
`DeleteGroupMembership`, `DeleteUser`) and were silently ignored — the
database never changed and nothing was logged.

**Now:** additional rules match the identitystore API events. Because
`DeleteGroupMembership` events carry *only* a membership ID (no user or
group), the create path records `m#<membershipId>` lookup items in DynamoDB
(resolving the ID via `GetGroupMembershipId` when the event doesn't carry
it), and the delete path resolves them back to a user and role:

```
# This now provisions a database user (it did nothing upstream):
aws identitystore create-group-membership \
  --identity-store-id d-9067eff6d4 \
  --group-id <dba-group-id> --member-id UserId=44c84468-...

# And this revokes the DBA role (membership ID resolved from DynamoDB):
aws identitystore delete-group-membership \
  --identity-store-id d-9067eff6d4 --membership-id f4489438-...
```

### 4. De-provisioning survives owned objects and kicks out live sessions

**Upstream behavior (PostgreSQL):** if the user owned any object,
`DROP USER` failed with `DependentObjectsStillExist`; after three async
attempts the event was dropped, leaving an orphaned *active* database
account for a user who had just been de-provisioned. Open connections also
survived de-provisioning until the user chose to disconnect.

**Now** the drop sequence is:

```sql
-- 1. terminate the user's active sessions
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'jane.doe';
-- 2. take membership of the doomed role (RDS provisioner is not a superuser;
--    PG16 CREATEROLE grants it ADMIN on created roles, not membership)
GRANT "jane.doe" TO CURRENT_USER;
-- 3. hand over/clean up everything the user owns
REASSIGN OWNED BY "jane.doe" TO CURRENT_USER;
DROP OWNED BY "jane.doe";
-- 4. now this cannot fail on dependencies
DROP USER IF EXISTS "jane.doe";
```

Observable result: a `psql` session held open by the user terminates with
`FATAL: terminating connection due to administrator command`, and tables the
user owned belong to `sso_provisioner` afterwards.

### 5. Stale delete events are fenced out (race fix)

**Upstream behavior (observed live):** a failed removal queues async
retries. If the user is re-added in the meantime, a *stale retry* runs after
the re-provisioning and deletes the fresh user — Identity Center says the
user is in the group, the database has no user, and no alarm fires because
the stale retry "succeeded".

**Now:** forwarders propagate the CloudTrail `eventTime`, the create path
stores it as `lastSyncTime`, and the delete path drops anything older:

```
# Timeline that used to corrupt state:
#   09:54  RemoveMemberFromGroup fails (user not synced yet) -> retries queued
#   09:56  AddMemberToGroup re-provisions jane.doe (lastSyncTime = 09:56)
#   09:57  stale retry of the 09:54 removal arrives ->
#          Ignoring stale delete event for user jane.doe
#          (event time 09:54:03Z predates last sync 09:56:45Z)
```

### 6. Scheduled reconciliation (bulk sync + drift healing)

**Upstream behavior:** the solution was purely event-driven — group members
that existed before deployment were never synced, and any missed or dropped
event became permanent drift with no way to detect or repair it.

**Now** an hourly Lambda (also invocable manually) converges the database to
Identity Center. Group names are resolved to IDs at runtime, memberships are
paginated, unmanaged database users are never touched:

```
# Initial onboarding of existing group members / manual heal:
aws lambda invoke --function-name <stack>-reconcileFunction... out.json
cat out.json
# {"ensured": 12, "granted": 3, "revoked": 1, "dropped": 2, "collisions": 0}
#   ensured    - users verified/created with rds_iam (idempotent)
#   granted    - roles granted that a membership requires but the DB lacked
#   revoked    - roles recorded in DynamoDB whose membership disappeared
#   dropped    - managed users with no remaining mapped membership
#   collisions - name clashes with unmanaged DB users (logged, skipped)
```

Reconciliation also stamps `lastSyncTime`, so in-flight stale deletes stay
fenced (see 5).

### 7. No silent failures

**Upstream behavior:** Lambda targets had no dead-letter queues and, unless
the optional e-mail notification was configured, an execution that exhausted
its retries vanished. The notification formatter also crashed on the real
payload shape and always fell back to dumping the raw event. A username
collision with a pre-existing database user returned *success*, so the
Identity Center user silently never received access.

**Now:**

* Executions that exhaust retries land in the SNS notification when
  configured, otherwise in the `SSO-RDS-Sync-Failed-Events` queue (14-day
  retention, manual redrive after fixing the cause).
* EventBridge delivery failures dead-letter to `SSO-RDS-Sync-Delivery-DLQ`.
* CloudWatch alarms fire on sync-function errors, reconciler errors, and
  dead-lettered events.
* Collisions raise and alert. Example notification (formatted fields were
  previously empty):

```
Subject: SSO to RDS user sync failed

Event type: AddMemberToGroup
User/membership: jane.doe
Failure condition: RetriesExhausted
Function: arn:aws:lambda:...:function:...-createRDSUserFunction...
Function error: Unhandled (status code 200)

Error message: Database user jane.doe already exists but is not managed
by this solution; the Identity Center user will not get database access
until the collision is resolved
```

### 8. MySQL parity

**Upstream behavior:** granted MySQL roles were inert — a synced user had to
run `SET ROLE` after every login before their permissions applied. Dropped
users kept their open connections. Revoking a role a user didn't hold could
error.

**Now** (all verified on Aurora MySQL 3):

```sql
-- grant() activates roles at login:
GRANT 'Analytics' TO 'jane.doe'@'%';
SET DEFAULT ROLE ALL TO 'jane.doe'@'%';

-- what the user sees on an IAM-auth login, with no SET ROLE:
SELECT CURRENT_ROLE();   -- `Analytics`@`%`,`DBA`@`%`

-- revoke() is idempotent:
REVOKE IF EXISTS 'Analytics' FROM 'jane.doe'@'%';

-- drop() kills sessions first (via information_schema.processlist + KILL),
-- so an open connection dies with:
--   ERROR 2013 (HY000): Lost connection to MySQL server during query
DROP USER IF EXISTS 'jane.doe';
```

The PostgreSQL-specific `REASSIGN OWNED` step has no MySQL equivalent
because MySQL drops don't fail on owned objects. Note that MySQL leaves
objects with a dropped `DEFINER` in place (pre-existing MySQL behavior) —
review views/procedures defined by de-provisioned users.

### 9. Identity Center username changes sync to the database

**Upstream behavior:** there was no rule for `UpdateUser`, so renaming a user
in Identity Center changed nothing in the database. Because the database
user's name mirrors the Identity Center username, the renamed identity could
no longer authenticate (no matching database user), while the *old* database
user was left behind — still holding `rds_iam` and its roles, still a valid
login target, and no longer tracked. The hourly reconciler made it worse,
creating a fresh user under the new name and orphaning the old one.

**Now:** `UpdateUser` rules (both `sso-directory` and the identitystore API)
forward the change; the update path renames the database user in place,
preserving its grants and owned objects. If a user under the new name already
exists (e.g. a race with a group add), the legacy old-named user is dropped
instead. Reconciliation renames in place too.

```
# Rename jane.doe -> jane.smith in Identity Center:
aws identitystore update-user \
  --identity-store-id d-9067eff6d4 --user-id 44c84468-... \
  --operations '[{"AttributePath":"userName","AttributeValue":"jane.smith"}]'

# forward-update + update-user function log:
#   Forwarded update event for user id 44c84468-... (name jane.smith)
#   Renaming DB user jane.doe to jane.smith
#   Renamed user id 44c84468-... from jane.doe to jane.smith
```

```sql
-- PostgreSQL (rename in place, grants and owned objects preserved):
ALTER USER "jane.doe" RENAME TO "jane.smith";
-- MySQL:
RENAME USER 'jane.doe'@'%' TO 'jane.smith'@'%';
```

The DynamoDB mapping keeps the stable user ID and is updated to the new
username; stale update events (older than the recorded `lastSyncTime`) are
fenced out as in change 5.

**When the new name already exists** (e.g. a group-add or reconcile
provisioned a user under the new name first), the old user is *deleted*
instead of renamed. That deletion is not silent — an SNS email alert names
the deleted user:

```
Subject: SSO to RDS: old database user deleted after username change

An Identity Center username change was processed. A database user already
existed under the NEW name, so the OLD database user was DELETED (not renamed).

Deleted OLD database user:  jane.doe
Retained NEW database user: jane.smith
Identity Center user ID:    44c84468-...

The deleted user's owned objects were reassigned to the provisioning role
during the drop. Review whether the old user owned any database objects that
need reattributing.
```

The alert requires `NOTIFICATION_EMAIL` to be configured (and its SNS
subscription confirmed); it is skipped when notifications are disabled. The
in-VPC functions reach SNS through a dedicated interface VPC endpoint.

### 10. Centralized logging for audit

**Upstream behavior:** each Lambda wrote to its own auto-created
`/aws/lambda/<function>` log group with no retention (logs never expired),
and in the intended multi-account layout the Identity Center-side and
RDS-side logs lived in different accounts — there was no single place to
audit a sync end-to-end.

**Now:** every component writes to one central CloudWatch log group with an
explicit retention, so a single sync is visible in one place — the
Identity Center-side forwarder and the RDS-side function together:

```
aws logs tail /sso-rds-sync/central --since 5m
#  ...forward-create-event...  Forwarded create event for user jane.doe
#  ...createRDSUserFunction...  Created RDS user jane.doe
#  ...createRDSUserFunction...  Granting role Analytics to user jane.doe
```

The group name is `/sso-rds-sync/<prefix>/central` (the prefix namespaces
multiple deployments in one account); retention defaults to 90 days.

### 11. Enforced TLS with certificate validation

**Upstream behavior:** the PostgreSQL connection set no `sslmode`, so the
Lambda-to-database connection was not required to be encrypted and the
server certificate was never validated — leaving the IAM-auth session open
to interception.

**Now:** the RDS global CA bundle (`global-bundle.pem`) ships in the shared
Lambda layer, and connections require TLS with full certificate and hostname
validation:

```python
# PostgreSQL (psycopg2):
psycopg2.connect(..., sslmode='verify-full', sslrootcert=CERT_PATH)
# MySQL (mysql-connector-python):
connector.connect(..., ssl_ca=CERT_PATH,
                  ssl_verify_cert=True, ssl_verify_identity=True)
```

`verify-full` / `ssl_verify_identity` validate both the certificate chain
against the bundled CA and that the hostname matches, so a connection to an
impostor endpoint fails instead of leaking IAM-auth tokens.

### 12. Multiple deployments (one per cluster) in the same account/region

**Upstream behavior:** every shared resource had a hardcoded physical name —
the `SSO-RDS-Sync-Target` / `SSO-RDS-Sync-Source` event buses, the SQS queues,
the SSM parameters, the CloudFormation exports — and the app created exactly
one set of stacks for a single `RDS_CLUSTER_ID`. Deploying a second time in the
same account and region collided on all of those names, so one Identity Center
could not sync to more than one cluster in the same account/region.

**Now** `cdk.json` takes a list of clusters, each with a `key` that prefixes
every account/region-global name and the stack IDs. Identity Center account
details are shared; everything else is per cluster:

```json
"dev": {
  "IDC_ACCOUNT_ID": "012123456789",
  "IDC_REGION": "us-east-1",
  "clusters": [
    {
      "key": "",
      "RDS_ACCOUNT_ID": "123456789012", "RDS_REGION": "us-east-1",
      "RDS_CLUSTER_ID": "database-1", "RDS_DB_USER": "sso_provisioner",
      "IAM_IDC_GROUP_NAMES": "DBA,Analytics", "NOTIFICATION_EMAIL": null
    },
    {
      "key": "sales",
      "RDS_ACCOUNT_ID": "123456789012", "RDS_REGION": "us-east-1",
      "RDS_CLUSTER_ID": "sales-aurora", "RDS_DB_USER": "sso_provisioner",
      "IAM_IDC_GROUP_NAMES": "SalesRW,SalesRO", "NOTIFICATION_EMAIL": null
    }
  ]
}
```

Each cluster gets its own stacks and its own physical resources:

```
# key ""      -> stacks Outputs, EventBridgeLambdaRDS, EventBridgeSSOLambda, ...
#               bus SSO-RDS-Sync-Target, log group /sso-rds-sync/central
# key "sales" -> stacks sales-Outputs, sales-EventBridgeLambdaRDS, ...
#               bus sales-SSO-RDS-Sync-Target, log group /sso-rds-sync/sales/central

# Deploy the "sales" cluster's set (Outputs first):
cdk deploy sales-Outputs
cdk deploy sales-EventBridgeLambdaRDS sales-EventBridgeSSOLambda \
           sales-LambdaSNSFailureNotificationStack
```

`key` must be letters/digits and unique across the list. An **empty** key
(`""`) reproduces the original un-prefixed names, so an existing single-cluster
deployment is left unchanged (a `cdk diff` shows no differences). Clusters with
distinct `IAM_IDC_GROUP_NAMES` keep per-cluster access isolation; a group name
shared across clusters provisions a user to every cluster that maps it.

**Sharing a VPC:** a VPC can only have one gateway route / private-DNS
interface endpoint per service, so only the first deployment in a given VPC
should create the identitystore, DynamoDB, and SNS VPC endpoints. Additional
deployments that share the same VPC must set `"CREATE_VPC_ENDPOINTS": false`
in their cluster entry and reuse the shared endpoints (they still get their own
prefixed buses, queues, table, and log group). Leave it unset (default `true`)
for the first deployment, or when each deployment is in its own VPC/account.

Supported database engines:
* PostgreSQL
* MySQL

It leverages IAM authentication in RDS to enable users to connect to the database with AWS credentials.

## How it works

The solution includes AWS Cloud Development Kit (CDK) stacks and code for AWS Lambda functions. In general, RDS databases aren't usually deployed in the same AWS account and region as IAM Identity Center. Therefore this solution focuses on a multi-account and/or multi-region deployment. To support it, CDK includes 3 stacks:

1. `EventBridgeSSOLambda` - deployed to the AWS account with access to IAM Identity Center. It includes Amazon EventBridge rules that listen to create and delete user events. The rules trigger corresponding Lambda functions, that enrich the event with additional information (such as username and group name), delete unnecessary details from the event, and forward the modified event to a custom EventBridge bus. The custom bus forwards all events to the target EventBridge bus in the RDS account.
2. `EventBridgeLambdaRDS` - deployed to the AWS account with the target RDS database. It includes custom EventBridge bus that listens to the events emitted by the `EventBridgeSSOLambda` stack, and triggers corresponding Lambda functions. The functions create or delete users in the target RDS database, and track record of the created users in the Amazon DynamoDB table
3. `Outputs` - deployed to the AWS account with the target RDS database. This solution doesn't create or modify RDS databases. This stack is responsible for retrieving necessary details about the existing resources like database endpoint, engine, port, VPC details and more. It helps users specify minimal necessary information instead of retrieving it manually. `EventBridgeLambdaRDS` depends on the `Outputs` stack.

![Architecture diagram](architecture_diagram_v3.png)

1. SSO administrator creates a new user in AWS IAM Identity Center 
2. AWS IAM Identity Center emits an event to Amazon EventBridge default event bus
3. Amazon EventBridge triggers the AWS Lambda function if user belongs to the configured DBA group
4. The Lambda function retrieves username from the AWS IAM Identity Center
5. The Lambda function emits a new event containing username to a custom EventBridge event bus
6. The custom bus forwards all event to the target AWS account's event bus
7. The custom event bus in the target account triggers the Lambda function
8. The Lambda function in the target account creates user in the Amazon RDS database
9. The Lambda function in the target account stores user mapping in the Amazon DynamoDB table
10. The user can now login to the database using their temporary AWS credentials

EventBridge rules trigger events for a specific group configured in the `IAM_IDC_GROUP_NAMES` variable, e.g. DBA group. You can specify multiple comma-separated group names, for example `"IAM_IDC_GROUP_NAMES": "DBA,Analytics"`. 

The implementation relies on the group name matching database (MySQL or PostgreSQL) role names, which have to be created manually.

Example for MySQL:

```
CREATE ROLE DBA;
GRANT ALL ON test.* TO DBA;
```

Example for PostgreSQL:

```
CREATE ROLE "DBA";
GRANT ALL ON table_x TO DBA;
```

When user is deleted from IAM Identity Center, there's no group membership information present in the event, therefore the Lambda functions record user ID to username mappings in a DynamoDB table. The Lambda functions get username from this table on the `DeleteUser` event. There are 3 event names configured in the EventBridge rules:

* `AddMemberToGroup`
* `RemoveMemberFromGroup`
* `DeleteUser`

EventBridge rules do not match `CreateUser` events, since user creation is covered by the `AddMemberToGroup` event.

The solution doesn't delete or create users if a user with the same username already exists in the database, but is not managed by the solution (i.e. the user ID is not recorded in the DynamoDB table). Membersip in multiple groups is not supported for a single user: when deleting user from one group, it will be deleted from the database regardless of how many groups are assigned to this user.

## Requirements

### On your AWS account side

1. Amazon RDS cluster must be configured with the IAM Authentication: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.IAMDBAuth.html
2. Amazon RDS cluster must have a username for the Lambda function. This user should have permissions to create users and grant permissions
3. IAM Identity Center must be configured with a permission set that allows new users to connect to the RDS cluster using their username. Lambda Function will create user regardless of this permission, however the user will fail to authenticate unless it's present. You can find an example policy in `policies/iam-idc-allow-rds-connect.json`
4. When using the example policy, IAM Identity Center must be configured with the following attributes for access control: `key: name`, `value: ${path:username}`. More on that here: https://docs.aws.amazon.com/singlesignon/latest/userguide/configure-abac.html

### On the workstation side

A simple way to satisfy most of the requirements for the workstation is to run the deployment process in AWS Cloud9. You can find out more about it here: https://docs.aws.amazon.com/cloud9/latest/user-guide/welcome.html

1. Make sure you have CDK installed and configured. More on that here: https://docs.aws.amazon.com/cdk/v2/guide/getting_started.html#getting_started_install
2. Make sure docker is up and running. Docker is needed to provision Lambda functions. You can install docker following the official guide here: https://docs.docker.com/engine/install/
3. Install CDK dependencies

## Configuration variables

The `cdk.json` file tells the CDK Toolkit how to execute your app. It is preconfigured with `dev` context:

```
    "dev": {
      "IDC_ACCOUNT_ID": "012123456789",
      "IDC_REGION": "us-east-1",
      "clusters": [
        {
          "key": "",
          "RDS_ACCOUNT_ID": "123456789012",
          "RDS_REGION": "us-west-1",
          "RDS_CLUSTER_ID": "database-1",
          "RDS_DB_USER": "sso_provisioner",
          "IAM_IDC_GROUP_NAMES": "DBA",
          "NOTIFICATION_EMAIL": null
        }
      ]
    }
```

Identity Center account details are shared across all target clusters; the
per-cluster settings live in the `clusters` list (add another entry to deploy
to a second cluster — see change 12):

* `IDC_ACCOUNT_ID` and `IDC_REGION` configure the environment and permissions needed to deploy resources in the IAM Identity Center account.
* `clusters` is a list with one entry per target RDS cluster/instance. Each entry's `key` is the name prefix for that deployment's stacks and resources (empty string = the original un-prefixed names); keys must be letters/digits and unique.
* `RDS_ACCOUNT_ID` and `RDS_REGION` configure the environment and permissions needed to deploy resources in the RDS account.
* `RDS_CLUSTER_ID` is used to identify the database and retrieve necessary details about it, and `RDS_DB_USER` is the user for Lambda function to connect to the database and run create/drop user queries.
* `IAM_IDC_GROUP_NAMES` is a comma-separated list of group names. It is used to filter out user groups that need access to the database.

You can configure notifications using `NOTIFICATION_EMAIL` variable (`null` means notifications are disabled). When specified, AWS CDK provisions an additional Lambda function and an Amazon SNS topic with the subscription to a specified e-mail address in a separate AWS CDK stack. If the user provisioning fails, Lambda sends the failure details using Lambda destinations. For the e-mail notifications to work, you have to confirm subscription to the Amazon SNS topic.

## Configuring administrative user for Lambda function
To succesfully assign MySQL roles, the user specified in the `RDS_DB_USER` variable must either be configured with the roles it needs to be able to assign and `WITH ADMIN OPTION`, or it has to be assigned a superuser role. For example:

```
CREATE USER sso_provisioner IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS';
GRANT 'rds_superuser_role' TO sso_provisioner;
SET DEFAULT ROLE ALL TO sso_provisioner;
```

Similar applies to PostgreSQL:

```
CREATE USER sso_provisioner;
GRANT rds_iam TO sso_provisioner;
GRANT rds_superuser TO sso_provisioner;
```

You can limit the permissions of the user according to the principle of the least privilege and based on your specific use case.

## Deploying and destroying stacks

The first step is to deploy the solution in the AWS account where you run the RDS cluster. To deploy it run:

`cdk deploy EventBridgeLambdaRDS`

In addition to `EventBridgeLambdaRDS` it deploys the `Outputs` stack to the same AWS account. This stack is needed to avoid populating necessary variables manually.

If you get an error saying `SSM parameter not available`, deploy the `Outputs` stack manually:

`cdk deploy Outputs`

The second step is to deploy the solution in the AWS account where you configured IAM Identity Center. This step can be performed independently from a separate workstation. To deploy it run:

`cdk deploy EventBridgeSSOLambda`

When deploying stacks to different accounts, it might be convinient to make use of profiles that are associated with respective credentials. For example, you can configure access to the AWS account where the IAM Identity Center is configured in a profile named `idc-Admin`, and then run the stack specifying this profile:

`cdk deploy EventBridgeSSOLambda --profile idc-Admin`

To rollback the changes, run `cdk destroy` for all the stacks you've deployed. For example:

`cdk destroy EventBridgeLambdaRDS`

`cdk destroy EventBridgeSSOLambda`

### Example end-to-end configuration and deployment

Here's an example of how you can setup client machine and deploy the solution:

1. Clone the repo

`git clone https://github.com/aws-samples/sso-sync-to-amazon-rds.git`

2. Follow instructions to install npm: https://docs.npmjs.com/downloading-and-installing-node-js-and-npm

Example for Debian/Ubuntu:

`apt install npm`

3. Follow instructions to install AWS CDK CLI: https://docs.aws.amazon.com/cdk/v2/guide/getting_started.html#getting_started_install

Example:

`npm install -g aws-cdk`

4. Install CDK dependencies. Run the following command in the project directory:

`npm install`

5. Follow instructions to install Docker: https://docs.docker.com/engine/install/

Example for Debian/Ubuntu:

`apt install docker.io`

6. Edit `cdk.json` in the project directory to include necessary variables

7. Bootstrap CDK environment (1-time procedure) and deploy stacks using the RDS account AWS credentials:

`cdk bootstrap`

`cdk deploy Outputs`

`cdk deploy EventBridgeLambdaRDS`

8. Bootstrap CDK environment (1-time procedure) and deploy stacks using the IAM Identity Center account AWS credentials:

`cdk bootstrap`

`cdk deploy EventBridgeSSOLambda`

## Example logging in

### MySQL

When a new DBA user is created in a SSO identity provider, it will be able to authenticate in the RDS cluster given the pre-requisites are satisfied. They can use `aws` cli in combination with standard `mysql` client in order to login. 

1. Set up your environment with SSO (one-time process):
    ```
    aws configure sso
    ```
    You will need to specify the default region, SSO start URL and other parameters. After that, you will be able to log in using IAM Identity Center.
2. Log in using sso credentials:
    ```
    aws sso login
    ```
    This will redirect you to a webpage where you can enter your SSO credentials and allow access from CLI
3. Retrieve token for IAM authentication with RDS using your SSO username:
    ```
    TOKEN="$(aws --profile {sso_profile_name} rds generate-db-auth-token --hostname {rds_endpoint} --port 3306 --username {username})"
    ```
    Replace `sso_profile_name`, `rds_endpoint`, `username` and if needed `port` with the correct values.
4. Download the latest certificate for RDS (one-time procedure):
    ```
    wget https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
    ```
5. Log in using `mysql` client:
    ```
    mysql -h {rds_endpoint} -u {username} --password="$TOKEN" --port=3306 --ssl-ca=global-bundle.pem
    ```
    Replace `rds_endpoint` and `username` with the respective values.

### PostgreSQL

When a new DBA user is created in a SSO identity provider, it will be able to authenticate in the RDS cluster given the pre-requisites are satisfied. They can use `aws` cli in combination with standard `psql` client in order to login. 

1. Set up your environment with SSO (one-time process):
    ```
    aws configure sso
    ```
    You will need to specify the default region, SSO start URL and other parameters. After that, you will be able to log in using IAM Identity Center.
2. Log in using sso credentials:
    ```
    aws sso login
    ```
    This will redirect you to a webpage where you can enter your SSO credentials and allow access from CLI
3. Download the latest certificate for RDS (one-time procedure):
    ```
    wget https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
    ```
4. Generate PGPASSWORD for IAM authentication with RDS using your SSO username:
    ```
    export PGPASSWORD="$(aws --profile {sso_profile_name} rds generate-db-auth-token --hostname {rds_endpoint} --port 5432 --username {username})"
    ```
    Replace `sso_profile_name`, `rds_endpoint`, `username` and if needed `port` with the correct values.
5. Log in using `psql` client and temporary access credentials:
    ```
    psql "host={rds_endpoint} port=5432 sslmode=verify-ca sslrootcert=global-bundle.pem dbname={db_name} user={username}"
    ```
    Replace `rds_endpoint`, `db_name` and `username` with the respective values.

## Useful commands

* `npm run build`       compile typescript to js
* `npm run watch`       watch for changes and compile
* `cdk deploy`          deploy this stack to your AWS account
* `cdk diff`            compare deployed stack with current state
* `cdk synth`           emits the synthesized CloudFormation template
* `cdk destroy`         deletes this stack from your AWS account
* `cdk ls`              lists available stacks
* `cdk context --reset` resets CDK context with cached variables
