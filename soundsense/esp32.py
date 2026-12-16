import os
import socket
import struct
from collections import namedtuple

import numpy as np

HEADER = struct.Struct("<2sBBIIHHHBB")
CHANNELS = 4
SAMPLE_RATE = 48000
KIND_SOUND = 2
COMMAND_PORT = 5006

Block = namedtuple("Block", "node seq samples gain_shift bus_aligned")


class Mic:
    def __init__(self, port, node_ip=None):
        self.port = port
        self.node_ip = node_ip or os.environ.get("SOUNDSENSE_NODE_IP", "")
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(("0.0.0.0", port))
        self.socket.settimeout(0.5)

    def read(self):
        try:
            packet, _ = self.socket.recvfrom(4096)
        except (socket.timeout, OSError):
            return None
        if len(packet) < HEADER.size or packet[:2] != b"KA":
            return None
        _, node, kind, seq, _, frames, _, _, flags, gain_shift = HEADER.unpack_from(packet)
        if kind != KIND_SOUND or frames == 0:
            return None
        pcm = packet[HEADER.size:HEADER.size + frames * CHANNELS * 2]
        if len(pcm) != frames * CHANNELS * 2:
            return None
        samples = np.frombuffer(pcm, "<i2").reshape(-1, CHANNELS)
        return Block(node, seq, samples, gain_shift, bool(flags & 4))

    def send(self, command):
        if not self.node_ip:
            return False
        self.socket.sendto(command.encode(), (self.node_ip, COMMAND_PORT))
        return True

    def close(self):
        self.socket.close()
