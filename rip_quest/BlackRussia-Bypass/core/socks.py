"""Small SOCKS5 adapter for the farm's per-account game connection."""

import socket
import struct


def _exact(sock, size):
    data = bytearray()
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise ConnectionError("SOCKS5 connection closed")
        data.extend(part)
    return bytes(data)


def _address(host, port):
    try:
        return b"\x01" + socket.inet_aton(host) + struct.pack("!H", port)
    except OSError:
        encoded = host.encode("idna")
        if len(encoded) > 255:
            raise ValueError("SOCKS5 hostname too long")
        return b"\x03" + bytes([len(encoded)]) + encoded + struct.pack("!H", port)


def _request(sock, command, host, port, username="", password=""):
    if bool(username) != bool(password):
        raise ValueError("SOCKS5 username and password must both be set")
    if username:
        user, secret = username.encode("utf-8"), password.encode("utf-8")
        if len(user) > 255 or len(secret) > 255:
            raise ValueError("SOCKS5 credentials are too long")
        sock.sendall(b"\x05\x01\x02")
        if _exact(sock, 2) != b"\x05\x02":
            raise ConnectionError("SOCKS5 password authentication rejected")
        sock.sendall(b"\x01" + bytes([len(user)]) + user + bytes([len(secret)]) + secret)
        if _exact(sock, 2) != b"\x01\x00":
            raise ConnectionError("SOCKS5 credentials rejected")
    else:
        sock.sendall(b"\x05\x01\x00")
        if _exact(sock, 2) != b"\x05\x00":
            raise ConnectionError("SOCKS5 authentication method rejected")
    sock.sendall(b"\x05" + bytes([command, 0]) + _address(host, port))
    head = _exact(sock, 4)
    if head[:2] != b"\x05\x00":
        raise ConnectionError(f"SOCKS5 request rejected: {head.hex()}")
    if head[3] == 1:
        address = socket.inet_ntoa(_exact(sock, 4))
    elif head[3] == 3:
        address = _exact(sock, _exact(sock, 1)[0]).decode("idna")
    elif head[3] == 4:
        address = socket.inet_ntop(socket.AF_INET6, _exact(sock, 16))
    else:
        raise ConnectionError("SOCKS5 returned unknown address type")
    return address, struct.unpack("!H", _exact(sock, 2))[0]


def tcp_connection(proxy_host, proxy_port, host, port, timeout=5, username="", password=""):
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        _request(sock, 1, host, port, username, password)
        return sock
    except Exception:
        sock.close()
        raise


class UdpSocket:
    def __init__(self, proxy_host, proxy_port, host, port, username="", password=""):
        self._control = socket.create_connection((proxy_host, proxy_port), timeout=5)
        try:
            relay_host, relay_port = _request(self._control, 3, "0.0.0.0", 0,
                                              username, password)
            if relay_host == "0.0.0.0":
                relay_host = proxy_host
            self._target = _address(host, port)
            self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._udp.connect((relay_host, relay_port))
            self._udp.setblocking(False)
        except Exception:
            self._control.close()
            raise

    def fileno(self):
        return self._udp.fileno()

    def send(self, data):
        self._udp.send(b"\x00\x00\x00" + self._target + data)
        return len(data)

    def recv(self, size):
        data = self._udp.recv(size + 262)
        if len(data) < 10 or data[:3] != b"\x00\x00\x00":
            raise ConnectionError("Invalid SOCKS5 UDP reply")
        kind = data[3]
        if kind == 1:
            offset = 10
        elif kind == 3:
            offset = 7 + data[4]
        elif kind == 4:
            offset = 22
        else:
            raise ConnectionError("Unknown SOCKS5 UDP address type")
        return data[offset:]

    def close(self):
        self._udp.close()
        self._control.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
