import struct
from dataclasses import dataclass
from io import BytesIO
from typing import BinaryIO

MAGICS = (b'KPK\x7f', b'KPKy')


@dataclass
class KPKFile:
    name: str
    data: bytes


@dataclass
class KPK:
    files: list[KPKFile]

    @classmethod
    def from_stream(cls, stream: BinaryIO) -> 'KPK':
        start_offset = stream.tell()
        magic, file_count, unknown = struct.unpack('<4sII', stream.read(12))
        if magic not in MAGICS:
            raise ValueError("Not a KPK")
        file_offsets = struct.unpack(f'<{file_count}I', stream.read(4 * file_count))
        file_sizes = struct.unpack(f'<{file_count}I', stream.read(4 * file_count))

        # Without names, files are known by their position
        file_name_size = struct.unpack('<I', stream.read(4))[0]
        if file_name_size:
            names = [stream.read(file_name_size).split(b'\x00')[0].decode('utf-8', errors='replace') for _ in range(file_count)]
        else:
            names = [str(i) for i in range(file_count)]

        files = []
        for name, offset, size in zip(names, file_offsets, file_sizes):
            if offset < 1:
                continue
            stream.seek(start_offset + offset)
            files.append(KPKFile(name=name, data=stream.read(size)))

        return cls(files=files)

    @classmethod
    def from_bytes(cls, data: bytes) -> 'KPK':
        return cls.from_stream(BytesIO(data))

    def all_files(self) -> list[KPKFile]:
        files = []
        for file in self.files:
            if file.data[:4] in MAGICS:
                files.extend(KPKFile(name=f"{file.name}/{sub.name}", data=sub.data) for sub in KPK.from_bytes(file.data).all_files())
            else:
                files.append(file)
        return files
