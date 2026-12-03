"""No model call leaves the machine: every socket connection or name lookup to a non-loopback host is
refused and recorded, and a ``call_llm`` responder answers only the tasks a test expects, refusing the rest
(title generation included) and recording them."""
import contextlib
import ipaddress
import socket

_LOCAL_NAMES = {"localhost", "localhost.localdomain"}


def _local(host) -> bool:
    if not isinstance(host, str) or host in _LOCAL_NAMES:
        return isinstance(host, str)
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


@contextlib.contextmanager
def offline():
    """Yields the list of refused (kind, host) attempts."""
    refused = []
    connect, lookup = socket.socket.connect, socket.getaddrinfo

    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not _local(address[0]):
            refused.append(("connect", address[0]))
            raise ConnectionRefusedError("offline test: %s is not local" % (address[0],))
        return connect(sock, address)

    def guarded_lookup(host, *args, **kwargs):
        if host is not None and not _local(host if isinstance(host, str) else host.decode()):
            refused.append(("lookup", host))
            raise socket.gaierror("offline test: %s is not local" % (host,))
        return lookup(host, *args, **kwargs)

    socket.socket.connect, socket.getaddrinfo = guarded_connect, guarded_lookup
    try:
        yield refused
    finally:
        socket.socket.connect, socket.getaddrinfo = connect, lookup


def only_tasks(answers: dict, refused: list):
    """A ``call_llm`` responder: ``answers[task](kwargs)`` for an expected task, else recorded and refused."""
    def respond(n, kwargs):
        task = kwargs.get("task")
        if task not in answers:
            refused.append(("call_llm", task))
            raise RuntimeError("offline test: model call for task %r refused" % (task,))
        return answers[task](kwargs)
    return respond
