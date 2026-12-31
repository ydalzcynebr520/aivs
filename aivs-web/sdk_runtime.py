"""Bind the vendored SDK to the Web demo's portable data and logging rules."""

import io
import os
import stat
import struct
import sys
import zlib
from functools import partial
from types import SimpleNamespace


def require_plain_path(path):
    """Reject symlinks and Windows junctions/reparse points along a fixed path."""
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise OSError("不允许通过链接或重解析点访问本地文件")


def credential_paths(data_dir):
    return {
        "state_path": data_dir / "aivs-sdk-state.json",
        "seed_bundle_path": data_dir / "lx04-cloud-credentials.json",
        "login_seed_path": data_dir / "aivs-login-seed.json",
    }


def png_chunk(kind, data):
    packet = kind + data
    return struct.pack(">I", len(data)) + packet + struct.pack(">I", zlib.crc32(packet))


def write_qr_png(stream, modules, border, scale):
    width = (len(modules) + 2 * border) * scale
    blank = b"\x00" + b"\xff" * width
    margin = b"\xff" * (border * scale)
    rows = [blank * (border * scale)]
    for row in modules:
        pixels = b"".join((b"\x00" if dark else b"\xff") * scale for dark in row)
        rows.append((b"\x00" + margin + pixels + margin) * scale)
    rows.append(blank * (border * scale))
    stream.write(b"\x89PNG\r\n\x1a\n")
    stream.write(png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, width, 8, 0, 0, 0, 0)))
    stream.write(png_chunk(b"IDAT", zlib.compress(b"".join(rows))))
    stream.write(png_chunk(b"IEND", b""))


def load_sdk(source_dir, data_dir):
    """Called only by the standalone entry point, before importing the SDK."""
    require_plain_path(data_dir / "client.json")
    os.environ["LX04_AIVS_DATA"] = str(data_dir)
    os.environ.pop("LX04_AIVS_CLIENT_CONFIG", None)
    for variable in ("SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        os.environ.pop(variable, None)
    sys.path.insert(0, str(source_dir))

    import requests
    import aivs_sdk as sdk
    from aivs_sdk import auth, client, passport
    from qrcode.image.base import BaseImage

    class QrImage(BaseImage):
        needs_drawrect = False

        def new_image(self, **kwargs):
            return None

        def save(self, stream, format=None):
            write_qr_png(stream, self.modules, max(4, self.border), self.box_size)

    def session():
        result = requests.Session()
        # This also prevents requests from looking for a home-directory netrc file.
        result.trust_env = False
        return result

    def get(*args, **kwargs):
        with session() as connection:
            return connection.get(*args, **kwargs)

    # These bindings are local to SDK modules in this standalone process. The
    # Passport flow and OAuth implementation remain the same as in the CLI.
    http = SimpleNamespace(Session=session, get=get, RequestException=requests.RequestException,
                           Response=requests.Response)
    auth.requests = passport.requests = http
    client.connect = partial(client.connect, proxy=None)
    passport.qrcode = SimpleNamespace(QRCode=partial(passport.qrcode.QRCode, image_factory=QrImage),
                                     constants=passport.qrcode.constants)

    class DiscardLog(io.TextIOBase):
        def write(self, message):
            return len(message)

    passport.sys = SimpleNamespace(stderr=DiscardLog())

    paths = credential_paths(data_dir)

    def manager():
        for path in paths.values():
            require_plain_path(path)
        return sdk.CredentialManager(**paths)

    return SimpleNamespace(manager=manager, passport=sdk.PassportLoginSession, client=client.AivsClient,
                           voices=sdk.list_voices(), resolve_voice=sdk.resolve_voice,
                           version=sdk.__version__)
