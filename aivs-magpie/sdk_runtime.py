"""Use the repository SDK with process-local transport and QR image adapters."""

import io
import os
import struct
import sys
import zlib
from functools import partial
from types import SimpleNamespace


def png_chunk(kind, data):
    packet = kind + data
    return struct.pack(">I", len(data)) + packet + struct.pack(">I", zlib.crc32(packet))


def write_qr_png(stream, modules, border, scale):
    width = (len(modules) + 2 * border) * scale
    blank = b"\0" + b"\xff" * width
    margin = b"\xff" * (border * scale)
    rows = [blank * (border * scale)]
    for row in modules:
        pixels = b"".join((b"\0" if dark else b"\xff") * scale for dark in row)
        rows.append((b"\0" + margin + pixels + margin) * scale)
    rows.append(blank * (border * scale))
    stream.write(b"\x89PNG\r\n\x1a\n")
    stream.write(png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, width, 8, 0, 0, 0, 0)))
    stream.write(png_chunk(b"IDAT", zlib.compress(b"".join(rows))))
    stream.write(png_chunk(b"IEND", b""))


def load_sdk(source_dir, data_dir):
    if data_dir is not None:
        os.environ["LX04_AIVS_DATA"] = str(data_dir)
    for variable in ("SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        os.environ.pop(variable, None)
    if not (source_dir / "aivs_sdk" / "__init__.py").is_file():
        raise ImportError
    sys.path.insert(0, str(source_dir))

    import requests
    import aivs_sdk as sdk
    from aivs_sdk import auth, client, passport, profiles
    from qrcode.image.base import BaseImage

    class QrImage(BaseImage):
        needs_drawrect = False

        def new_image(self, **kwargs):
            return None

        def save(self, stream, format=None):
            write_qr_png(stream, self.modules, max(4, self.border), self.box_size)

    def session():
        connection = requests.Session()
        connection.trust_env = False
        return connection

    def get(*args, **kwargs):
        with session() as connection:
            return connection.get(*args, **kwargs)

    class DiscardLog(io.TextIOBase):
        def write(self, message):
            return len(message)

    transport = SimpleNamespace(Session=session, get=get, RequestException=requests.RequestException,
                                Response=requests.Response)
    auth.requests = passport.requests = transport
    client.connect = partial(client.connect, proxy=None)
    passport.qrcode = SimpleNamespace(QRCode=partial(passport.qrcode.QRCode, image_factory=QrImage),
                                     constants=passport.qrcode.constants)
    passport.sys = SimpleNamespace(stderr=DiscardLog())
    return SimpleNamespace(manager=sdk.CredentialManager, client=client.AivsClient,
                           passport=sdk.PassportLoginSession, resolve_voice=sdk.resolve_voice,
                           voices=sdk.list_voices(), version=sdk.__version__, data_dir=profiles.default_data_dir(),
                           timeout_errors=(TimeoutError, requests.Timeout))
