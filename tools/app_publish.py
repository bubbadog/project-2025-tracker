#!/usr/bin/env python3
"""Publish a review bundle as a pull request opened by the GitHub App
p2025-tracker-publisher, never by a person's account.

Runs on the always-on Mac mini, which holds the app's private key (file mode
600, never in a repository, a prompt or a cloud session). Steps:

  1. Run tools/fallback_export.py on the bundle WITHOUT --push: same checks as
     the fallback export (project identity, sign-off, no private words, validate
     --strict, build_snapshot, browser test).
  2. Sign a short-lived app JWT with the key, ask GitHub for a one-hour
     installation token limited to this repository (Contents and Pull requests
     write), and push the checked tip to a claude/review-<date> branch.
  3. Open the pull request as the app and arm squash auto-merge. The required
     checks (validate, build, ui, author-guard) decide whether it merges;
     author-guard accepts the app only for a data-only diff from a
     claude/review-* branch.

Usage, from a clean clone that holds .private/forbidden_words.txt:
  python3 tools/app_publish.py review-2026-12-11.bundle --dry-run   # checks only, no network
  python3 tools/app_publish.py review-2026-12-11.bundle             # publish

Settings: TRACKER_APP_ID (environment or --app-id) and the key file
(~/.config/tracker-publisher/key.pem, or --key / TRACKER_APP_KEY). The token is
passed to git through the environment, never on a command line, and is never
printed. Exit codes: 0 done, 1 a check failed, 2 usage or git or GitHub error.
Nothing is ever force-pushed and main is never pushed to.
"""
import argparse
import base64
import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = "bubbadog/project-2025-tracker"
API = "https://api.github.com"


def run(cmd, env=None, check=True):
    res = subprocess.run(cmd, cwd=ROOT, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if check and res.returncode != 0:
        raise SystemExit(f"ERROR: {' '.join(cmd[:3])} failed:\n{res.stdout}")
    return res


def b64url(data):
    if isinstance(data, str):
        data = data.encode()
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(app_id, key_path, now=None):
    """RS256 JWT for the app, signed with openssl so no extra package is needed."""
    now = int(now or time.time())
    head = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")))
    body = b64url(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(app_id)}, separators=(",", ":")))
    msg = f"{head}.{body}".encode()
    res = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key_path], input=msg,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if res.returncode != 0:
        raise SystemExit("ERROR: openssl could not sign with the key file: " + res.stderr.decode()[:200])
    return f"{head}.{body}.{b64url(res.stdout)}"


def call(method, path, token, body=None):
    req = urllib.request.Request(API + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "p2025-tracker-publisher",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise SystemExit(f"ERROR: GitHub {method} {path} answered {e.code}: {e.read().decode()[:300]}")


def graphql(token, query, variables):
    req = urllib.request.Request(API + "/graphql", method="POST", data=json.dumps({"query": query, "variables": variables}).encode(),
                                 headers={"Authorization": f"Bearer {token}", "User-Agent": "p2025-tracker-publisher"})
    with urllib.request.urlopen(req, timeout=60) as r:
        out = json.loads(r.read())
    if out.get("errors"):
        raise SystemExit("ERROR: GraphQL: " + json.dumps(out["errors"])[:300])
    return out["data"]


def check_key(path):
    if not os.path.isfile(path):
        raise SystemExit(f"ERROR: key file not found: {path}")
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode & 0o077:
        raise SystemExit(f"ERROR: {path} must not be readable by others (chmod 600); it is {oct(mode)}")
    try:
        head = open(path).read(40)
    except OSError as e:
        raise SystemExit(f"ERROR: cannot read key file: {e}")
    if "BEGIN" not in head:
        raise SystemExit("ERROR: key file does not look like a PEM private key")


def checked_tip(bundle, ref, skip_ui, max_age_days):
    cmd = [sys.executable, os.path.join(ROOT, "tools", "fallback_export.py"), bundle, "--data-only"]
    if max_age_days:
        cmd += ["--max-age-days", str(max_age_days)]
    if ref:
        cmd += ["--ref", ref]
    if skip_ui:
        cmd += ["--skip-ui"]
    res = run(cmd, check=False)
    print(res.stdout)
    if res.returncode != 0:
        raise SystemExit(f"ERROR: the bundle failed the export checks (exit {res.returncode}); nothing was pushed")
    m = re.search(r"tip ([0-9a-f]{7,40})", res.stdout)
    if not m:
        raise SystemExit("ERROR: could not read the checked tip from the export checks")
    return run(["git", "rev-parse", m.group(1)]).stdout.strip()


def branch_name(tip):
    subject = run(["git", "log", "-1", "--format=%s", tip]).stdout.strip()
    m = re.search(r"(\d{4}-\d{2}-\d{2})", subject)
    return "claude/review-" + (m.group(1) if m else time.strftime("%Y-%m-%d")), subject


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("bundle")
    ap.add_argument("--ref")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--skip-ui", action="store_true")
    ap.add_argument("--max-age-days", type=float, default=4, help="refuse a bundle older than this (0 = no limit)")
    ap.add_argument("--app-id", default=os.environ.get("TRACKER_APP_ID"))
    ap.add_argument("--key", default=os.environ.get("TRACKER_APP_KEY") or os.path.expanduser("~/.config/tracker-publisher/key.pem"))
    ap.add_argument("--repo", default=REPO)
    args = ap.parse_args()
    if not args.app_id:
        raise SystemExit("ERROR: set TRACKER_APP_ID or pass --app-id")
    check_key(args.key)

    tip = checked_tip(os.path.abspath(args.bundle), args.ref, args.skip_ui, args.max_age_days)
    branch, subject = branch_name(tip)
    body = run(["git", "log", "-1", "--format=%b", tip]).stdout.strip()
    jwt = app_jwt(args.app_id, args.key)
    print(f"checks passed; tip {tip[:9]}; branch {branch}; app token signed")
    if args.dry_run:
        print("Dry run: nothing sent to GitHub.")
        return

    inst = call("GET", f"/repos/{args.repo}/installation", jwt)["id"]
    name = args.repo.split("/")[1]
    token = call("POST", f"/app/installations/{inst}/access_tokens", jwt,
                 {"repositories": [name], "permissions": {"contents": "write", "pull_requests": "write"}})["token"]

    existing = call("GET", f"/repos/{args.repo}/git/matching-refs/heads/{branch}", token)
    if existing:
        n = 2
        while call("GET", f"/repos/{args.repo}/git/matching-refs/heads/{branch}-{n}", token):
            n += 1
        branch = f"{branch}-{n}"
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
               GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {basic}", GIT_TERMINAL_PROMPT="0")
    run(["git", "push", f"https://github.com/{args.repo}.git", f"{tip}:refs/heads/{branch}"], env=env)
    pr = call("POST", f"/repos/{args.repo}/pulls", token,
              {"title": subject, "head": branch, "base": "main", "body": body})
    if pr["user"]["login"] != "p2025-tracker-publisher[bot]":
        call("PATCH", f"/repos/{args.repo}/pulls/{pr['number']}", token, {"state": "closed"})
        raise SystemExit(f"ERROR: the pull request was opened by {pr['user']['login']}, not the app; closed it")
    graphql(token, "mutation($id:ID!){enablePullRequestAutoMerge(input:{pullRequestId:$id,mergeMethod:SQUASH}){clientMutationId}}",
            {"id": pr["node_id"]})
    print(f"pull request #{pr['number']} opened by the app, auto-merge armed: {pr['html_url']}")
    print("The required checks decide the merge. Check the site after the deploy job completes.")


if __name__ == "__main__":
    main()
