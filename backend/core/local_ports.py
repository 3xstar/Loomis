import socket


PREFERRED_PORTS = (8000, 8080, 8005, 3000, 5000, 5173)


def bind_tcp(address: str, port: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((address, port))
        listener.listen()
        return listener.getsockname()[1]


def local_port_available(port: int) -> bool:
    try:
        bind_tcp("127.0.0.1", port)
        bind_tcp("0.0.0.0", port)
    except OSError:
        return False
    return True


def find_free_local_port(preferred_ports=PREFERRED_PORTS, *, excluded_ports=()) -> int:
    excluded = set(excluded_ports)
    for port in preferred_ports:
        if port not in excluded and local_port_available(port):
            return port

    # The OS selects an ephemeral port when every preferred port is unavailable.
    for _ in range(32):
        port = bind_tcp("0.0.0.0", 0)
        if port not in excluded and local_port_available(port):
            return port
    raise OSError("Не удалось подобрать свободный локальный TCP-порт.")
