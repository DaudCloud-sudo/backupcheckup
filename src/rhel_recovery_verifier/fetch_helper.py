"""Fetch documents over HTTP from inside the container's network namespace.

Run as a script by app_check through nsenter, never imported by it, so it
uses only the standard library and no package imports. The app has no network
except its own loopback, so the request has to be made from in there.

Usage: fetch_helper.py '{"host_netns": N, "port": N, "urls": [...], "deadline": T}'
T is a time.monotonic() value. Prints one JSON result per URL. An answer the
app got wrong is a result; a problem on our side ends with a non-zero exit.
Plain http.client is used on purpose: it ignores proxy variables and does not
follow redirects.
"""

import errno
import hashlib
import http.client
import json
import os
import signal
import sys
import time

CHUNK = 64 * 1024
EXIT_NOT_ISOLATED = 3


def on_alarm(_signum, _frame):
    # Python 3.9's socket code reads args[0], so the error needs arguments.
    raise TimeoutError(errno.ETIMEDOUT, "timed out")


def fetch(port, url, deadline):
    result = {"attempted": True, "status": None, "sha256": None, "error": None}
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        result.update(attempted=False, error="timed out before the request")
        return result
    connection = http.client.HTTPConnection("127.0.0.1", port)
    try:
        # A socket timeout restarts with every byte; the alarm does not.
        signal.setitimer(signal.ITIMER_REAL, remaining)
        headers = {"Accept-Encoding": "identity", "User-Agent": "recovery-app-check"}
        connection.request("GET", url, headers=headers)
        response = connection.getresponse()
        result["status"] = response.status
        digest = hashlib.sha256()
        for chunk in iter(lambda: response.read(CHUNK), b""):
            digest.update(chunk)
        if response.length:  # Content-Length promised more than was sent
            result["error"] = f"response ended {response.length} bytes early"
        else:
            result["sha256"] = digest.hexdigest()
    except TimeoutError:
        result["error"] = "timed out"
    except (ConnectionError, http.client.HTTPException) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        connection.close()
    return result


def main():
    request = json.loads(sys.argv[1])
    if os.stat("/proc/self/ns/net").st_ino == request["host_netns"]:
        # A host service on the same port must never answer for the app.
        print("refusing to fetch from the host network namespace", file=sys.stderr)
        return EXIT_NOT_ISOLATED
    signal.signal(signal.SIGALRM, on_alarm)
    port, deadline = request["port"], request["deadline"]
    results = [fetch(port, url, deadline) for url in request["urls"]]
    print(json.dumps(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
