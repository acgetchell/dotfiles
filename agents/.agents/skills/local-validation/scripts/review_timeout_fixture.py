"""Hold a real descendant and TCP listener until the review supervisor intervenes."""

import os
import socket
import subprocess
import sys
import time

if __name__ == "__main__":
    if sys.argv[1] == "parent":
        subprocess.Popen([sys.executable, __file__, "child"])  # noqa: S603 - fixture descendant
        time.sleep(90)
    else:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = str(listener.getsockname()[1])
            print(port, flush=True)
            with socket.socket(type=socket.SOCK_DGRAM) as ready:
                ready.sendto(port.encode(), ("127.0.0.1", int(os.environ["READY_PORT"])))
            time.sleep(90)
