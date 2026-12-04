"""Minimal protobuf wire codec for WeChat CGI requests and embedded fields."""


def varint(v: int) -> bytes:
    if v < 0:
        v &= (1 << 64) - 1
    out = bytearray()
    while v > 127:
        out.append((v & 127) | 128)
        v >>= 7
    out.append(v)
    return bytes(out)


def field(n: int, v) -> bytes:
    if isinstance(v, int):
        return varint(n << 3) + varint(v)
    if isinstance(v, str):
        v = v.encode("utf-8")
    return varint((n << 3) | 2) + varint(len(v)) + v


def parse(buf: bytes) -> list[tuple[int, int, object]]:
    """[(field_no, wire_type, value)] of a protobuf message; ValueError when malformed."""
    i, n, out = 0, len(buf), []
    while i < n:
        tag = shift = 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                raise ValueError("malformed protobuf tag")
        fn, wt = tag >> 3, tag & 7
        if fn == 0:
            raise ValueError("invalid protobuf field 0")
        if wt == 0:
            val = shift = 0
            while i < n:
                b = buf[i]
                i += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    raise ValueError("malformed protobuf varint")
            out.append((fn, wt, val))
        elif wt == 1:
            if i + 8 > n:
                raise ValueError("truncated fixed64")
            out.append((fn, wt, buf[i : i + 8]))
            i += 8
        elif wt == 2:
            ln = shift = 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    raise ValueError("malformed protobuf length")
            if i + ln > n:
                raise ValueError("truncated length-delimited field")
            out.append((fn, wt, buf[i : i + ln]))
            i += ln
        elif wt == 5:
            if i + 4 > n:
                raise ValueError("truncated fixed32")
            out.append((fn, wt, buf[i : i + 4]))
            i += 4
        else:
            raise ValueError(f"unsupported wire type {wt}")
    return out


def signed32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - (1 << 32) if v >= (1 << 31) else v
