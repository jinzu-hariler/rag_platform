"""Administrator-only setup helpers for Volcengine service roles and API keys."""

import getpass
import hashlib
import json
import re
import sys
import warnings
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


KB_ENDPOINT = "https://api-knowledgebase.mlp.cn-beijing.volces.com"
SERVICE_ROLES = {"ServiceRoleForArk": "ark", "ServiceRoleForVikingdb": "vikingdb"}


class PreflightError(ValueError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def service_role_templates(call, account, service_roles):
    roles = []
    for name, service in sorted(service_roles.items()):
        result = call("GetServiceLinkedRoleTemplate", {"ServiceName": service})
        templates = result.get("ServiceLinkedRoleTemplate")
        if not isinstance(templates, list) or len(templates) != 1:
            raise PreflightError(f"Could not confirm a single official template for {name}; use the product console.")
        template = templates[0]
        if (template.get("RoleName") != name or template.get("ServiceName") != service
                or template.get("Status", "active") != "active" or not template.get("TrustPolicyDocument")):
            raise PreflightError(f"Unexpected template for {name}; use the product console.")
        policies = template.get("Policy") or []
        if not policies or any(not p.get("PolicyTrn") or not p.get("PolicyDocument") for p in policies):
            raise PreflightError(f"Template policies for {name} are incomplete; use the product console.")
        roles.append({
            "role": name, "service": service, "trust": json.loads(template["TrustPolicyDocument"]),
            "policies": {p["PolicyTrn"]: json.loads(p["PolicyDocument"]) for p in policies},
        })
    review = {"account": account, "service_roles": roles}
    sha256 = hashlib.sha256(canonical(review).encode()).hexdigest()
    print(json.dumps({**review, "accept_role_template_sha256": sha256}, indent=2), file=sys.stderr)
    return roles, sha256


def ensure_service_roles(call, roles, cloud_error):
    for template in roles:
        name = template["role"]
        try:
            call("CreateServiceLinkedRole", {"ServiceName": template["service"]})
        except cloud_error as exc:
            if exc.code != "RoleAlreadyExists":
                raise
        role = call("GetRole", {"RoleName": name}).get("Role") or {}
        if (role.get("RoleName") != name or role.get("IsServiceLinkedRole") != 1
                or json.loads(role.get("TrustPolicyDocument") or "{}") != template["trust"]):
            raise PreflightError(f"{name} did not match the reviewed role. Check IAM before retrying.")
        attached = call("ListAttachedRolePolicies", {"RoleName": name}).get("AttachedPolicyMetadata") or []
        if not template["policies"].keys() <= {policy.get("PolicyTrn") for policy in attached}:
            raise PreflightError(f"{name} is missing reviewed service policies. Check IAM before retrying.")
        print(f"Confirmed {name}; private object access still requires an import test.", file=sys.stderr)


def api_key_store(account, user, name):
    if sys.platform != "win32":
        raise PreflightError("Automatic API Key issuance requires Windows Credential Manager; otherwise create it in IAM.")
    from keyring.backends.Windows import WinVaultKeyring

    return WinVaultKeyring(), f"DocFlow Volcengine {account}/{user}/{name}"


def existing_api_key(call, user, name):
    result = call("ListApiKeys", {"UserName": user, "Limit": 1000, "Offset": 0})
    items = result["ApiKeys"] or []
    if len(items) < int(result["Total"]):
        raise PreflightError("Could not inspect all existing API Keys. Inspect IAM.")
    matches = [item for item in items if item.get("Name") == name]
    if not matches:
        return None
    if len(matches) != 1 or matches[0].get("Status") != "active" or not matches[0].get("Id"):
        raise PreflightError("The named API Key is ambiguous or inactive. Inspect IAM.")
    return matches[0]["Id"]


def prepare_api_key_issuer(config, args):
    from volcengine.Credentials import Credentials
    from volcengine.auth.SignerV4 import SignerV4
    from volcengine.base.Request import Request as SigningRequest

    host = "iam.volcengineapi.com"
    request = SigningRequest()
    request.set_schema("https")
    request.set_host(host)
    request.set_method("POST")
    request.set_path("/")
    request.set_query({"Action": "CreateApiKey", "Version": "2018-01-01"})
    request.set_headers({"Host": host, "Content-Type": "application/x-www-form-urlencoded"})
    request.set_body(urlencode({"UserName": args.user, "Name": args.issue_api_key}))

    def issue():
        SignerV4.sign(request, Credentials(config.ak, config.sk, "iam", config.region, config.session_token))
        req = Request(request.build(), data=request.body.encode(), headers=request.headers, method="POST")
        try:
            with build_opener(NoRedirect()).open(req, timeout=15) as response:
                payload = json.load(response)
        except HTTPError as exc:
            raise PreflightError(f"CreateApiKey failed (HTTP {exc.code}); check IAM before retrying.") from None
        except (URLError, TimeoutError, ValueError):
            raise PreflightError("CreateApiKey response unavailable; check IAM before retrying.") from None
        if (payload.get("ResponseMetadata") or {}).get("Error"):
            raise PreflightError("CreateApiKey was not confirmed; check IAM before retrying.")
        return (payload.get("Result") or {}).get("ApiKey") or {}

    return issue


def issue_api_key(issue, args, store, target):
    key = issue()
    if not key.get("Id") or not key.get("Secret") or "*" in key["Secret"]:
        raise PreflightError("CreateApiKey returned without a complete key. Inspect IAM; do not retry blindly.")
    try:
        store.set_password(target, args.user, canonical({"Id": key["Id"], "Secret": key["Secret"]}))
    except Exception:
        raise PreflightError("API Key was created but could not be saved. Check IAM and disable the unused key.") from None
    print(f"API Key saved to Windows Credential Manager as {target}; no credential was printed.", file=sys.stderr)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_knowledge_key(args, *, vault_name=None):
    vault_name = vault_name or args.check_vault_key
    if vault_name:
        store, target = api_key_store(args.account, args.user, vault_name)
        saved = store.get_password(target, args.user)
        if not saved:
            raise PreflightError("API Key not found in this Windows user's Credential Manager.")
        key = json.loads(saved)["Secret"]
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                key = getpass.getpass("Company knowledge API Key (input hidden): ").strip()
            except (getpass.GetPassWarning, EOFError):
                raise PreflightError("Use a local interactive terminal for hidden input.") from None
    if not re.fullmatch(r"[!-~]+", key):
        raise PreflightError("Enter the full Bearer value without whitespace.")

    opener = build_opener(NoRedirect())
    target = {"resource_id": args.kb_resource}

    def request(path, payload):
        req = Request(f"{KB_ENDPOINT}/api/knowledge/{path}", method="POST",
                      headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                      data=canonical({**target, **payload}).encode())
        try:
            with opener.open(req, timeout=15) as response:
                result = json.load(response)
        except HTTPError as exc:
            raise PreflightError(f"{path} failed (HTTP {exc.code}). Check key and resource permissions.") from None
        except (URLError, TimeoutError, ValueError):
            raise PreflightError(f"{path} did not return a usable response.") from None
        if not isinstance(result, dict) or result.get("code") not in (0, "0") or not isinstance(result.get("data"), dict):
            raise PreflightError(f"{path} did not return success. Check key and resource permissions.")
        print(f"{path} succeeded.", file=sys.stderr)
        return result["data"]

    request("collection/info", {})
    rows = request("doc/list", {"offset": 0, "limit": 1}).get("doc_list") or []
    doc_id = args.check_doc_id or (rows[0].get("doc_id") if rows else None)
    if doc_id:
        info = request("doc/info", {"doc_id": doc_id})
        status = (info.get("status") or {}).get("process_status")
        if str(status) in {"0", "1", "2"}:
            print(f"Reported process_status: {status}", file=sys.stderr)
    else:
        raise PreflightError("Document status was not tested; supply --check-doc-id for an existing document.")
    print("Read-only key checks passed. Import, search and delete were not tested.", file=sys.stderr)
