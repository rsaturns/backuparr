#!/usr/bin/env python3
"""Stands in for Proton's CLI in tests (tests/test_proton_drive.py), with its
shell, its prompt and its JSON, as cli/v0.9.0 answered a real account. It
keeps its session through `pass`, as the CLI does, and the account in
fake-proton.json beside its folder: {"nodes": {ID: node}, "faults": {command:
what goes wrong}, "calls": [...]}."""
import hashlib
import json
import os
import subprocess
import sys
import time

HOME = os.environ.get("PROTON_DRIVE_CACHE_DIR", "")
STATE = os.path.join(os.path.dirname(HOME), "fake-proton.json")
NAME = "ch.proton.drive/drive-sdk-cli/auth-session"


def load():
    with open(STATE) as f:
        return json.load(f)


def save(state):
    with open(STATE, "w") as f:
        json.dump(state, f)


def passwords(*args, data=None):
    return subprocess.run(["pass", *args], input=data, capture_output=True, text=True)


def say(value):
    print(json.dumps(value), flush=True)


class Failure(Exception):
    pass


def fault(state, command):
    """The next fault of a command's list, or the one it always has."""
    faults = state["faults"].get(command)
    if isinstance(faults, list):
        found = faults.pop(0) if faults else None
        save(state)
        return found
    return faults


def shown(uid, node):
    out = {"uid": uid, "parentUid": node["parent"], "type": node["type"],
           "name": {"ok": True, "value": node["name"]} if node["name"] else {"ok": False, "error": {}},
           "creationTime": "2026-12-22T03:00:05.000Z"}
    if node["type"] == "file":
        out["totalStorageSize"] = node["size"] + 100
        out["activeRevision"] = {"claimedSize": node["size"], "claimedModificationTime": "2026-12-22T03:00:01.000Z",
                                 "claimedDigests": {"sha1": node["sha1"], "sha1Verified": False}}
    return out


def find(state, path):
    """The ID a /my-files path leads to."""
    uid = "root"
    for part in path.split("/")[2:]:
        if "~" in part:
            uid = part
            if uid not in state["nodes"]:
                raise Failure("Node not found")
            continue
        uid = next((u for u, n in state["nodes"].items() if n["parent"] == uid and n["name"] == part and not n["trashed"]), None)
        if uid is None:
            raise Failure(f"Node not found: {part}")
    return uid


def new(state, **node):
    uid = f"volumevolumevolume==~node{len(state['nodes']) + state.setdefault('made', 0):016d}"
    state["made"] += 1
    state["nodes"][uid] = {"trashed": False, **node}
    return uid


def run(args):
    state = load()
    state["calls"].append(args)
    save(state)
    if not signed_in:
        raise Failure("You need to login first")
    command, wrong = args[1], fault(state, args[1])
    if wrong == "refused":  # Proton refused to refresh the session
        passwords("rm", "-f", NAME)
        raise Failure("Invalid access token")
    if wrong == "refreshed":
        passwords("insert", "-f", "-m", NAME, data='{"token":"second"}')
    if wrong == "crash":
        print("=====\nTrace: TypeError: undefined is not https://drive-api.proton.me/x an object\n at x", file=sys.stderr)
        sys.exit(1)
    if wrong == "hang":
        time.sleep(60)
    if wrong == "partway":  # as printIterable: the line only ends after the last item
        print('[\n{"uid":"a~b","name":{"ok":true,"value":"x"}}', end="", flush=True)
        raise Failure("Too many server requests, please try again later")
    if wrong and wrong.startswith("error:"):
        raise Failure(wrong[6:])
    paths = [a for a in args[2:-1] if not a.startswith("--") and a != "folder"]
    nodes = state["nodes"]
    if command == "list":
        trash = paths[0] == "/trash"
        uid = None if trash else find(state, paths[0])
        found = [shown(u, n) for u, n in nodes.items()
                 if (n["trashed"] if trash else n["parent"] == uid and not n["trashed"])
                 and ("--type" not in args or n["type"] == "folder")]
        print("[\n" + ",\n".join(json.dumps(n) for n in found) + "\n]", flush=True)
    elif command == "create-folder":
        uid = new(state, name=paths[1], parent=find(state, paths[0]), type="folder")
        say(shown(uid, nodes[uid]))
    elif command == "upload":
        failure = wrong[5:] if wrong and wrong.startswith("item:") else None
        if not failure and wrong != "missing":
            with open(paths[0], "rb") as f:
                data = f.read()
            new(state, name=os.path.basename(paths[0]), parent=find(state, paths[1]), type="file", size=len(data),
                sha1="0" * 40 if wrong == "damaged" else hashlib.sha1(data).hexdigest(), data=data.hex())
        save(state)
        say({"transferredItems": 0 if failure else 1, "transferredBytes": 0, "skippedItems": 0, "failedItems": int(bool(failure)),
             "failures": [{"name": paths[0], "error": failure}] if failure else []})
        if failure:
            raise Failure("1 item(s) failed to upload")
    elif command == "download":
        node = nodes[find(state, paths[0])]
        with open(os.path.join(paths[1], node["name"]), "wb", buffering=0) as f:
            data = b"damaged" if wrong == "damaged" else bytes.fromhex(node["data"])
            for i in range(len(data)):
                f.write(data[i:i + 1])
                time.sleep(0.3 if wrong == "slow" else 60 if wrong == "stalls" else 0)
        say({"transferredItems": 1, "transferredBytes": node["size"], "skippedItems": 0, "failedItems": 0, "failures": []})
    elif command in ("trash", "delete"):
        results = []
        for path in paths:
            if command == "trash":
                uid = find(state, path)
            else:  # by name, the first one
                uid = next((u for u, n in nodes.items() if n["trashed"] and n["name"] == path.split("/")[2]), None)
                if uid is None:
                    raise Failure("Trashed node not found")
            if wrong == "one fails" and not results:
                results.append({"uid": uid, "ok": False, "error": {"message": "Something went wrong"}})
                continue
            results.append({"uid": uid, "ok": True})
            if command == "trash":
                nodes[uid]["trashed"] = True
            else:
                del nodes[uid]
        say(results)
    else:
        raise Failure(f"Command not found: {command}")
    save(state)


def login():
    state = load()
    wrong = state["faults"].get("login")
    if wrong == "no link":
        print("Unable to connect. Is the computer able to access the url?", file=sys.stderr)
        sys.exit(1)
    say({"signInUrl": "https://evil.example.com/" if wrong == "other site"
         else "https://account.proton.me/desktop/login?app=drive&pv=3#payload=secret"})
    for _ in range(600):
        if load().get("approved") == "slowly":  # `pass` is still running when this one ends
            subprocess.run(["sh", "-c", f"sleep 1; echo '{{}}' | pass insert -f -m {NAME}"])
            sys.exit(0)
        if load().get("approved"):
            passwords("insert", "-f", "-m", NAME, data='{"token":"first"}')
            sys.exit(0)
        if load().get("ended"):
            print("===\nTrace: Error: Authentication timed out\n    at authViaWeb", file=sys.stderr)
            sys.exit(1)
        time.sleep(0.05)


if __name__ == "__main__":
    if sys.argv[1:3] == ["auth", "login"]:
        login()
    result = passwords("show", NAME)
    if result.returncode and "is not in the password store" not in result.stderr:
        print(f"Failed to load session in pass: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)
    signed_in = result.returncode == 0
    lock = os.path.join(HOME, "events.lock")
    if os.path.exists(lock):  # as the CLI: it stops at one that isn't JSON
        with open(lock) as f:
            json.load(f)
    with open(lock, "w") as f:
        f.write('{"pid":1}')
    while True:
        print("proton-drive> ", end="", flush=True)
        line = sys.stdin.readline()
        if not line:
            sys.exit(2)
        try:
            run(line.split())
        except Failure as exc:
            print(exc, file=sys.stderr, flush=True)
