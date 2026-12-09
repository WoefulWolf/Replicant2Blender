import struct
from dataclasses import dataclass, field
from io import BytesIO
from typing import BinaryIO

MAGIC = b'CJF\x01'
# The game poses skeletons in fixed 256-joint buffers and crashes on larger ones
MAX_JOINTS = 256


def read_name(stream: BinaryIO) -> str:
    return stream.read(32).split(b'\x00')[0].decode('utf-8', errors='replace')


def write_name(writer, name: str) -> None:
    data = name.encode('utf-8')
    if len(data) > 31:
        raise ValueError(f"CJF name too long (max 31 bytes): {name}")
    writer.write(data.ljust(32, b'\x00'))


@dataclass
class CJF:
    name: str
    flag: int = 0
    bounds: tuple[float, ...] = (0.0,) * 10  # AABB min, AABB max, sphere center, sphere radius
    joint_names: list[str] = field(default_factory=list)
    lengths: list[float] = field(default_factory=list)
    parents: list[int] = field(default_factory=list)
    first_children: list[int] = field(default_factory=list)
    next_siblings: list[int] = field(default_factory=list)
    matrices: list[tuple[float, ...]] = field(default_factory=list)  # 16 floats, translation in 12..14
    inverse_matrices: list[tuple[float, ...]] = field(default_factory=list)  # 16 floats
    local_transforms: list[tuple[float, ...]] = field(default_factory=list)  # rotation xyzw, position xyz0, scale xyz0

    @classmethod
    def from_stream(cls, stream: BinaryIO) -> 'CJF':
        start_offset = stream.tell()
        if stream.read(4) != MAGIC:
            raise ValueError("Not a CJF")
        name = read_name(stream)
        joint_count, flag = struct.unpack('<HH', stream.read(4))

        # Section offsets are relative to the start of the CJF
        (offset_to_bounds, offset_to_joints, offset_to_lengths, offset_to_tree,
         offset_to_matrices, offset_to_inverse_matrices, offset_to_local_transforms) = struct.unpack('<7I', stream.read(28))

        # Read bounds
        stream.seek(start_offset + offset_to_bounds)
        bounds = struct.unpack('<10f', stream.read(40))

        # Read joint names, each after its own index
        stream.seek(start_offset + offset_to_joints)
        joint_names = []
        for _ in range(joint_count):
            stream.read(4)
            joint_names.append(read_name(stream))

        # Read lengths
        stream.seek(start_offset + offset_to_lengths)
        lengths = list(struct.unpack(f'<{joint_count}f', stream.read(4 * joint_count)))

        # Read hierarchy
        stream.seek(start_offset + offset_to_tree)
        parents = list(struct.unpack(f'<{joint_count}h', stream.read(2 * joint_count)))
        first_children = list(struct.unpack(f'<{joint_count}h', stream.read(2 * joint_count)))
        next_siblings = list(struct.unpack(f'<{joint_count}h', stream.read(2 * joint_count)))

        # Read matrices
        stream.seek(start_offset + offset_to_matrices)
        matrices = [struct.unpack('<16f', stream.read(64)) for _ in range(joint_count)]
        stream.seek(start_offset + offset_to_inverse_matrices)
        inverse_matrices = [struct.unpack('<16f', stream.read(64)) for _ in range(joint_count)]

        # Read local transforms
        stream.seek(start_offset + offset_to_local_transforms)
        local_transforms = [struct.unpack('<12f', stream.read(48)) for _ in range(joint_count)]

        return cls(
            name=name,
            flag=flag,
            bounds=bounds,
            joint_names=joint_names,
            lengths=lengths,
            parents=parents,
            first_children=first_children,
            next_siblings=next_siblings,
            matrices=matrices,
            inverse_matrices=inverse_matrices,
            local_transforms=local_transforms
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> 'CJF':
        return cls.from_stream(BytesIO(data))

    def write_to(self, writer) -> None:
        start_offset = writer.tell()
        joint_count = len(self.joint_names)

        # Write header
        writer.write(MAGIC)
        write_name(writer, self.name)
        writer.write_struct('<HH', joint_count, self.flag)

        # Write offset placeholders
        bounds_placeholder = writer.write_placeholder('<I', start_offset)
        joints_placeholder = writer.write_placeholder('<I', start_offset)
        lengths_placeholder = writer.write_placeholder('<I', start_offset)
        tree_placeholder = writer.write_placeholder('<I', start_offset)
        matrices_placeholder = writer.write_placeholder('<I', start_offset)
        inverse_matrices_placeholder = writer.write_placeholder('<I', start_offset)
        local_transforms_placeholder = writer.write_placeholder('<I', start_offset)

        # Write bounds
        writer.patch_placeholder(bounds_placeholder, writer.tell())
        writer.write_struct('<10f', *self.bounds)

        # Write joint names
        writer.patch_placeholder(joints_placeholder, writer.tell())
        for k, name in enumerate(self.joint_names):
            writer.write_struct('<I', k)
            write_name(writer, name)

        # Write lengths
        writer.patch_placeholder(lengths_placeholder, writer.tell())
        writer.write_struct(f'<{joint_count}f', *self.lengths)

        # Write hierarchy
        writer.patch_placeholder(tree_placeholder, writer.tell())
        writer.write_struct(f'<{joint_count}h', *self.parents)
        writer.write_struct(f'<{joint_count}h', *self.first_children)
        writer.write_struct(f'<{joint_count}h', *self.next_siblings)

        # Write matrices; only this section is aligned
        writer.align_relative_proper(start_offset, 16)
        writer.patch_placeholder(matrices_placeholder, writer.tell())
        for matrix in self.matrices:
            writer.write_struct('<16f', *matrix)
        writer.patch_placeholder(inverse_matrices_placeholder, writer.tell())
        for matrix in self.inverse_matrices:
            writer.write_struct('<16f', *matrix)

        # Write local transforms
        writer.patch_placeholder(local_transforms_placeholder, writer.tell())
        for transform in self.local_transforms:
            writer.write_struct('<12f', *transform)
