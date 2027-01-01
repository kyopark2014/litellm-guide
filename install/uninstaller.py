#!/usr/bin/env python3
"""LiteLLM uninstaller — remove all AWS resources created by installer.py.

Deletes (in order):
  ECS service/task definitions/cluster → ALB/listeners/TG → RDS + subnet group
  → Secrets (incl. shared litellmmapikey) → IAM roles → Security groups → CloudWatch log group
  → ECR repository (curl image) → local install/.state-<stack>.json

Not deleted (not created by installer.py): default VPC/subnets, ECS
service-linked role, ACM certificates, Route 53 records. Certificates and DNS
records that point at the stack are listed at the end for manual cleanup.

Exit code is 1 if anything could not be deleted; re-running is safe.

Usage:
  python install/uninstaller.py --region us-west-2 --stack-name litellm --dry-run
  python install/uninstaller.py --region us-west-2 --stack-name litellm --yes
  python install/uninstaller.py --yes --keep-state --keep-ecr
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError

INSTALL_DIR = Path(__file__).resolve().parent
# The only image tag the install procedure pushes (see installer.py).
ECR_IMAGE_TAG = "main-stable-curl"
# Copy of the master key that other projects read. Not created by installer.py
# and not named after the stack, so it is removed only with the default stack.
DEFAULT_STACK = "litellm"
SHARED_SECRET_ID = "litellmmapikey"

NOT_FOUND = {
    "ClusterNotFoundException",
    "ServiceNotFoundException",
    "ServiceNotActiveException",
    "LoadBalancerNotFound",
    "TargetGroupNotFound",
    "ListenerNotFound",
    "DBInstanceNotFound",
    "DBSubnetGroupNotFoundFault",
    "ResourceNotFoundException",
    "RepositoryNotFoundException",
    "NoSuchEntity",
    "InvalidGroup.NotFound",
}


@dataclass
class Config:
    region: str
    stack_name: str


def state_path(stack_name: str) -> Path:
    return INSTALL_DIR / f".state-{stack_name}.json"


def _ok(msg: str) -> None:
    print(f"  ✓ {msg}")


def _skip(msg: str) -> None:
    print(f"  - {msg}")


def _warn(msg: str) -> None:
    print(f"  ! {msg}")


def _code(e: Exception) -> str:
    return e.response.get("Error", {}).get("Code", "") if isinstance(e, ClientError) else ""


class Uninstaller:
    def __init__(self, cfg: Config, *, dry_run: bool) -> None:
        self.cfg = cfg
        self.dry_run = dry_run
        self.session = boto3.Session(region_name=cfg.region)
        self.failures: list[str] = []
        self.found = 0  # resources that actually exist
        self.manual: list[str] = []

    def client(self, name: str, **kwargs):
        return self.session.client(name, **kwargs)

    def fail(self, msg: str) -> None:
        self.failures.append(msg)
        _warn(msg)

    def lookup(self, desc: str, fn, **kwargs):
        """Read call. None means not found; other errors are recorded as failures."""
        try:
            return fn(**kwargs)
        except ClientError as e:
            if _code(e) not in NOT_FOUND:
                self.fail(f"lookup {desc}: {e}")
            return None

    def delete(self, desc: str, fn, *, retry_on: tuple = (), timeout: int = 600, **kwargs) -> bool:
        """Delete call, retried while AWS still reports a dependency."""
        if self.dry_run:
            print(f"  [dry-run] {desc}")
            return True
        deadline = time.time() + timeout
        waiting = False
        while True:
            try:
                fn(**kwargs)
                _ok(desc)
                return True
            except ClientError as e:
                if _code(e) in NOT_FOUND:
                    _skip(f"{desc} (not found)")
                    return True
                if _code(e) in retry_on and time.time() < deadline:
                    if not waiting:
                        print(f"  … waiting to {desc} ({_code(e)})")
                        waiting = True
                    time.sleep(10)
                    continue
                self.fail(f"{desc}: {e}")
                return False

    # ── ECS ──────────────────────────────────────────────────────────────
    def ecs(self) -> None:
        ecs = self.client("ecs")
        stack = self.cfg.stack_name
        cluster, service = f"{stack}-cluster", f"{stack}-service"

        resp = self.lookup(service, ecs.describe_services, cluster=cluster, services=[service])
        live = [s for s in (resp or {}).get("services", []) if s.get("status") != "INACTIVE"]
        if live:
            self.found += 1
            if self.delete(f"delete service {service}", ecs.delete_service,
                           cluster=cluster, service=service, force=True) and not self.dry_run:
                try:
                    ecs.get_waiter("services_inactive").wait(cluster=cluster, services=[service])
                except (ClientError, BotoCoreError) as e:
                    self.fail(f"wait for service {service} to stop: {e}")
        else:
            _skip(f"service {service} (not found)")

        self.task_definitions(ecs, f"{stack}-task")

        resp = self.lookup(cluster, ecs.describe_clusters, clusters=[cluster])
        if any(c.get("status") == "ACTIVE" for c in (resp or {}).get("clusters", [])):
            self.found += 1
            self.delete(
                f"delete cluster {cluster}", ecs.delete_cluster, cluster=cluster,
                retry_on=("ClusterContainsTasksException", "ClusterContainsServicesException",
                          "UpdateInProgressException"),
            )
        else:
            _skip(f"cluster {cluster} (not found)")

    def task_definitions(self, ecs, family: str) -> None:
        """Deregister and delete: revisions hold DATABASE_URL (with password) in plain text."""
        def list_arns(status: str) -> list[str]:
            arns: list[str] = []
            try:
                pages = ecs.get_paginator("list_task_definitions").paginate(
                    familyPrefix=family, status=status)
                for page in pages:
                    arns.extend(page.get("taskDefinitionArns", []))
            except ClientError as e:
                self.fail(f"list {status} task definitions: {e}")
            return arns

        active, inactive = list_arns("ACTIVE"), list_arns("INACTIVE")
        if not active and not inactive:
            _skip(f"task definitions {family} (not found)")
            return
        self.found += 1

        for arn in active:
            if self.delete(f"deregister {arn.split('/')[-1]}", ecs.deregister_task_definition,
                           taskDefinition=arn):
                inactive.append(arn)

        if self.dry_run:
            print(f"  [dry-run] delete {len(inactive)} task definition revision(s) of {family}")
            return
        for i in range(0, len(inactive), 10):  # API limit: 10 per call
            batch = inactive[i:i + 10]
            try:
                resp = ecs.delete_task_definitions(taskDefinitions=batch)
            except ClientError as e:
                self.fail(f"delete task definitions: {e}")
                continue
            for f in resp.get("failures", []):
                self.fail(f"delete task definition {f.get('arn')}: {f.get('reason')}")
            _ok(f"delete {len(batch) - len(resp.get('failures', []))} task definition revision(s)")

    # ── ALB ──────────────────────────────────────────────────────────────
    def load_balancer(self) -> None:
        elbv2 = self.client("elbv2")
        alb, tg = f"{self.cfg.stack_name}-alb", f"{self.cfg.stack_name}-tg"

        resp = self.lookup(alb, elbv2.describe_load_balancers, Names=[alb])
        for lb in (resp or {}).get("LoadBalancers", []):
            self.found += 1
            arn = lb["LoadBalancerArn"]
            listeners = (self.lookup("listeners", elbv2.describe_listeners,
                                     LoadBalancerArn=arn) or {}).get("Listeners", [])
            self.note_external(elbv2, lb, listeners)
            for listener in listeners:
                self.delete(f"delete listener :{listener.get('Port')}", elbv2.delete_listener,
                            ListenerArn=listener["ListenerArn"])
            if self.delete(f"delete ALB {alb}", elbv2.delete_load_balancer,
                           LoadBalancerArn=arn) and not self.dry_run:
                try:
                    elbv2.get_waiter("load_balancers_deleted").wait(LoadBalancerArns=[arn])
                except (ClientError, BotoCoreError) as e:
                    self.fail(f"wait for ALB {alb} deletion: {e}")
        if not resp:
            _skip(f"ALB {alb} (not found)")

        resp = self.lookup(tg, elbv2.describe_target_groups, Names=[tg])
        for group in (resp or {}).get("TargetGroups", []):
            self.found += 1
            self.delete(f"delete target group {tg}", elbv2.delete_target_group,
                        retry_on=("ResourceInUse",), TargetGroupArn=group["TargetGroupArn"])
        if not resp:
            _skip(f"target group {tg} (not found)")

    def note_external(self, elbv2, lb: dict, listeners: list[dict]) -> None:
        """Record hand-made HTTPS resources (certificates, DNS records). Read-only."""
        dns = lb["DNSName"].lower()
        certs: set[str] = set()
        for listener in listeners:
            if listener.get("Protocol") != "HTTPS":
                continue
            resp = self.lookup("certificates", elbv2.describe_listener_certificates,
                               ListenerArn=listener["ListenerArn"])
            certs.update(c["CertificateArn"] for c in (resp or {}).get("Certificates", []))
        self.manual += [f"ACM certificate: {arn}" for arn in sorted(certs)]

        try:
            r53 = self.client("route53")
            for zones in r53.get_paginator("list_hosted_zones").paginate():
                for zone in zones["HostedZones"]:
                    pages = r53.get_paginator("list_resource_record_sets").paginate(
                        HostedZoneId=zone["Id"])
                    for page in pages:
                        for rec in page["ResourceRecordSets"]:
                            targets = [rec.get("AliasTarget", {}).get("DNSName", "")]
                            targets += [r["Value"] for r in rec.get("ResourceRecords", [])]
                            if any(dns in t.lower() for t in targets):
                                self.manual.append(
                                    f"Route 53 record: {rec['Name']} ({rec['Type']}) "
                                    f"in zone {zone['Name']}")
        except ClientError as e:
            _warn(f"could not search Route 53: {e}")
        self.manual.append(f"DNS records in other accounts/providers that point to {dns}")

    # ── RDS ──────────────────────────────────────────────────────────────
    def database(self) -> bool:
        """Returns False if the DB instance is still there."""
        rds = self.client("rds")
        db_id, group = f"{self.cfg.stack_name}-db", f"{self.cfg.stack_name}-db-subnets"
        gone = True

        before = len(self.failures)
        resp = self.lookup(db_id, rds.describe_db_instances, DBInstanceIdentifier=db_id)
        if resp:
            self.found += 1
            if resp["DBInstances"][0].get("DBInstanceStatus") != "deleting":
                gone = self.delete(
                    f"delete DB instance {db_id}", rds.delete_db_instance,
                    retry_on=("InvalidDBInstanceState",), timeout=1200,
                    DBInstanceIdentifier=db_id,
                    SkipFinalSnapshot=True, DeleteAutomatedBackups=True,
                )
            if gone and not self.dry_run:
                print("  … waiting for RDS deletion (several minutes)…")
                try:
                    rds.get_waiter("db_instance_deleted").wait(
                        DBInstanceIdentifier=db_id,
                        WaiterConfig={"Delay": 30, "MaxAttempts": 60})
                    _ok(f"RDS {db_id} deleted")
                except (ClientError, BotoCoreError) as e:
                    self.fail(f"wait for RDS {db_id} deletion: {e}")
                    gone = False
        elif len(self.failures) > before:
            gone = False
        else:
            _skip(f"DB instance {db_id} (not found)")

        if self.lookup(group, rds.describe_db_subnet_groups, DBSubnetGroupName=group):
            self.found += 1
            if gone:
                self.delete(f"delete DB subnet group {group}", rds.delete_db_subnet_group,
                            DBSubnetGroupName=group)
        else:
            _skip(f"DB subnet group {group} (not found)")
        return gone

    # ── Secrets ──────────────────────────────────────────────────────────
    def secrets(self) -> None:
        sm = self.client("secretsmanager")
        sids = [f"{self.cfg.stack_name}/{s}" for s in ("master-key", "db-password")]
        if self.cfg.stack_name == DEFAULT_STACK:
            sids.append(SHARED_SECRET_ID)
        for sid in sids:
            if self.lookup(sid, sm.describe_secret, SecretId=sid):
                self.found += 1
                self.delete(f"delete secret {sid}", sm.delete_secret,
                            SecretId=sid, ForceDeleteWithoutRecovery=True)
            else:
                _skip(f"secret {sid} (not found)")

    # ── IAM ──────────────────────────────────────────────────────────────
    def other_regions_using_stack(self) -> list[str]:
        """IAM role names are global, so another region may share them."""
        cluster = f"{self.cfg.stack_name}-cluster"
        used: list[str] = []
        resp = self.lookup("regions", self.client("ec2").describe_regions)
        for item in (resp or {}).get("Regions", []):
            region = item["RegionName"]
            if region == self.cfg.region:
                continue
            try:
                found = self.client("ecs", region_name=region).describe_clusters(
                    clusters=[cluster])["clusters"]
            except (ClientError, BotoCoreError) as e:
                _warn(f"could not check {region} for {cluster}: {_code(e) or e}")
                continue
            if any(c.get("status") == "ACTIVE" for c in found):
                used.append(region)
        return used

    def iam_roles(self) -> None:
        iam = self.client("iam")
        roles = [f"{self.cfg.stack_name}-ecs-{kind}-role" for kind in ("exec", "task")]
        existing = [r for r in roles if self.lookup(r, iam.get_role, RoleName=r)]
        for role in set(roles) - set(existing):
            _skip(f"role {role} (not found)")
        if not existing:
            return
        self.found += len(existing)

        shared = self.other_regions_using_stack()
        if shared:
            _skip(f"keep roles {', '.join(existing)}: stack also runs in {', '.join(shared)}")
            return

        for role in existing:
            if self.dry_run:
                print(f"  [dry-run] delete role {role} (and its policies)")
                continue
            try:
                for page in iam.get_paginator("list_attached_role_policies").paginate(RoleName=role):
                    for p in page["AttachedPolicies"]:
                        iam.detach_role_policy(RoleName=role, PolicyArn=p["PolicyArn"])
                for page in iam.get_paginator("list_role_policies").paginate(RoleName=role):
                    for name in page["PolicyNames"]:
                        iam.delete_role_policy(RoleName=role, PolicyName=name)
            except ClientError as e:
                self.fail(f"remove policies of {role}: {e}")
                continue
            self.delete(f"delete role {role}", iam.delete_role, RoleName=role)

    # ── Security groups ──────────────────────────────────────────────────
    def security_groups(self) -> None:
        ec2 = self.client("ec2")
        stack = self.cfg.stack_name
        vpcs = (self.lookup("default VPC", ec2.describe_vpcs,
                            Filters=[{"Name": "isDefault", "Values": ["true"]}]) or {}).get("Vpcs", [])
        # Same scope as installer.py (default VPC); never match same names in other VPCs.
        scope = ({"Name": "vpc-id", "Values": [vpcs[0]["VpcId"]]} if vpcs
                 else {"Name": "tag:Stack", "Values": [stack]})

        groups: list[tuple[str, dict]] = []
        for name in (f"{stack}-db-sg", f"{stack}-task-sg", f"{stack}-alb-sg"):
            resp = self.lookup(name, ec2.describe_security_groups,
                               Filters=[{"Name": "group-name", "Values": [name]}, scope])
            matches = (resp or {}).get("SecurityGroups", [])
            groups += [(name, sg) for sg in matches]
            if not matches:
                _skip(f"SG {name} (not found)")
        self.found += len(groups)

        # Revoke rules first: the groups reference each other.
        for name, sg in groups:
            if sg.get("IpPermissions"):
                self.delete(f"revoke ingress of {name}", ec2.revoke_security_group_ingress,
                            GroupId=sg["GroupId"], IpPermissions=sg["IpPermissions"])
        # ENIs of the ALB/tasks/RDS can linger for minutes after those are gone.
        for name, sg in groups:
            self.delete(f"delete SG {name} ({sg['GroupId']})", ec2.delete_security_group,
                        retry_on=("DependencyViolation",), GroupId=sg["GroupId"])

    # ── Logs / ECR ───────────────────────────────────────────────────────
    def log_group(self) -> None:
        logs = self.client("logs")
        name = f"/ecs/{self.cfg.stack_name}"
        resp = self.lookup(name, logs.describe_log_groups, logGroupNamePrefix=name)
        if any(g["logGroupName"] == name for g in (resp or {}).get("logGroups", [])):
            self.found += 1
            self.delete(f"delete log group {name}", logs.delete_log_group, logGroupName=name)
        else:
            _skip(f"log group {name} (not found)")

    def ecr_repository(self) -> None:
        ecr = self.client("ecr")
        repo = self.cfg.stack_name
        if not self.lookup(repo, ecr.describe_repositories, repositoryNames=[repo]):
            _skip(f"ECR repository {repo} (not found)")
            return
        self.found += 1
        tags: set[str] = set()
        try:
            for page in ecr.get_paginator("describe_images").paginate(repositoryName=repo):
                for image in page["imageDetails"]:
                    tags.update(image.get("imageTags", []))
        except ClientError as e:
            self.fail(f"list images in {repo}: {e}")
            return
        extra = tags - {ECR_IMAGE_TAG}
        if extra:
            # Holds images the install procedure did not push: leave it alone.
            self.fail(f"ECR repository {repo} kept: it has other tags {sorted(extra)}. "
                      f"Delete it yourself, or use --keep-ecr.")
            return
        self.delete(f"delete ECR repository {repo}", ecr.delete_repository,
                    repositoryName=repo, force=True)


def uninstall_stack(
    cfg: Config,
    *,
    dry_run: bool = False,
    keep_state: bool = False,
    keep_ecr: bool = False,
) -> bool:
    """Remove every resource of this stack. Returns True if nothing failed."""
    un = Uninstaller(cfg, dry_run=dry_run)
    account = un.client("sts").get_caller_identity()["Account"]
    stack = cfg.stack_name

    print(f"Uninstalling LiteLLM stack '{stack}' in {cfg.region} (account {account})"
          + (" [DRY-RUN]" if dry_run else ""))
    print("=" * 60)

    print("\n[1/9] ECS service, task definitions, cluster")
    un.ecs()
    print("\n[2/9] ALB, listeners, target group")
    un.load_balancer()
    print("\n[3/9] RDS PostgreSQL")
    db_gone = un.database()
    print("\n[4/9] Secrets Manager")
    if db_gone:
        un.secrets()
    else:
        _skip("keep secrets: the DB still exists and needs them")
    print("\n[5/9] IAM roles")
    un.iam_roles()
    print("\n[6/9] Security groups")
    un.security_groups()
    print("\n[7/9] CloudWatch Logs")
    un.log_group()
    print("\n[8/9] ECR repository")
    if keep_ecr:
        _skip(f"keep ECR repository {stack}")
    else:
        un.ecr_repository()

    print("\n[9/9] Local state file")
    path = state_path(stack)
    if not path.is_file():
        _skip(f"{path} (not present)")
    elif keep_state:
        _skip(f"keep {path}")
    elif un.failures:
        _skip(f"keep {path}: uninstall is incomplete")
    elif not un.found:
        _skip(f"keep {path}: nothing was found (check the account and region)")
    elif dry_run:
        print(f"  [dry-run] remove {path}")
    else:
        path.unlink()
        _ok(f"removed {path}")

    print("\n" + "=" * 60)
    if un.failures:
        print(f"INCOMPLETE: {len(un.failures)} problem(s). Fix them and re-run.")
        for item in un.failures:
            print(f"  ! {item}")
    elif not un.found:
        print(f"No resources of stack '{stack}' found in account {account}, {cfg.region}.")
    elif dry_run:
        print("Dry-run complete. Re-run with --yes to delete.")
    else:
        print(f"Stack '{stack}' uninstalled.")
    if un.manual:
        print("\nNot created by installer.py, so not deleted. Review manually:")
        for item in un.manual:
            print(f"  - {item}")
    print("Default VPC / subnets were not deleted (account shared).")
    return not un.failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Remove all LiteLLM resources created by install/installer.py",
    )
    parser.add_argument("--region", default="us-west-2")
    parser.add_argument("--stack-name", default="litellm")
    parser.add_argument("--yes", "-y", action="store_true",
                        help="Confirm destructive uninstall (required unless --dry-run)")
    parser.add_argument("--dry-run", action="store_true",
                        help="List existing resources without deleting")
    parser.add_argument("--keep-state", action="store_true",
                        help="Keep install/.state-<stack>.json after uninstall")
    parser.add_argument("--keep-ecr", action="store_true",
                        help="Keep the ECR repository with the curl image")
    args = parser.parse_args(argv)

    cfg = Config(region=args.region, stack_name=args.stack_name)

    if not args.dry_run and not args.yes:
        print(
            f"This will permanently delete stack '{cfg.stack_name}' in {cfg.region}\n"
            f"(ECS, ALB, RDS and its data, Secrets, IAM, SGs, logs, ECR, state file).\n"
            f"Re-run with --yes to confirm, or --dry-run to preview."
        )
        return 1

    if not args.dry_run:
        confirm = input(f"Type the stack name '{cfg.stack_name}' to confirm uninstall: ").strip()
        if confirm != cfg.stack_name:
            print("Aborted (name mismatch).")
            return 1

    ok = uninstall_stack(cfg, dry_run=args.dry_run, keep_state=args.keep_state,
                         keep_ecr=args.keep_ecr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
