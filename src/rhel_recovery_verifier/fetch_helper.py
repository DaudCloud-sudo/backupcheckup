"""Fetch documents over HTTP from inside the container's network namespace.

Run as a script by app_check through nsenter, never imported by it, so it
uses only the standard library and no package imports. The app has no network
except its own loopback, so the request has to be made from in there.

Usage: fetch_helper.py '{"host_netns": N, "port": N, "urls": [...], "timeout": S}'
Prints one JSON result per URL. Plain http.client is used on purpose: it
ignores proxy variables and does not follow redirects.
"""

import hashlib
import http.client
import json
import os
import socket
import sys
import time

CHUNK = 64 * 1024
EXIT_NOT_ISOLATED = 3


def fetch(port, url, deadline):
    result = {"url": url, "status": None, "sha256": None, "error": None}
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        result["error"] = "timed out"
        return result
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=remaining)
    try:
        headers = {"Accept-Encoding": "identity", "User-Agent": "recovery-app-check"}
        connection.request("GET", url, headers=headers)
        sock = connection.sock
        response = connection.getresponse()
        result["status"] = response.status
        digest = hashlib.sha256()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if not response.isclosed():  # closes itself after the last byte
                sock.settimeout(remaining)
            chunk = response.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
        if response.length:  # Content-Length promised more than was sent
            result["error"] = f"response ended {response.length} bytes early"
        else:
            result["sha256"] = digest.hexdigest()
    except (TimeoutError, socket.timeout):  # separate types before Python 3.10
        result["error"] = "timed out"
    except (OSError, http.client.HTTPException) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        connection.close()
    return result


def main():
    request = json.loads(sys.argv[1])
    if os.stat("/proc/self/ns/net").st_ino == request["host_netns"]:
        # A host service on the same port must never answer for the app.
        print("refusing to fetch from the host network namespace", file=sys.stderr)
        return EXIT_NOT_ISOLATED
    deadline = time.monotonic() + request["timeout"]
    results = [fetch(request["port"], url, deadline) for url in request["urls"]]
    print(json.dumps(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
