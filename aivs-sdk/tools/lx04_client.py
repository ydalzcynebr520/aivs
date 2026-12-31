"""Send requests to LX04 service endpoints using locally supplied credentials."""

import argparse
import getpass
import json
import os
import re
import shutil
import ssl
import sys
import warnings
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


HTTPS_HOST = "https://api.ai.xiaomi.com"
WSS_HOST = "wss://speech.ai.xiaomi.com"
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def apply_headers(headers, entries):
    for name, value in entries:
        if not HEADER_NAME.fullmatch(name):
            raise ValueError("Invalid request header name.")
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError(f"Invalid value for header {name}.")
        try:
            value.encode("ascii")
        except UnicodeEncodeError:
            raise ValueError(f"Header {name} must use an ASCII value.") from None
        if name.lower() in {"host", "content-length", "transfer-encoding"}:
            raise ValueError(f"Header {name} is managed by the client.")
        headers[name.lower()] = value


def request_headers(args):
    headers = {}
    if args.headers_file:
        data = json.loads(args.headers_file.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or not all(isinstance(value, str) for value in data.values()):
            raise ValueError("The headers file must be a JSON object with string values.")
        apply_headers(headers, data.items())
    for binding in args.header_env:
        name, separator, variable = binding.partition("=")
        if not separator or not variable:
            raise ValueError("--header-env requires HEADER=ENV_VAR.")
        value = os.environ.get(variable)
        if not value:
            raise ValueError(f"Environment variable {variable} is empty or missing.")
        apply_headers(headers, [(name, value)])
    if args.prompt_auth:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                value = getpass.getpass("Authorization header value: ")
            except getpass.GetPassWarning:
                raise ValueError("A private terminal prompt is unavailable. Use --header-env.") from None
        if not value:
            raise ValueError("Authorization header value is empty.")
        apply_headers(headers, [("Authorization", value)])
    return headers


def endpoint_url(origin, path, query_file):
    if (
        not path.startswith("/")
        or path.startswith("//")
        or any(char in path for char in "?#\\")
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in path)
    ):
        raise ValueError("--path must be a path beginning with a single /.")
    url = origin + quote(path, safe="/:%!$&'()*+,;=@[]")
    if query_file:
        data = json.loads(query_file.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or not all(isinstance(value, str) for value in data.values()):
            raise ValueError("The query file must be a JSON object with string values.")
        query = urlencode(data, quote_via=quote)
        if query:
            url += "?" + query
    return url


def run_http(args, url, headers):
    payload = args.data_file.read_bytes() if args.data_file else None
    if payload is not None and args.content_type:
        apply_headers(headers, [("Content-Type", args.content_type)])
    request = Request(url, data=payload, headers=headers, method=args.method)
    opener = build_opener(NoRedirect())
    try:
        response = opener.open(request, timeout=args.timeout)
    except HTTPError as error:
        response = error
    with response:
        if args.output:
            with args.output.open("wb") as output:
                shutil.copyfileobj(response, output)
        else:
            shutil.copyfileobj(response, sys.stdout.buffer)
            sys.stdout.buffer.flush()
        print(f"HTTP {response.status}", file=sys.stderr)
        return 0 if 200 <= response.status < 300 else 1


def run_wss(args, url, headers):
    try:
        from websockets.exceptions import (
            ConnectionClosedError,
            ConnectionClosedOK,
            InvalidStatus,
            WebSocketException,
        )
        from websockets.sync.client import connect
    except ImportError:
        print('WSS requires: python -m pip install "websockets>=15,<17"', file=sys.stderr)
        return 2

    payload = args.data_file.read_bytes() if args.data_file else None
    if payload is not None and not args.binary:
        payload = payload.decode("utf-8")
    try:
        with connect(
            url,
            additional_headers=headers,
            subprotocols=args.subprotocol,
            open_timeout=args.timeout,
            close_timeout=args.timeout,
        ) as socket:
            print("WebSocket connected", file=sys.stderr)
            if payload is not None:
                socket.send(payload)
            if args.receive:
                try:
                    message = socket.recv(timeout=args.timeout)
                except ConnectionClosedOK:
                    print("WebSocket closed before a message was received.", file=sys.stderr)
                    return 1
                if isinstance(message, str):
                    message = message.encode("utf-8")
                if args.output:
                    args.output.write_bytes(message)
                else:
                    sys.stdout.buffer.write(message)
                    sys.stdout.buffer.flush()
    except InvalidStatus as error:
        print(f"WebSocket handshake HTTP {error.response.status_code}", file=sys.stderr)
        return 1
    except ConnectionClosedError as error:
        code = error.rcvd.code if error.rcvd else "unknown"
        print(f"WebSocket closed with code {code}.", file=sys.stderr)
        return 1
    except WebSocketException as error:
        print(f"WebSocket failed ({type(error).__name__}).", file=sys.stderr)
        return 1
    return 0


def parse_args():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--path", required=True, help="Endpoint path, such as /speech/v1.0/access")
    common.add_argument("--headers-file", type=Path, help="Local JSON file containing request headers")
    common.add_argument("--header-env", action="append", default=[], metavar="HEADER=ENV_VAR")
    common.add_argument("--prompt-auth", action="store_true", help="Read the full Authorization value without echo")
    common.add_argument("--query-file", type=Path, help="Local JSON file containing URL query parameters")
    common.add_argument("--data-file", type=Path, help="Local file containing the request body or first WSS message")
    common.add_argument("--output", type=Path, help="Save the response body or received message to a local file")
    common.add_argument("--timeout", type=float, default=15, help="Network timeout in seconds (default: 15)")

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    http = commands.add_parser("http", parents=[common], help="Call the Xiaomi HTTPS API")
    http.add_argument("--method", choices=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"], default="GET")
    http.add_argument("--content-type", help="Content-Type for --data-file, such as application/json")
    wss = commands.add_parser("wss", parents=[common], help="Connect to the Xiaomi speech WebSocket")
    wss.add_argument("--subprotocol", action="append", help="Offer a WebSocket subprotocol")
    wss.add_argument("--binary", action="store_true", help="Send --data-file as a binary message")
    wss.add_argument("--receive", action="store_true", help="Wait for one response message")
    args = parser.parse_args()
    if not 0 < args.timeout < float("inf"):
        parser.error("--timeout must be a finite positive number")
    if args.command == "wss" and args.output and not args.receive:
        parser.error("--output requires --receive for WSS")
    return args


def main():
    args = parse_args()
    origin = HTTPS_HOST if args.command == "http" else WSS_HOST
    try:
        url = endpoint_url(origin, args.path, args.query_file)
        headers = request_headers(args)
        if args.command == "http":
            return run_http(args, url, headers)
        return run_wss(args, url, headers)
    except ssl.SSLCertVerificationError:
        print("TLS certificate verification failed.", file=sys.stderr)
    except (TimeoutError, ConnectionError, URLError, ssl.SSLError, HTTPException) as error:
        print(f"Connection failed ({type(error).__name__}).", file=sys.stderr)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        print(f"Request or local file error ({type(error).__name__}).", file=sys.stderr)
    except ValueError as error:
        print(error, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
