#!/usr/bin/env python3
"""Create or update one Gitea repo from the reference repo's protection rules.

Reads the reference repo and fails before any write if that data is missing.
Never modifies the reference repo, never removes team access, and never adds
deploy keys. The token comes from GITEA_TOKEN and is not printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_TEAMS = ("Bots", "Renovate", "AgentBox")
REPO_SETTINGS = {
    "private": True,
    "allow_merge_commits": True,
    "allow_squash_merge": True,
    "allow_rebase": True,
    "allow_rebase_explicit": True,
    "default_merge_style": "merge",
    "default_delete_branch_after_merge": True,
    "default_allow_maintainer_edit": False,
    "has_actions": True,
    "has_pull_requests": True,
}


class SetupError(Exception):
    """A required read failed or the requested setup cannot be applied."""


class Client:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + "/api/v1" + path,
            data=data,
            method=method,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"token {self.token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                parsed = {"message": "request failed"}
            return exc.code, parsed


def pages(client: Client, path: str) -> list[Any]:
    items: list[Any] = []
    page = 1
    while True:
        sep = "&" if "?" in path else "?"
        status, data = client.request("GET", f"{path}{sep}limit=50&page={page}")
        if status != 200 or not isinstance(data, list):
            raise SetupError(f"GET {path} failed with HTTP {status}")
        items.extend(data)
        if len(data) < 50:
            return items
        page += 1


def require(status: int, data: Any, what: str) -> Any:
    if status != 200:
        raise SetupError(f"cannot read {what}: HTTP {status}")
    return data


def rule_for(rules: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    for rule in rules:
        if rule.get("rule_name") == name or rule.get("branch_name") == name:
            return rule
    return None


def workflow_checks(client: Client, org: str, repo: str, branch: str) -> list[str]:
    status, listing = client.request(
        "GET",
        f"/repos/{org}/{repo}/contents/.gitea/workflows?ref={urllib.parse.quote(branch)}",
    )
    if status == 404:
        return []
    if status != 200 or not isinstance(listing, list):
        raise SetupError(f"cannot read workflows for {org}/{repo}: HTTP {status}")
    checks: list[str] = []
    for entry in listing:
        name = entry.get("name") or ""
        if not name.endswith((".yaml", ".yml")):
            continue
        status, payload = client.request(
            "GET",
            f"/repos/{org}/{repo}/contents/.gitea/workflows/{urllib.parse.quote(name)}?ref={urllib.parse.quote(branch)}",
        )
        if status != 200 or not isinstance(payload, dict):
            raise SetupError(f"cannot read workflow {name}: HTTP {status}")
        import base64

        import yaml

        text = base64.b64decode(payload.get("content") or "").decode()
        doc = yaml.safe_load(text) or {}
        trigger = doc.get("on", doc.get(True))
        events = trigger if isinstance(trigger, list) else [trigger] if isinstance(trigger, str) else list(trigger or {})
        if "pull_request" not in events and "pull_request_target" not in events:
            continue
        workflow = doc.get("name") or name.rsplit(".", 1)[0]
        for job in doc.get("jobs") or {}:
            checks.append(f"{workflow} / {job}")
    return checks


def user_keys(client: Client, username: str) -> list[dict[str, str]]:
    keys: list[dict[str, str]] = []
    status, data = client.request("GET", f"/users/{urllib.parse.quote(username)}/keys")
    if status != 200 or not isinstance(data, list):
        raise SetupError(f"cannot read SSH keys for {username}: HTTP {status}")
    for item in data:
        keys.append({"user": username, "kind": "ssh", "fingerprint": item.get("fingerprint") or "", "key": item.get("key") or "", "title": item.get("title") or "signing"})
    status, data = client.request("GET", f"/users/{urllib.parse.quote(username)}/gpg_keys")
    if status != 200 or not isinstance(data, list):
        raise SetupError(f"cannot read GPG keys for {username}: HTTP {status}")
    for item in data:
        keys.append({
            "user": username,
            "kind": "gpg",
            "fingerprint": item.get("key_id") or "",
            "key": item.get("public_key") or "",
            "title": item.get("key_id") or "gpg",
        })
    return keys


def team_members(client: Client, team_id: int, team_name: str) -> list[str]:
    status, data = client.request("GET", f"/teams/{team_id}/members")
    if status != 200 or not isinstance(data, list):
        raise SetupError(f"cannot read members of team {team_name}: HTTP {status}")
    return [member.get("login") or member.get("username") for member in data]


def protection_body(rule_name: str, reference: dict[str, Any], approvals: int, checks: list[str], teams: list[str], users: list[str]) -> dict[str, Any]:
    return {
        "rule_name": rule_name,
        "enable_push": False,
        "enable_push_whitelist": False,
        "require_signed_commits": True,
        "required_approvals": approvals,
        "enable_approvals_whitelist": bool(teams or users),
        "approvals_whitelist_teams": teams,
        "approvals_whitelist_username": users,
        "dismiss_stale_approvals": bool(reference.get("dismiss_stale_approvals")),
        "block_on_rejected_reviews": bool(reference.get("block_on_rejected_reviews")),
        "block_on_outdated_branch": bool(reference.get("block_on_outdated_branch")),
        "enable_merge_whitelist": bool(reference.get("enable_merge_whitelist")),
        "merge_whitelist_teams": [team for team in (reference.get("merge_whitelist_teams") or []) if team == "Owners" or team in DEFAULT_TEAMS],
        "merge_whitelist_usernames": list(reference.get("merge_whitelist_usernames") or []),
        "enable_status_check": bool(checks),
        "status_check_contexts": checks,
        "block_admin_merge_override": bool(reference.get("block_admin_merge_override")),
    }


def same_protection(current: dict[str, Any], desired: dict[str, Any]) -> bool:
    for key, value in desired.items():
        if key == "rule_name":
            continue
        got = current.get(key)
        if isinstance(value, list):
            if sorted(got or []) != sorted(value):
                return False
        elif got != value:
            return False
    return True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("GITEA_URL", "https://git.clt.milco.casa"))
    parser.add_argument("--org", default="homelab")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--reference", default="bare-metal-kubernetes")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--teams", default=",".join(DEFAULT_TEAMS))
    parser.add_argument("--approvals", type=int, default=1)
    parser.add_argument("--checks", default="auto", help="auto, none, or comma-separated contexts")
    parser.add_argument("--private", choices=("true", "false"), default="true")
    parser.add_argument("--check", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    token = os.environ.get("GITEA_TOKEN", "")
    if not token:
        print("GITEA_TOKEN is required", file=sys.stderr)
        return 1
    if args.repo == args.reference:
        print("refusing to modify the reference repo", file=sys.stderr)
        return 1
    teams = [team for team in args.teams.split(",") if team]
    if any(team not in DEFAULT_TEAMS for team in teams):
        print("teams must be chosen from Bots, Renovate, AgentBox", file=sys.stderr)
        return 1

    client = Client(args.url, token)
    try:
        ref = require(*client.request("GET", f"/repos/{args.org}/{args.reference}"), "reference repo")
        rules = pages(client, f"/repos/{args.org}/{args.reference}/branch_protections")
        reference_rule = rule_for(rules, ref.get("default_branch") or "")
        if reference_rule is None:
            raise SetupError("reference default branch has no protection rule")
        org_teams = pages(client, f"/orgs/{args.org}/teams")
        team_ids = {team.get("name"): team.get("id") for team in org_teams}
        for team in teams:
            if team not in team_ids:
                raise SetupError(f"org team {team} was not found")

        approval_teams = list(reference_rule.get("approvals_whitelist_teams") or [])
        approval_users = list(reference_rule.get("approvals_whitelist_username") or [])
        if reference_rule.get("enable_approvals_whitelist"):
            usable_teams = [team for team in approval_teams if team == "Owners" or team in teams]
            skipped = [team for team in approval_teams if team not in usable_teams]
            if skipped:
                print("reference approval teams not added to the new repo: " + ", ".join(skipped))
            if not usable_teams and not approval_users:
                raise SetupError("reference approval allowlist would leave the new repo with no reviewer")
            approval_teams = usable_teams
        else:
            approval_teams = []
            approval_users = []

        signers = set(approval_users)
        signers.update(reference_rule.get("merge_whitelist_usernames") or [])
        signers.update(reference_rule.get("push_whitelist_usernames") or [])
        for team_name in set(approval_teams) | set(reference_rule.get("merge_whitelist_teams") or []) | set(reference_rule.get("push_whitelist_teams") or []):
            if team_name not in team_ids:
                raise SetupError(f"reference team {team_name} was not found")
            signers.update(team_members(client, int(team_ids[team_name]), team_name))
        if not signers:
            raise SetupError("no trusted signing users could be determined from the reference protection")
        trusted_keys = []
        for username in sorted(signers):
            found = user_keys(client, username)
            if not found:
                raise SetupError(f"{username} has no commit-signing public key")
            trusted_keys.extend(found)
        print("trusted signing key fingerprints:")
        for item in trusted_keys:
            print(f"  {item['user']} {item['kind']} {item['fingerprint']}")

        status, current = client.request("GET", f"/repos/{args.org}/{args.repo}")
        exists = status == 200
        if status not in (200, 404):
            raise SetupError(f"cannot read {args.org}/{args.repo}: HTTP {status}")

        checks: list[str] = []
        if args.checks == "auto":
            if exists:
                checks = workflow_checks(client, args.org, args.repo, current.get("default_branch") or args.branch)
        elif args.checks != "none":
            checks = [item for item in args.checks.split(",") if item]
        print("required checks: " + (", ".join(checks) if checks else "none"))

        changes: list[str] = []
        if not exists:
            changes.append(f"create {args.org}/{args.repo}")
        desired_settings = dict(REPO_SETTINGS)
        desired_settings["private"] = args.private == "true"
        desired_settings["default_branch"] = args.branch
        if exists:
            for key, value in desired_settings.items():
                if current.get(key) != value:
                    changes.append(f"set {key}={value}")

        current_teams = []
        if exists:
            current_teams = [team.get("name") for team in pages(client, f"/repos/{args.org}/{args.repo}/teams")]
        for team in teams:
            if team not in current_teams:
                changes.append(f"add team {team}")

        desired_rule = protection_body(args.branch, reference_rule, args.approvals, checks, approval_teams, approval_users)
        renovate_rule = {
            "rule_name": "renovate/**",
            "enable_push": True,
            "enable_push_whitelist": True,
            "push_whitelist_teams": ["Renovate"],
            "push_whitelist_usernames": [],
            "require_signed_commits": True,
            "required_approvals": 0,
            "enable_status_check": False,
            "status_check_contexts": [],
        }
        current_rules = pages(client, f"/repos/{args.org}/{args.repo}/branch_protections") if exists else []
        for desired in (desired_rule, renovate_rule):
            found = rule_for(current_rules, desired["rule_name"])
            if found is None:
                changes.append(f"create protection {desired['rule_name']}")
            elif not same_protection(found, desired):
                changes.append(f"update protection {desired['rule_name']}")

        missing_keys = []
        for item in trusted_keys:
            if item["kind"] != "ssh":
                continue
            present = user_keys(client, item["user"])
            if not any(existing["fingerprint"] == item["fingerprint"] for existing in present):
                missing_keys.append(item)
                changes.append(f"restore signing key {item['fingerprint']} for {item['user']}")

        if not changes:
            print("no changes")
            return 0
        for change in changes:
            print(("would " if args.check else "") + change)
        if args.check:
            return 0

        if not exists:
            status, _ = client.request("POST", f"/orgs/{args.org}/repos", {
                "name": args.repo,
                "private": args.private == "true",
                "auto_init": True,
                "default_branch": args.branch,
            })
            if status not in (200, 201):
                raise SetupError(f"create repo failed: HTTP {status}")
        status, _ = client.request("PATCH", f"/repos/{args.org}/{args.repo}", desired_settings)
        if status != 200:
            raise SetupError(f"update repo settings failed: HTTP {status}")
        current_teams = [team.get("name") for team in pages(client, f"/repos/{args.org}/{args.repo}/teams")]
        for team in teams:
            if team not in current_teams:
                status, _ = client.request("PUT", f"/repos/{args.org}/{args.repo}/teams/{urllib.parse.quote(team)}")
                if status not in (200, 204):
                    raise SetupError(f"add team {team} failed: HTTP {status}")
        current_rules = pages(client, f"/repos/{args.org}/{args.repo}/branch_protections")
        for desired in (desired_rule, renovate_rule):
            found = rule_for(current_rules, desired["rule_name"])
            if found is None:
                status, _ = client.request("POST", f"/repos/{args.org}/{args.repo}/branch_protections", desired)
            elif not same_protection(found, desired):
                status, _ = client.request(
                    "PATCH",
                    f"/repos/{args.org}/{args.repo}/branch_protections/{urllib.parse.quote(desired['rule_name'])}",
                    desired,
                )
            else:
                continue
            if status not in (200, 201):
                raise SetupError(f"protection {desired['rule_name']} failed: HTTP {status}")
        for item in missing_keys:
            status, _ = client.request("POST", f"/admin/users/{urllib.parse.quote(item['user'])}/keys", {
                "title": item["title"],
                "key": item["key"],
                "read_only": False,
            })
            if status not in (200, 201):
                raise SetupError(f"restore signing key for {item['user']} failed: HTTP {status}")
        print("updated")
        return 0
    except SetupError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
