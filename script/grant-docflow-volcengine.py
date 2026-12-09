"""Plan, apply and verify the company Volcengine setup for DocFlow."""

import argparse
import hashlib
import json
import os
import re
import sys

from docflow_volcengine_setup import (
    SERVICE_ROLES,
    PreflightError,
    api_key_store,
    canonical,
    check_knowledge_key,
    ensure_service_roles,
    existing_api_key,
    issue_api_key,
    prepare_api_key_issuer,
    service_role_templates,
)

REGION = "cn-beijing"
IAM_VERSION = "2018-01-01"
PROJECT_VERSION = "2021-08-01"
KB_READ_ACTIONS = ("vikingdb:GetCollectionBriefInfo", "vikingdb:GetCollectionInfo", "vikingdb:SearchKnowledge")
KB_ADD_ACTION = "vikingdb:AddDocument"


def checked(pattern):
    def parse(value):
        if not re.fullmatch(pattern, value):
            raise argparse.ArgumentTypeError("invalid identifier or wildcard")
        return value
    return parse


def allow(actions, resources):
    return {"Effect": "Allow", "Action": sorted(set(actions)), "Resource": sorted(set(resources))}


def policy_plan(args):
    bucket = f"trn:tos:::{args.bucket}"
    prefixes = {args.raw_prefix, args.media_prefix, args.kb_prefix, args.media_small_prefix}
    objects = [f"{bucket}/{prefix}/*" for prefix in prefixes]
    policies = {"tos": {"Statement": [
        allow(["tos:ListBucket"], [bucket]),
        allow(["tos:GetObject", "tos:PutObject"], objects),
    ]}}
    if args.full or args.allow_delete_objects:
        policies["tos"]["Statement"].append(allow(["tos:DeleteObject"], objects))
    if args.kb_resource:
        kb = f"trn:ark:{REGION}:{args.account}:knowledgebase/{args.kb_resource}"
        document_actions = set(args.kb_doc_action)
        if args.full:
            document_actions.update(action for action in full_doc_actions(args).values() if action)
            document_actions.add(KB_ADD_ACTION)
        policies["kb"] = {"Statement": [allow((*KB_READ_ACTIONS, *document_actions), [kb])]}
    plan = []
    for kind, policy in policies.items():
        fingerprint = canonical([args.account, args.project, args.user, policy])
        suffix = hashlib.sha256(fingerprint.encode()).hexdigest()[:16]
        plan.append({"name": f"DocFlow-{kind}-{suffix}", "policy": policy})
    return plan


def full_doc_actions(args):
    return {"doc/list": args.kb_list_action, "doc/info": args.kb_info_action, "doc/delete": args.kb_delete_action}


class CloudError(Exception):
    def __init__(self, action, metadata):
        error = metadata.get("Error") or {}
        # Do not print arbitrary SDK errors, request headers or credentials.
        def safe(value):
            return value if re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", str(value or "")) else "unknown"
        self.code = safe(error.get("Code"))
        super().__init__(f"{action} failed ({self.code}, request ID: {safe(metadata.get('RequestId'))})")


def verify_bucket(access, secret, token, args):
    import tos
    from tos.enum import GranteeType

    client = tos.TosClientV2(access, secret, f"tos-{REGION}.volces.com", REGION,
                            security_token=token, request_timeout=15, max_retry_count=0)
    try:
        buckets = client.list_buckets(project_name=args.project).buckets
        if not any(b.name == args.bucket and b.location == REGION and b.project_name == args.project for b in buckets):
            raise PreflightError("Target bucket was not found in the selected project and Beijing region.")
        acl = client.get_bucket_acl(args.bucket)
        if str(acl.owner.id) != args.account or not acl.grants or any(
            grant.grantee.type != GranteeType.Grantee_User or str(grant.grantee.id) != args.account
            for grant in acl.grants
        ):
            raise PreflightError("Target bucket ACL is not owner-only. No policy was applied.")
    except tos.exceptions.TosError as exc:
        raise CloudError("TOS bucket preflight", {
            "Error": {"Code": getattr(exc, "code", None)}, "RequestId": getattr(exc, "request_id", None),
        }) from None
    finally:
        client.close()


def run_online(args, plan):
    from volcenginesdkcore import ApiClient, Configuration
    from volcenginesdkcore.rest import ApiException
    from volcenginesdkcore.universal import UniversalApi, UniversalInfo

    config = Configuration()
    config.ak = os.getenv("VOLCENGINE_ACCESS_KEY", "").strip()
    config.sk = os.getenv("VOLCENGINE_SECRET_KEY", "").strip()
    config.session_token = os.getenv("VOLCENGINE_SESSION_TOKEN", "").strip()
    config.region = REGION
    if not (config.ak and config.sk):
        raise PreflightError("Set administrator VOLCENGINE_ACCESS_KEY and VOLCENGINE_SECRET_KEY in the process environment.")
    config.debug = False
    api = UniversalApi(ApiClient(config))

    def call(action, params, *, service="iam", version=IAM_VERSION):
        info = UniversalInfo(method="GET", service=service, version=version, action=action)
        try:
            response = api.do_call(info, params, _request_timeout=15)
        except ApiException as exc:
            try:
                metadata = json.loads(exc.body or "{}").get("ResponseMetadata") or {}
            except (ValueError, AttributeError, TypeError):
                metadata = {}
            raise CloudError(action, metadata) from None
        metadata = response.get("ResponseMetadata") or {}
        if metadata.get("Error"):
            raise CloudError(action, metadata)
        result = response.get("Result", {})
        if not isinstance(result, dict):
            raise PreflightError(f"Unexpected {action} result.")
        return result

    caller = call("GetCallerIdentity", {}, service="sts")
    if str(caller.get("AccountId")) != args.account:
        raise PreflightError("Administrator credential does not belong to the specified company account.")
    user = call("GetUser", {"UserName": args.user}).get("User") or {}
    if str(user.get("AccountId")) != args.account or user.get("UserName") != args.user:
        raise PreflightError("Target IAM user did not match the specified account and username.")
    verify_bucket(config.ak, config.sk, config.session_token or None, args)

    roles = []
    if args.full and not args.roles_configured_in_console:
        roles, sha256 = service_role_templates(call, args.account, SERVICE_ROLES)
        if args.apply and sha256 != args.accept_role_template_sha256:
            raise PreflightError("Review these account-level role policies, then supply the current template SHA-256.")

    issuance = None
    if args.issue_api_key:
        store, target = api_key_store(args.account, args.user, args.issue_api_key)
        key_id = existing_api_key(call, args.user, args.issue_api_key)
        saved = store.get_password(target, args.user)
        if key_id:
            if not saved or json.loads(saved).get("Id") != key_id:
                raise PreflightError("The named API Key does not match this Windows vault. Inspect IAM.")
            print("Named API Key exists and has a local vault entry; it will not be created again.", file=sys.stderr)
        else:
            if saved:
                raise PreflightError("A Windows vault entry exists without a matching API Key name in IAM. Inspect both.")
            issuance = (prepare_api_key_issuer(config, args), args, store, target)

    def matching(action, params, field, key, target, version=IAM_VERSION):
        offset = 0
        while True:
            result = call(action, {**params, "Limit": 100, "Offset": offset, "Query": target}, version=version)
            items = result.get(field) or []
            total = int(result["Total"])
            for item in items:
                if item.get(key) == target:
                    return item
            offset += len(items)
            if offset >= total:
                return None
            if not items:
                raise PreflightError(f"Unexpected {action} pagination.")

    def project_policies():
        member = matching("ListProjectIdentities", {"ProjectName": args.project, "IdentityType": "User"},
                          "ProjectUsers", "UserName", args.user, PROJECT_VERSION)
        return {p.get("PolicyName") for p in (member or {}).get("Policy") or [] if p.get("PolicyType") == "Custom"}

    attached = project_policies()
    missing = []
    for entry in plan:
        name, desired = entry["name"], entry["policy"]
        existing = matching("ListPolicies", {}, "PolicyMetadata", "PolicyName", name)
        if existing is None:
            if name in attached:
                raise PreflightError(f"Policy {name} is attached but could not be read.")
            missing.append(entry)
            continue
        actual = call("GetPolicy", {"PolicyName": name, "PolicyType": "Custom"}).get("Policy") or {}
        document = actual.get("PolicyDocument")
        if isinstance(document, str):
            document = json.loads(document)
        if document != desired:
            raise PreflightError(f"Existing policy {name} differs from this preview. It will not be reused or overwritten.")

    if args.verify:
        print("Read-only preflight passed. Review the policy, effective bucket privacy and KB actions.", file=sys.stderr)
        return

    for entry in missing:
        name = entry["name"]
        call("CreatePolicy", {"PolicyName": name, "PolicyDocument": canonical(entry["policy"]),
                              "Description": "DocFlow scoped application access"})
        print(f"Created {name}", file=sys.stderr)
    if roles:
        ensure_service_roles(call, roles, CloudError)
    for entry in plan:
        name = entry["name"]
        if name not in attached:
            call("AttachPolicyInProject", {
                "PrincipalName": args.user, "PrincipalType": "User", "PolicyName": name,
                "PolicyType": "Custom", "ProjectName.1": args.project,
            }, version=PROJECT_VERSION)
            print(f"Attached {name} in {args.project}", file=sys.stderr)
    if not {entry["name"] for entry in plan} <= project_policies():
        raise PreflightError("Write calls returned, but not all bindings are visible yet. Recheck after IAM propagation.")
    if issuance is not None:
        issue_api_key(*issuance)
    print("Project bindings verified.", file=sys.stderr)
    if args.issue_api_key:
        try:
            check_knowledge_key(args, vault_name=args.issue_api_key)
        except PreflightError as exc:
            raise PreflightError(f"Bindings applied and key exists, but data-plane checks are incomplete: {exc} "
                                 "Rerun --check-knowledge-key after IAM propagation.") from None
    else:
        print("Run --check-knowledge-key to verify the company key.", file=sys.stderr)
    print("Verify a private TOS import before switching application credentials.", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    name = checked(r"[A-Za-z0-9_.@+=-]{1,64}")
    prefix = checked(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*")
    parser.add_argument("--account", required=True, type=checked(r"[0-9]{5,20}"))
    parser.add_argument("--project", required=True, type=name)
    parser.add_argument("--user", required=True, type=name)
    parser.add_argument("--bucket", required=True, type=checked(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]"))
    parser.add_argument("--raw-prefix", default="rag-agent", type=prefix)
    parser.add_argument("--media-prefix", default="rag-agent", type=prefix)
    parser.add_argument("--kb-prefix", default="docflow-kb-small", type=prefix)
    parser.add_argument("--media-small-prefix", default="docflow-media-small", type=prefix)
    parser.add_argument("--allow-delete-objects", action="store_true")
    parser.add_argument("--kb-resource", type=checked(r"kb-[a-z0-9]{1,64}"))
    parser.add_argument("--full", action="store_true", help="require all DocFlow capabilities before applying")
    parser.add_argument("--kb-doc-action", action="append", default=[],
                        type=checked(r"vikingdb:(?:Add|Get|List|Delete)(?:Doc|Document)(?:s|Info)?"),
                        help="repeat only for document actions confirmed in the IAM editor by the administrator")
    for flag, verb in (("list", "List"), ("info", "(?:Get|Info|Describe)"), ("delete", "(?:Delete|Remove)")):
        parser.add_argument(f"--kb-{flag}-action",
                            type=checked(rf"vikingdb:(?:{verb}(?:Doc|Document)[A-Za-z0-9]{{0,32}}|(?:Docs?|Documents?){verb})"),
                            help="official IAM document action confirmed by the administrator")
    roles = parser.add_mutually_exclusive_group()
    roles.add_argument("--accept-role-template-sha256", type=checked(r"[0-9a-f]{64}"),
                       help="explicit approval of the exact account-level policies printed by --verify")
    roles.add_argument("--roles-configured-in-console", action="store_true",
                       help="administrator already authorized KB-to-TOS in the product console")
    key = parser.add_mutually_exclusive_group()
    key.add_argument("--issue-api-key", type=name, metavar="NAME", help="issue an IAM API Key into local Windows vault")
    key.add_argument("--key-configured-in-console", action="store_true", help="administrator uses a separately issued company key")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true", help="read-only checks with administrator credentials")
    mode.add_argument("--apply", action="store_true", help="create policies and attach to the project IAM user")
    mode.add_argument("--check-knowledge-key", action="store_true", help="read-only KB checks using hidden interactive input")
    parser.add_argument("--check-doc-id", type=checked(r"[A-Za-z0-9_-]{1,128}"))
    parser.add_argument("--check-vault-key", type=name, metavar="NAME",
                        help="test a previously issued API Key from the current Windows user's vault")
    parser.add_argument("--confirm-private-bucket", action="store_true", help="administrator checked effective public access is off")
    args = parser.parse_args()
    if args.bucket == "mediaai" and args.account == "2118597748":
        parser.error("mediaai was observed public and in Guangzhou; use a private Beijing bucket.")
    if args.kb_doc_action and not args.kb_resource:
        parser.error("--kb-doc-action requires --kb-resource")
    if (args.full or args.check_knowledge_key) and not args.kb_resource:
        parser.error("Full setup and knowledge key verification require --kb-resource")
    if not args.full and (any(full_doc_actions(args).values()) or args.issue_api_key or args.key_configured_in_console
                          or args.accept_role_template_sha256 or args.roles_configured_in_console):
        parser.error("Document mappings, API Key issuance and role flags require --full")
    if args.full and args.kb_doc_action:
        parser.error("Full setup uses --kb-list-action, --kb-info-action and --kb-delete-action, not --kb-doc-action")
    if (args.check_doc_id or args.check_vault_key) and not args.check_knowledge_key:
        parser.error("--check-doc-id and --check-vault-key require --check-knowledge-key")
    if args.apply and not args.confirm_private_bucket:
        parser.error("--apply requires --confirm-private-bucket after checking Bucket Policy and public access")
    missing = [path for path, action in full_doc_actions(args).items() if not action] if args.full else []
    if args.full and args.apply:
        if missing:
            parser.error(f"Full setup cannot apply without confirmed actions for: {', '.join(missing)}")
        if len(set(full_doc_actions(args).values())) != 3:
            parser.error("Use three distinct document actions")
        if not (args.issue_api_key or args.key_configured_in_console):
            parser.error("Full setup needs --issue-api-key NAME or --key-configured-in-console")
        if not (args.accept_role_template_sha256 or args.roles_configured_in_console):
            parser.error("Run --verify and approve the role templates, or authorize via the product console")
    if args.check_knowledge_key:
        try:
            check_knowledge_key(args)
        except PreflightError as exc:
            sys.exit(str(exc))
        except ImportError:
            sys.exit("Install keyring to verify a Windows vault entry, or use hidden interactive input.")
        except Exception as exc:
            sys.exit(f"Key verification failed ({type(exc).__name__}). No credential was printed.")
        return
    plan = policy_plan(args)
    preview = {"account": args.account, "project": args.project, "user": args.user,
               "bucket_region": REGION, "policies": plan}
    if args.full:
        preview.update({
            "unconfirmed_document_actions": missing,
            "service_roles_to_review": [] if args.roles_configured_in_console else sorted(SERVICE_ROLES),
            "api_key": args.issue_api_key or ("provided separately" if args.key_configured_in_console else "not selected"),
            "apply_status": "blocked: unresolved document actions" if missing else "requires administrator approval",
        })
    print(json.dumps(preview, indent=2), flush=True)
    if args.verify or args.apply:
        try:
            run_online(args, plan)
        except ImportError:
            sys.exit("Install volcengine-python-sdk and tos; install volcengine and keyring as well for Windows API Key issuance.")
        except (PreflightError, CloudError) as exc:
            sys.exit(str(exc))
        except Exception as exc:
            sys.exit(f"Operation failed ({type(exc).__name__}). Check status before retrying.")


if __name__ == "__main__":
    main()
