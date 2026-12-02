"""CFB（Compound File Binary，即 OLE2 复合文档）只读解析器（标准库实现，零第三方依赖）。

为什么需要它
============
``.doc`` / ``.xls`` / ``.ppt`` 这三种"97-2003 旧版 Office"格式**不是**单一数据流，
而是一个小文件系统（Compound File）：512 字节扇区、FAT 扇区链、目录项、mini-FAT……
正文放在名为 ``WordDocument`` / ``Workbook`` / ``PowerPoint Document`` 的流里。

本机没有 ``olefile`` / ``xlrd`` / ``python-pptx``，而项目约束是**零新增依赖**，
因此这里自己实现**只读**的最小可用子集。功能范围**刻意收窄**：

- 只读，不写；
- 只取目录项与流字节，不解析 CLSID / 时间戳 / 属性集；
- 只支持 CFB v3（512B 扇区）与 v4（4096B 扇区）两种标准形态。

安全与健壮性（对应规格书第五条第 4 点"不信任文件内容"）
=====================================================
CFB 是**高度自指的格式**（FAT 指向扇区、扇区又含 FAT），天然存在三类攻击面：

1. **FAT 环**：扇区链首尾相接会死循环 → 全程记录已访问扇区号，重入即报错；
2. **越界扇区号**：指向文件末尾之外 → 每次取扇区前校验上界；
3. **扇区数/体积失控**：``nFAT`` 巨大 → 对 FAT 扇区数、目录项数、单流长度设上限。

任何异常统一抛 :class:`CfbError`（带稳定 ``code``），调用方据此转成安全文案，
**绝不**把原始异常或文件路径回传给用户。
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

#: CFB 文件头魔数（与 pipeline._MAGIC 的 ``ole`` 同一串，这里独立声明以免循环依赖）。
SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

_FREESECT = 0xFFFFFFFF
_ENDOFCHAIN = 0xFFFFFFFE
_FATSECT = 0xFFFFFFFD
_DIFSECT = 0xFFFFFFFC

#: 特殊标记的**语义名字**（报错时说人话，不显示十六进制）。
_SPECIAL = {
    _FREESECT: "空闲扇区",
    _ENDOFCHAIN: "链结束",
    _FATSECT: "FAT 扇区",
    _DIFSECT: "DIFAT 扇区",
}

#: 上限（防恶意/损坏文件把内存吃满）。口径与 kb 的单文件 50 MB 一致，
#: 另加"扇区数"与"目录项数"两道独立闸门 —— 体积小但结构爆炸的样本也能拦住。
MAX_SECTOR_COUNT = 4_000_000      # 约 2 GB（512B 扇区）/ 16 GB（4096B）的理论上限
MAX_DIR_ENTRIES = 20_000
MAX_STREAMS = 5_000
MINI_CUTOFF_DEFAULT = 4096

_HEADER_SIZE = 512
_DIR_ENTRY_SIZE = 128


class CfbError(Exception):
    """CFB 解析失败的统一异常，带稳定 ``code`` 供上层转换为安全文案。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class DirEntry:
    """一个目录项（存储或流）。"""

    name: str
    obj_type: int        # 1=storage 2=stream 5=root
    start_sector: int
    size: int

    @property
    def is_stream(self) -> bool:
        return self.obj_type == 2

    @property
    def is_root(self) -> bool:
        return self.obj_type == 5


def is_cfb(data: bytes) -> bool:
    """魔数判定：是否为 CFB 复合文档。"""
    return bool(data) and data[:8] == SIGNATURE


class CfbFile:
    """一个已打开的 CFB 复合文档（只读）。

    用法::

        with CfbFile(data) as cfb:
            raw = cfb.read_stream("WordDocument")   # 取流字节；不存在返回 None
            names = cfb.stream_names()              # 列出所有流名（调试/判型用）
    """

    def __init__(self, data: bytes) -> None:
        self._data = data if isinstance(data, (bytes, bytearray)) else bytes(data)
        self._parse_header()
        self._fat: list[int] = []
        self._mini_fat: list[int] = []
        self._dir_entries: list[DirEntry] = []
        self._by_name: dict[str, DirEntry] = {}
        self._parse_fat()
        self._parse_directory()
        self._mini_stream: bytes | None = None

    # ---------------- 资源管理 ----------------
    def __enter__(self) -> "CfbFile":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._data = b""
        self._fat = []
        self._mini_fat = []
        self._dir_entries = []
        self._by_name = {}
        self._mini_stream = None

    # ---------------- 头部 ----------------
    def _parse_header(self) -> None:
        d = self._data
        if len(d) < _HEADER_SIZE:
            raise CfbError("INVALID_FILE_CONTENT", "文件过小，不是有效的复合文档。")
        if d[:8] != SIGNATURE:
            raise CfbError("INVALID_FILE_CONTENT", "不是复合文档（文件头魔数不符）。")

        (self.minor, self.major, self.byte_order,
         sector_shift, mini_shift) = struct.unpack_from("<HHHHH", d, 24)

        if self.byte_order != 0xFFFE:
            raise CfbError("INVALID_FILE_CONTENT", "复合文档字节序不是小端序，无法解析。")
        if sector_shift not in (9, 12):
            raise CfbError("INVALID_FILE_CONTENT",
                           f"复合文档扇区大小异常（2^{sector_shift}），无法解析。")
        if mini_shift > sector_shift:
            raise CfbError("INVALID_FILE_CONTENT", "复合文档 mini 扇区配置异常。")

        self.sector_size = 1 << sector_shift
        self.mini_sector_size = 1 << mini_shift
        if self.sector_size == 4096:
            # v4：目录扇区数在 40..43；v3 该字段必须为 0
            self.num_dir_sectors = struct.unpack_from("<I", d, 40)[0]
        else:
            self.num_dir_sectors = 0

        # 偏移 44 起共 8 个 DWORD：FAT 扇区数 / 首目录扇区 / 事务号 /
        # mini 流阈值 / 首 mini-FAT 扇区 / mini-FAT 扇区数 / 首 DIFAT / DIFAT 扇区数。
        (self.num_fat_sectors, self.first_dir_sector, _txn,
         self.mini_cutoff, self.first_mini_fat, self.num_mini_fat,
         self.first_difat, self.num_difat) = struct.unpack_from("<IIIIIIII", d, 44)

        if self.mini_cutoff == 0:
            self.mini_cutoff = MINI_CUTOFF_DEFAULT

        if self.num_fat_sectors > MAX_SECTOR_COUNT:
            raise CfbError("FILE_TOO_LARGE", "复合文档 FAT 扇区数异常，已拒绝。")

    # ---------------- 扇区读写 ----------------
    def _sector_offset(self, sid: int) -> int:
        """扇区号 → 文件内字节偏移。第 0 号扇区紧接头之后。"""
        return (sid + 1) * self.sector_size

    def _read_sector(self, sid: int) -> bytes:
        if sid < 0:
            raise CfbError("INVALID_FILE_CONTENT",
                           f"复合文档引用了非法扇区号（{_SPECIAL.get(sid & 0xFFFFFFFF, sid)}）。")
        off = self._sector_offset(sid)
        end = off + self.sector_size
        if off < 0 or end > len(self._data):
            raise CfbError("INVALID_FILE_CONTENT",
                           f"复合文档引用了越界扇区（#{sid}），文件可能已损坏。")
        return self._data[off:end]

    # ---------------- FAT / DIFAT ----------------
    def _parse_fat(self) -> None:
        d = self._data
        # DIFAT：头部 76..511 共 109 个 FAT 扇区号；超出部分由 DIFAT 扇区链提供。
        difat: list[int] = []
        for i in range(109):
            val = struct.unpack_from("<I", d, 76 + i * 4)[0]
            if val == _FREESECT:
                break
            difat.append(val)

        # DIFAT 扇区链：每个扇区末尾 4 字节指向下一个 DIFAT 扇区。
        sid = self.first_difat
        seen: set[int] = set()
        per_sector = self.sector_size // 4
        guard = 0
        while sid not in (_ENDOFCHAIN, _FREESECT) and sid < MAX_SECTOR_COUNT:
            if sid in seen:
                raise CfbError("INVALID_FILE_CONTENT", "复合文档 DIFAT 链存在环，已中止。")
            seen.add(sid)
            sec = self._read_sector(sid)
            for i in range(per_sector - 1):
                val = struct.unpack_from("<I", sec, i * 4)[0]
                if val == _FREESECT:
                    continue
                difat.append(val)
            sid = struct.unpack_from("<I", sec, (per_sector - 1) * 4)[0]
            guard += 1
            if guard > MAX_DIR_ENTRIES:
                raise CfbError("INVALID_FILE_CONTENT", "复合文档 DIFAT 链过长，已中止。")

        # 读每个 FAT 扇区，拼成完整 FAT 数组。
        fat: list[int] = []
        for fsid in difat:
            sec = self._read_sector(fsid)
            count = self.sector_size // 4
            fat.extend(struct.unpack_from(f"<{count}I", sec, 0))
            if len(fat) > MAX_SECTOR_COUNT:
                raise CfbError("FILE_TOO_LARGE", "复合文档 FAT 表过大，已拒绝。")
        self._fat = fat

        # Mini-FAT（小流专用）：由 mini-FAT 扇区链拼接。
        if self.num_mini_fat > 0 and self.first_mini_fat not in (_ENDOFCHAIN, _FREESECT):
            mini: list[int] = []
            for msid in self._chain(self.first_mini_fat):
                sec = self._read_sector(msid)
                count = self.sector_size // 4
                mini.extend(struct.unpack_from(f"<{count}I", sec, 0))
            self._mini_fat = mini

    def _chain(self, start: int) -> list[int]:
        """沿 FAT 走出扇区链。**带环检测与上界校验**。"""
        out: list[int] = []
        seen: set[int] = set()
        sid = start
        while sid not in (_ENDOFCHAIN, _FREESECT):
            if sid in seen:
                raise CfbError("INVALID_FILE_CONTENT", "复合文档扇区链存在环，已中止。")
            seen.add(sid)
            out.append(sid)
            if sid >= len(self._fat):
                # FAT 表里没有这一项 → 链在 FAT 之外，视为损坏
                raise CfbError("INVALID_FILE_CONTENT",
                               f"复合文档扇区链越出 FAT 表（#{sid}），文件可能已损坏。")
            sid = self._fat[sid]
            if len(out) > MAX_SECTOR_COUNT:
                raise CfbError("FILE_TOO_LARGE", "复合文档扇区链过长，已拒绝。")
        return out

    # ---------------- 目录 ----------------
    def _full_stream(self, start_sector: int) -> bytes:
        """按普通 FAT 链读出一个完整流。"""
        return b"".join(self._read_sector(s) for s in self._chain(start_sector))

    def _load_mini_stream(self) -> bytes:
        """root 目录项的起始扇区指向「mini 流的容器」（一段普通流）。"""
        if self._mini_stream is None:
            root = next((e for e in self._dir_entries if e.is_root), None)
            self._mini_stream = self._full_stream(root.start_sector) if root else b""
        return self._mini_stream

    def _read_mini_stream(self, start_sector: int, size: int) -> bytes:
        """小流（< mini_cutoff）存在 mini stream 里，按 mini-FAT 链切分。"""
        container = self._load_mini_stream()
        out = bytearray()
        seen: set[int] = set()
        sid = start_sector
        while sid not in (_ENDOFCHAIN, _FREESECT):
            if sid in seen:
                raise CfbError("INVALID_FILE_CONTENT", "复合文档 mini 扇区链存在环，已中止。")
            seen.add(sid)
            off = sid * self.mini_sector_size
            if off + self.mini_sector_size > len(container):
                raise CfbError("INVALID_FILE_CONTENT", "复合文档 mini 流越界，文件可能已损坏。")
            out.extend(container[off:off + self.mini_sector_size])
            if sid >= len(self._mini_fat):
                break
            sid = self._mini_fat[sid]
            if len(out) > MAX_SECTOR_COUNT * self.mini_sector_size:
                raise CfbError("FILE_TOO_LARGE", "复合文档 mini 流过长，已拒绝。")
        return bytes(out[:size]) if size > 0 else bytes(out)

    def _parse_directory(self) -> None:
        entries: list[DirEntry] = []
        seen: set[int] = set()
        for sid in self._chain(self.first_dir_sector):
            if sid in seen:
                raise CfbError("INVALID_FILE_CONTENT", "复合文档目录链存在环，已中止。")
            seen.add(sid)
            sec = self._read_sector(sid)
            for base in range(0, len(sec), _DIR_ENTRY_SIZE):
                chunk = sec[base:base + _DIR_ENTRY_SIZE]
                if len(chunk) < _DIR_ENTRY_SIZE:
                    break
                obj_type = chunk[66]
                if obj_type == 0:
                    continue
                raw_name_len = struct.unpack_from("<H", chunk, 64)[0]
                # 名称长度含结尾 \0，且必须落在 [2,64] 内（32 个 UTF-16 码元）
                if not (2 <= raw_name_len <= 64):
                    continue
                name = chunk[:raw_name_len - 2].decode("utf-16-le", errors="ignore")
                start_sector = struct.unpack_from("<I", chunk, 116)[0]
                size = struct.unpack_from("<Q", chunk, 120)[0]
                # v3 只使用低 4 字节作为大小
                if self.sector_size == 512:
                    size &= 0xFFFFFFFF
                entries.append(DirEntry(name=name, obj_type=obj_type,
                                        start_sector=start_sector, size=size))
                if len(entries) > MAX_DIR_ENTRIES:
                    raise CfbError("FILE_TOO_LARGE", "复合文档目录项过多，已拒绝。")
        self._dir_entries = entries
        # 目录树是红黑树，但**名称在整棵树上唯一**，线性建表足够且更稳（不递归）。
        for e in entries:
            if e.is_stream or e.is_root:
                self._by_name.setdefault(e.name, e)
        if len(self._by_name) > MAX_STREAMS:
            raise CfbError("FILE_TOO_LARGE", "复合文档流数量过多，已拒绝。")

    # ---------------- 对外接口 ----------------
    def stream_names(self) -> list[str]:
        """所有流（含 root）的名称，按目录顺序。"""
        return [e.name for e in self._dir_entries if e.is_stream or e.is_root]

    def has_stream(self, name: str) -> bool:
        return name in self._by_name

    def read_stream(self, name: str) -> bytes | None:
        """按名称读取流内容；不存在返回 ``None``。

        小于 ``mini_cutoff`` 的流走 mini-FAT，否则走普通 FAT —— 由**大小**决定，
        不能凭目录项里的起始扇区猜（两种链的编号空间不同）。
        """
        entry = self._by_name.get(name)
        if entry is None or not (entry.is_stream or entry.is_root):
            return None
        return self._read_entry(entry)

    def _read_entry(self, entry: DirEntry) -> bytes:
        if entry.is_root:
            return self._full_stream(entry.start_sector)
        if entry.size < self.mini_cutoff:
            return self._read_mini_stream(entry.start_sector, entry.size)
        return self._full_stream(entry.start_sector)[:entry.size] if entry.size else self._full_stream(entry.start_sector)


__all__ = ["SIGNATURE", "CfbError", "DirEntry", "CfbFile", "is_cfb"]
