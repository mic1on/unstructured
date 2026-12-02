"""Linux child launcher: restrict Office to local Unix sockets even in a rootless container."""

import ctypes
import errno
import os
import socket
import sys


class ArgumentComparison(ctypes.Structure):
    _fields_ = [
        ("arg", ctypes.c_uint),
        ("op", ctypes.c_int),
        ("datum_a", ctypes.c_uint64),
        ("datum_b", ctypes.c_uint64),
    ]


def restrict_network() -> None:
    library = ctypes.CDLL("libseccomp.so.2")
    pointer, uint32 = ctypes.c_void_p, ctypes.c_uint32
    library.seccomp_init.argtypes = [uint32]
    library.seccomp_init.restype = pointer
    library.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    library.seccomp_rule_add_array.argtypes = [
        pointer,
        uint32,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.POINTER(ArgumentComparison),
    ]
    library.seccomp_load.argtypes = [pointer]
    library.seccomp_release.argtypes = [pointer]
    allow, deny, not_equal = 0x7FFF0000, 0x00050000 | errno.EPERM, 1
    context = library.seccomp_init(allow)
    if not context:
        raise OSError("seccomp unavailable")
    try:
        domain = ArgumentComparison(0, not_equal, socket.AF_UNIX, 0)
        for name in (b"socket", b"socketpair", b"io_uring_setup"):
            number = library.seccomp_syscall_resolve_name(name)
            check_domain = name != b"io_uring_setup"
            if (
                number < 0
                or library.seccomp_rule_add_array(
                    context,
                    deny,
                    number,
                    int(check_domain),
                    ctypes.byref(domain) if check_domain else None,
                )
                != 0
            ):
                raise OSError("Could not restrict Office networking")
        if library.seccomp_load(context) != 0:
            raise OSError("Could not load Office network restrictions")
    finally:
        library.seccomp_release(context)


if __name__ == "__main__":
    restrict_network()
    os.execv(sys.argv[1], sys.argv[1:])
