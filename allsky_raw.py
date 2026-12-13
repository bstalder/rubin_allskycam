"""Raw-frame metadata for the allskycam bodies: Canon CR2 (EOS 5D Mark IV, 2021-07-10 -> 2026-12-12 seq 112) and CR3
(EOS R6 Mark III, from 2026-12-12 seq 115).

`exifread` reads CR2 and JPEG directly. It does not read CR3 (an ISO-BMFF container), whose metadata are TIFF streams
in the `CMT1` (IFD0), `CMT2` (Exif IFD) and `CMT3` (Canon MakerNote) boxes in the first ~30 kB of the file. `read_tags`
parses those and returns the same exifread key names for every format, so callers need no format branches.

LibRaw (rawpy >= 0.27, LibRaw 0.22.1) decodes the R6 Mark III CR3 (raw 7144 x 4760, visible 6959 x 4639, RGBG like
the 5D Mk IV), but its per-channel black level for this body is wrong ([0, 32, 96, 64]); the optical-black margins sit
at 2048 in all four planes, so the black level comes from BLACK_BY_MODEL, never from LibRaw.
"""

import io
import struct

RAW_EXTS = ("cr2", "cr3")
# Black level (ADU) of the green plane by EXIF model. 5D Mk IV: the value used since v1 (LibRaw reports 2047/2048).
# R6 Mark III: median of the masked margins of 2026-12-12 seq 115 (2048 in all four Bayer planes, rms 7.2-7.6 ADU);
# the 2026-12-13 ISO 100-6400 photon-transfer pairs read 512 at ISO 100-200 and 2048 from ISO 400 up.
BLACK_BY_MODEL = {"Canon EOS 5D Mark IV": 2049.0, "Canon EOS R6 Mark III": 2048.0}
# model: (highest ISO, black level at and below it)
BLACK_LOW_ISO = {"Canon EOS R6 Mark III": (200, 512.0)}
BLACK_DEFAULT = 2049.0
WHITE = 16383.0  # 14-bit raw maximum on both bodies
# Top of the linear range (raw ADU) by EXIF model, for saturation flags. R6 Mark III: the CR3 metadata's
# LinearityUpperMargin, 12735, well below the 14-bit maximum. The 5D Mk IV keeps the 14-bit maximum used since v1.
LINEAR_BY_MODEL = {"Canon EOS R6 Mark III": 12735.0}
# Bright-star saturation cut for the zero-point fit, by EXIF model: raw ADU (black included) at which a star whose 3x3
# core reaches it is left out of the fit. R6 Mark III: its linear limit (at ISO 400 stars of V ~ 0 reach it, at ISO 800
# V ~ 0.8). 5D Mk IV: no cut, so the 2021-2026 zero points stay as they are; adding one changes them and needs the
# whole archive re-reduced.
STAR_SAT_BY_MODEL = {"Canon EOS R6 Mark III": LINEAR_BY_MODEL["Canon EOS R6 Mark III"]}


def _model(tags):
    return str(tags.get("Image Model", "")).strip()


def _iso(tags):
    try:
        return int(str(tags.get("EXIF ISOSpeedRatings", "0")).split()[0])
    except (ValueError, IndexError):
        return 0


def is_cr3(buf):
    return buf[4:12] == b"ftypcrx "


def raw_ext(name):
    """'cr2' / 'cr3' for a raw file name, else None."""
    ext = str(name).rsplit(".", 1)[-1].lower()
    return ext if ext in RAW_EXTS else None


def black_level(tags):
    model = _model(tags)
    low = BLACK_LOW_ISO.get(model)
    if low and 0 < _iso(tags) <= low[0]:
        return low[1]
    return BLACK_BY_MODEL.get(model, BLACK_DEFAULT)


def linear_limit(tags):
    """Highest raw value (ADU, black included) still on the linear response, for saturation flags."""
    return LINEAR_BY_MODEL.get(_model(tags), WHITE)


def star_sat_level(tags):
    """Raw ADU (black included) at which a star is left out of the zero-point fit, or None for no cut."""
    return STAR_SAT_BY_MODEL.get(_model(tags))


def _cr3_boxes(buf, names=(b"CMT1", b"CMT2", b"CMT3")):
    """Payloads of the CMTn boxes (TIFF streams starting 'II*\\0'); searched by tag in the header region."""
    out = {}
    for n in names:
        i = buf.find(n, 0, 1 << 17)
        if i < 4:
            continue
        size = struct.unpack(">I", buf[i - 4 : i])[0]
        body = buf[i + 4 : i - 4 + size]
        if body[:4] == b"II*\x00":
            out[n.decode()] = body
    return out


def _ifd0(tiff):
    """{tag: value} of IFD0 of a little-endian TIFF stream, for ASCII / SHORT / LONG entries only."""
    (off,) = struct.unpack("<I", tiff[4:8])
    (n,) = struct.unpack("<H", tiff[off : off + 2])
    size = {2: 1, 3: 2, 4: 4}
    out = {}
    for k in range(n):
        tag, typ, cnt, val = struct.unpack(
            "<HHI4s", tiff[off + 2 + 12 * k : off + 14 + 12 * k]
        )
        if typ not in size:
            continue
        nb = size[typ] * cnt
        data = val[:nb] if nb <= 4 else tiff[struct.unpack("<I", val)[0] :][:nb]
        if typ == 2:
            out[tag] = data.split(b"\x00", 1)[0].decode("ascii", "replace").strip()
        else:
            out[tag] = list(struct.unpack(f"<{cnt}{'H' if typ == 3 else 'I'}", data))
    return out


def _canon_makernote(tiff):
    """The Canon MakerNote fields the pipeline uses, under exifread's names (details=True)."""
    ifd, out = _ifd0(tiff), {}
    if isinstance(ifd.get(0x0007), str):
        out["MakerNote FirmwareVersion"] = ifd[0x0007]
    if isinstance(ifd.get(0x0096), str):
        out["MakerNote InternalSerialNumber"] = ifd[0x0096]
    shot = ifd.get(0x0004)
    if isinstance(shot, list) and len(shot) > 12 and shot[12]:
        out["MakerNote CameraTemperature"] = (
            f"{shot[12] - 128} C"  # exifread convert_temp
        )
    return out


def read_tags(buf, details=False):
    """exifread-style {name: value} for a CR2, CR3 or JPEG (whole file or its first 256 kB). Names are stripped
    (exifread pads some MakerNote names). For CR3, CMT1 tags come back as 'Image ...', CMT2 as 'EXIF ...' and, with
    details=True, the MakerNote fields FirmwareVersion / InternalSerialNumber / CameraTemperature.
    """
    import exifread

    if not is_cr3(buf):
        t = exifread.process_file(io.BytesIO(buf), details=details)
        return {k.strip(): v for k, v in t.items()}
    boxes, out = _cr3_boxes(buf), {}
    for box, prefix in (("CMT1", "Image"), ("CMT2", "EXIF")):
        if box in boxes:
            for k, v in exifread.process_file(
                io.BytesIO(boxes[box]), details=False
            ).items():
                if k.startswith("Image "):
                    out[f"{prefix} {k[6:].strip()}"] = v
    if details and "CMT3" in boxes:
        out.update(_canon_makernote(boxes["CMT3"]))
    return out
