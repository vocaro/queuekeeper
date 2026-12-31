"""Carries a disposable VM's connections to the filtering proxy on its Mac, over Tart's private exec channel.

The VM keeps its disconnected Ethernet, so this is its only way out. In the VM a front process listens on localhost and
hands each connection to a waiting carrier, a process of its own that Tart runs with its input and output joined to this
Mac. Here each carrier's bytes go to guest_network.PublicProxy, which alone decides what is reached: nothing the VM's
programs do to the two processes there widens that.
"""
import json
import os
import select
import socket
import subprocess
import threading
import time

from queuekeeper import guest_network

from . import tart_runner

IDLE = 6  # carriers kept waiting for a connection, since starting one takes a moment
MOST = 64  # connections and waiting carriers at once
TAKEN = b"+"
# Addresses that a VM must not reach by itself: two public ones, and this Mac's own are added.
OUTSIDE = ("1.1.1.1", "17.253.144.10")

GUEST = r'''
import json, os, socket, sys, threading
role, folder = sys.argv[1:3]
path = folder + '/carriers'
if role == 'front':
    os.mkdir(folder, 0o700)
    reached = []
    def attempt(address):
        with socket.socket() as probe:
            probe.settimeout(3)
            try: probe.connect((address, 443))
            except ConnectionRefusedError: reached.append(address)  # something there answered
            except OSError: return
            else: reached.append(address)
    tries = [threading.Thread(target=attempt, args=(address,)) for address in sys.argv[3:]]
    for each in tries: each.start()
    for each in tries: each.join()
    carriers = socket.socket(socket.AF_UNIX)
    carriers.bind(path)
    carriers.listen(128)
    clients = socket.socket()
    clients.bind(('127.0.0.1', 0))
    clients.listen(128)
    print(json.dumps({'port': clients.getsockname()[1], 'reached': reached}), flush=True)
    def ended():
        while os.read(0, 4096): pass
        os._exit(0)
    threading.Thread(target=ended, daemon=True).start()
    while True:
        client = clients.accept()[0]
        while True:
            carrier = carriers.accept()[0]
            carrier.settimeout(10)
            # The connection stays open here until the carrier says it has it: one closed on its way can arrive dead.
            try:
                socket.send_fds(carrier, [b'+'], [client.fileno()])
                if carrier.recv(1): break
            except OSError: pass
            finally: carrier.close()
        client.close()
elif role == 'carrier':
    with socket.socket(socket.AF_UNIX) as front:
        front.connect(path)
        said, given, _, _ = socket.recv_fds(front, 1, 1)
        if not given: sys.exit(1)
        front.sendall(b'+')
    client = socket.socket(fileno=given[0])
    os.write(1, b'+')
    def inward():
        try:
            while data := os.read(0, 65536): client.sendall(data)
            client.shutdown(socket.SHUT_WR)
        except OSError: pass
    threading.Thread(target=inward, daemon=True).start()
    try:
        while data := client.recv(65536):
            while data: data = data[os.write(1, data):]
    except OSError: pass
    os._exit(0)
else:
    with socket.create_connection(('127.0.0.1', int(sys.argv[3])), timeout=20) as client:
        client.sendall(b'CONNECT refused.invalid:443 HTTP/1.1\r\n\r\n')
        print(client.recv(100).split(b'\r\n')[0].decode('latin-1'))
'''


def own_addresses():
    """This Mac's IPv4 addresses beside localhost, which the VM must not reach."""
    said = subprocess.run(["/sbin/ifconfig", "-a", "inet"], capture_output=True, text=True, timeout=10, check=True).stdout
    found = [line.split()[1] for line in said.splitlines() if line.strip().startswith("inet ")]
    return [address for address in found if not address.startswith("127.")]


class Relay:
    """start(arguments) runs a program in the VM and returns its Popen, with pipes for its input and output."""

    def __init__(self, network, start):
        self.start = start
        self.proxy = guest_network.PublicProxy(network)
        self.folder = "/private/tmp/qk-relay-" + os.urandom(16).hex()
        self.front = self.port = None
        self.lock = threading.Lock()
        self.carriers = set()
        self.idle = 0
        self.closed = threading.Event()

    def guest(self, role, *arguments):
        return self.start([*tart_runner.GUEST_PYTHON, "-c", GUEST, role, self.folder, *map(str, arguments)])

    def open(self, timeout):
        """Start the relay and prove, from inside the VM, that nothing else leads out and that it refuses a host."""
        deadline = time.monotonic() + timeout
        self.front = self.guest("front", *OUTSIDE, *own_addresses())
        said = json.loads(self.line(self.front, deadline))
        if said["reached"]: raise ValueError("the VM can reach the network without the relay")
        if type(said["port"]) is not int or not 0 < said["port"] < 65536: raise ValueError("the VM's relay gave no port")
        self.port = said["port"]
        self.fill()
        check = self.guest("check", self.port)
        try: answer = self.line(check, deadline)
        finally: self.end(check)
        if b" 403 " not in answer or self.proxy.refused != ["refused.invalid:443"]:
            raise ValueError("the VM's relay did not refuse a host that is not allowed")
        self.proxy.refused.clear()
        return self

    @staticmethod
    def line(process, deadline):
        data = b""
        while not data.endswith(b"\n"):
            ready, _, _ = select.select([process.stdout], [], [], max(0, deadline - time.monotonic()))
            chunk = os.read(process.stdout.fileno(), 4096) if ready else b""
            if not chunk or len(data) > 65536: raise ValueError("the VM's relay did not start")
            data += chunk
        return data

    def alive(self):
        return self.front is not None and self.front.poll() is None

    def fill(self):
        with self.lock:
            while not self.closed.is_set() and self.idle < IDLE and len(self.carriers) < MOST:
                try: carrier = self.guest("carrier")
                except OSError: return
                self.carriers.add(carrier)
                self.idle += 1
                threading.Thread(target=self.carry, args=(carrier,), daemon=True).start()

    def carry(self, carrier):
        near = None
        try:
            taken = os.read(carrier.stdout.fileno(), 1) == TAKEN
            with self.lock: self.idle -= 1
            if not taken:
                self.closed.wait(1)  # one that ended before it took a connection is not replaced at once, over and over
                return
            self.fill()
            near, far = socket.socketpair()
            threading.Thread(target=self.outward, args=(carrier, near), daemon=True).start()
            threading.Thread(target=self.proxy.handle, args=(far,), daemon=True).start()
            while data := near.recv(65536):
                carrier.stdin.write(data)
                carrier.stdin.flush()
        except (OSError, ValueError): pass
        finally:
            if near is not None: near.close()
            self.end(carrier)
            with self.lock: self.carriers.discard(carrier)
            self.fill()

    @staticmethod
    def outward(carrier, near):
        try:
            while data := os.read(carrier.stdout.fileno(), 65536): near.sendall(data)
            near.shutdown(socket.SHUT_WR)
        except (OSError, ValueError): pass

    @staticmethod
    def end(process):
        """Let it finish by itself once its input closes, so that the last bytes sent to the VM arrive."""
        try: process.stdin.close()
        except OSError: pass
        try: process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def close(self):
        self.closed.set()
        self.proxy.close()
        with self.lock: running = [*self.carriers, *([self.front] if self.front else [])]
        for process in running:
            if process.poll() is None: process.kill()
        for process in running: process.wait(timeout=5)
