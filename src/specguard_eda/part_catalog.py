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
# Project owner's catalog check. External conflicts only, never board-verified SKU grants.
EXTERNAL_PROVENANCE = {
    "C6186": {"manufacturer": "Advanced Monolithic Systems", "mpn": "AMS1117-3.3",
              "package": "SOT-223", "source": "LCSC official catalog (C6186)", "verified_at": "2026-12-13"},
}
_KNOWN_EXTERNAL_LCSC_OWNERS = {code: p["mpn"] for code, p in EXTERNAL_PROVENANCE.items()}
LCSC_PARTS = {**_KNOWN_EXTERNAL_LCSC_OWNERS, **{code: part for part, code in LIBRARY_IDS.items()}}


def is_verified_catalog_lcsc(part: str, code: str | None) -> bool:
    """Return True only when (part, code) matches a known catalog mapping."""
    if not code:
        return False
    return LIBRARY_IDS.get(part.strip().upper()) == code.strip()


def resolve_candidate_lcsc(part: str, supplied: str | None = None) -> str | None:
    known = LIBRARY_IDS.get(part.strip().upper())
    if supplied is None or isinstance(supplied, str) and supplied.strip().upper() == part.strip().upper():
        return known
    if not isinstance(supplied, str) or not re.fullmatch(r"C[1-9][0-9]{3,}", supplied.strip()):
        raise ValueError("目标立创编号格式应为 C 加至少四位数字，首位非零")
    code = supplied.strip()
    if known and code != known:
        raise ValueError(f"{part} 的已知立创编号为 {known}，与输入编号冲突")
    owner = LCSC_PARTS.get(code)
    if owner and owner.upper() != part.strip().upper():
        raise ValueError(f"{code} 已知属于 {owner}，不能用于 {part}")
    return code
