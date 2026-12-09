import struct
from dataclasses import dataclass, field
from io import BytesIO
from typing import BinaryIO

from .binary_writer import BinaryWriter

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
        values = list(struct.iter_unpack(value_format, stream.read(struct.calcsize(value_format) * key_count)))
        tracks.append(Track(frames=frames, values=values))
    return tracks


def write_tracks(writer, tracks: list[Track | None], value_format: str) -> None:
    start_offset = writer.tell()
    placeholders = [writer.write_placeholder('<I', start_offset) for _ in tracks]
    for placeholder, track in zip(placeholders, tracks):
        if track is None:
            continue
        writer.patch_placeholder(placeholder, writer.tell())
        writer.write_struct('<H', len(track.frames))
        writer.write_struct(f'<{len(track.frames)}H', *track.frames)
        if len(track.frames) % 2 == 0:
            writer.write(b'\x00\x00')
        for value in track.values:
            writer.write_struct(value_format, *value)


def write_name(writer, name: str, size: int) -> None:
    data = name.encode('utf-8')
    if len(data) >= size:
        raise ValueError(f"Name too long (max {size - 1} bytes): {name}")
    writer.write(data.ljust(size, b'\x00'))


@dataclass
class CMF:
    version: int
    frame_count: int
    flags: int  # bit 1 is set in most looping motions; bit 0 marks additive ones
    name: str
    joint_mask: bytes
    rotation: tuple[float, float, float, float]  # quaternion xyzw
    position: tuple[float, float, float]
    scale: tuple[float, float, float]
    rotations: list[Track | None]  # per joint, int16 quaternion xyzw over 32767
    positions: list[Track | None]  # per joint, local position
    scales: list[Track | None]  # per joint, local scale
    joint_names: list[str] = field(default_factory=list)  # version 3 only

    # The game skips a track whose mask bit is clear or that lies past the mask, and poses its joint at rest.
    # Track 0 also drives the root motion, whatever joint it names.
    def plays(self, track: int) -> bool:
        return track < 8 * len(self.joint_mask) and bool(self.joint_mask[track // 8] >> (track % 8) & 1)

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

    def write_to(self, writer) -> None:
        start_offset = writer.tell()
        joint_count = len(self.rotations)

        # Write header
        writer.write(MAGIC)
        writer.write_struct('<BHHI', self.version, self.frame_count, joint_count, self.flags)
        write_name(writer, self.name, 64)
        writer.write(self.joint_mask)
        writer.write_struct('<4f', *self.rotation)
        writer.write_struct('<3f', *self.position)
        writer.write_struct('<3f', *self.scale)
        rotations_placeholder = writer.write_placeholder('<I', start_offset)
        positions_placeholder = writer.write_placeholder('<I', start_offset)
        scales_placeholder = writer.write_placeholder('<I', start_offset)
        joint_names_placeholder = writer.write_placeholder('<I', start_offset) if self.version >= 3 else None

        # Write tracks; the game leaves out the scale group when no joint has scale keys
        writer.patch_placeholder(rotations_placeholder, writer.tell())
        write_tracks(writer, self.rotations, '<4h')
        writer.patch_placeholder(positions_placeholder, writer.tell())
        write_tracks(writer, self.positions, '<3f')
        if any(self.scales):
            writer.patch_placeholder(scales_placeholder, writer.tell())
            write_tracks(writer, self.scales, '<3f')

        # Write joint names
        if joint_names_placeholder is not None:
            writer.patch_placeholder(joint_names_placeholder, writer.tell())
            for name in self.joint_names:
                write_name(writer, name, 32)

    def to_bytes(self) -> bytes:
        writer = BinaryWriter()
        self.write_to(writer)
        return writer.get_bytes()
