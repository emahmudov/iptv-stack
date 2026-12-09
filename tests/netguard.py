"""Refuse every non-loopback connection or DNS lookup while unit tests run."""
import socket

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_real = (socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo)


def _check(address):
    if isinstance(address, tuple) and address and address[0] not in _LOOPBACK:
        raise OSError(f"unit tests must not open external sockets ({address[0]})")


def _connect(self, address):
    _check(address)
    return _real[0](self, address)


def _connect_ex(self, address):
    _check(address)
    return _real[1](self, address)


def _getaddrinfo(host, *args, **kwargs):
    if host is not None and host not in _LOOPBACK:
        raise socket.gaierror(f"unit tests must not resolve external hosts ({host})")
    return _real[2](host, *args, **kwargs)


def install():
    socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = _connect, _connect_ex, _getaddrinfo


def uninstall():
    socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = _real
