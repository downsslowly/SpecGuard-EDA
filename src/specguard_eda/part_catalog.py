"""Offline catalog identities shared by comparison, ECO planning and procurement."""
import re


DEFAULT_LDO_CANDIDATES = (
    ("tlv755p.pdf", "TLV75533PDBVR", "C404027"),
    ("tps7a02.pdf", "TPS7A0233PDBVR", None),
    ("ap2112.pdf", "AP2112K-3.3TRG1", None),
    ("rt9193.pdf", "RT9193-33GB", None),
    ("me6211.pdf", "ME6211C33M5G-N", "C82942"),
    ("tps7a20.pdf", "TPS7A2033PDBVR", "C2862740"),
)
DEFAULT_MOSFET_CANDIDATES = (
    ("si2302cds.pdf", "Si2302CDS-T1-GE3", "C10488"),
    ("dmg2302u.pdf", "DMG2302U", None),
    ("ao3400a.pdf", "AO3400A", "C20917"),
)
LIBRARY_IDS = {part.upper(): code for _, part, code in (*DEFAULT_LDO_CANDIDATES, *DEFAULT_MOSFET_CANDIDATES) if code}


def resolve_candidate_lcsc(part: str, supplied: str | None = None) -> str | None:
    known = LIBRARY_IDS.get(part.upper())
    if supplied is None or isinstance(supplied, str) and supplied.strip().upper() == part.upper():
        return known
    if not isinstance(supplied, str) or not re.fullmatch(r"C[1-9][0-9]{3,}", supplied.strip()):
        raise ValueError("目标立创编号格式应为 C 加至少四位数字，首位非零")
    code = supplied.strip()
    if known and code != known:
        raise ValueError(f"{part} 的已知立创编号为 {known}，与输入编号冲突")
    return code
