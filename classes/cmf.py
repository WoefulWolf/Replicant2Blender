import struct
from dataclasses import dataclass, field
from io import BytesIO
from typing import BinaryIO

MAGIC = b'CMF'


@dataclass
class Track:
    frames: list[int]
    values: list[tuple]


def read_tracks(stream: BinaryIO, start_offset: int, offset_to_tracks: int, joint_count: int, value_format: str) -> list[Track | None]:
    if offset_to_tracks == 0:
        return [None] * joint_count

    # Offsets are relative to the group; 0 means the joint has no track
    tracks_start_offset = start_offset + offset_to_tracks
    stream.seek(tracks_start_offset)
    track_offsets = struct.unpack(f'<{joint_count}I', stream.read(4 * joint_count))

    tracks = []
    for track_offset in track_offsets:
        if track_offset == 0:
            tracks.append(None)
            continue
        stream.seek(tracks_start_offset + track_offset)
        key_count = struct.unpack('<H', stream.read(2))[0]
        frames = list(struct.unpack(f'<{key_count}H', stream.read(2 * key_count)))
        # Frames are padded to 4 bytes
        if key_count % 2 == 0:
            stream.read(2)
        value_size = struct.calcsize(value_format)
        values = [struct.unpack(value_format, stream.read(value_size)) for _ in range(key_count)]
        tracks.append(Track(frames=frames, values=values))
    return tracks


@dataclass
class CMF:
    version: int
    frame_count: int
    flags: int  # bit 1 is set in most looping motions, bit 0 in many additive ones
    name: str
    joint_mask: bytes
    rotation: tuple[float, float, float, float]  # quaternion xyzw
    position: tuple[float, float, float]
    scale: tuple[float, float, float]
    rotations: list[Track | None]  # per joint, int16 quaternion xyzw over 32767
    positions: list[Track | None]  # per joint, local position
    scales: list[Track | None]  # per joint, local scale
    joint_names: list[str] = field(default_factory=list)  # version 3 only

    @classmethod
    def from_stream(cls, stream: BinaryIO) -> 'CMF':
        start_offset = stream.tell()

        # Read header
        magic, version = struct.unpack('<3sB', stream.read(4))
        if magic != MAGIC:
            raise ValueError("Not a CMF")
        frame_count, joint_count, flags = struct.unpack('<HHI', stream.read(8))
        name = stream.read(64).split(b'\x00')[0].decode('utf-8', errors='replace')
        joint_mask = stream.read(32)
        rotation = struct.unpack('<4f', stream.read(16))
        position = struct.unpack('<3f', stream.read(12))
        scale = struct.unpack('<3f', stream.read(12))
        offset_to_rotations, offset_to_positions, offset_to_scales = struct.unpack('<3I', stream.read(12))
        offset_to_joint_names = struct.unpack('<I', stream.read(4))[0] if version >= 3 else 0

        # Read tracks
        rotations = read_tracks(stream, start_offset, offset_to_rotations, joint_count, '<4h')
        positions = read_tracks(stream, start_offset, offset_to_positions, joint_count, '<3f')
        scales = read_tracks(stream, start_offset, offset_to_scales, joint_count, '<3f')

        # Read joint names
        joint_names = []
        if offset_to_joint_names:
            stream.seek(start_offset + offset_to_joint_names)
            joint_names = [stream.read(32).split(b'\x00')[0].decode('utf-8', errors='replace') for _ in range(joint_count)]

        return cls(
            version=version,
            frame_count=frame_count,
            flags=flags,
            name=name,
            joint_mask=joint_mask,
            rotation=rotation,
            position=position,
            scale=scale,
            rotations=rotations,
            positions=positions,
            scales=scales,
            joint_names=joint_names
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> 'CMF':
        return cls.from_stream(BytesIO(data))
