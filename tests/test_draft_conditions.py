import json
from pathlib import Path

import pytest

from specguard_eda import cli
from specguard_eda.datasheet_evidence import extract_datasheet
from specguard_eda.eprj3_parser import (
    _parse_cap_nominal_uf, _parse_voltage_from_net, draft_conditions_from_snapshot,
    load_board_snapshot, locate_refdes_context,
)
from specguard_eda.models import MosfetOperatingCondition, OperatingCondition
from specguard_eda.multi_category_signoff import evaluate_multi_mosfet
from specguard_eda.pdf_grounding import extract_mosfet_datasheet
from specguard_eda.signoff_engine import evaluate_multi_refdes
from test_web_workbench import running


ROOT = Path(__file__).resolve().parents[1]
LDO = "cases/Case1_Industrial_DualLDO_Board"
MOS = "cases/Case2_Dual_MOSFET_LoadSwitch_Board"
HELD = "cases/Case3_HeldOut_Domestic_LDO_Board"


@pytest.mark.parametrize("net,expected", [("VIN_5V25_A", 5.25), ("VIN_5V80_B", 5.8),
    ("VCC_1V8", 1.8), ("V3P3", 3.3), ("VIN_5V_12V", None), ("VIN", None), (None, None)])
def test_net_labels(net, expected):
    assert _parse_voltage_from_net(net) == expected


@pytest.mark.parametrize("value,part,expected", [("10µF", "", 10), ("100nF", "", .1),
    (None, "CL10A225KO8NNNC", 2.2), ("106", "", 10), ("105", "", 1), ("475", "", 4.7),
    ("104", "", .1), (None, "C123456", None)])
def test_capacitance(value, part, expected):
    assert _parse_cap_nominal_uf({"value": value, "device_name": part}) == expected


@pytest.mark.parametrize("project,refs,voltages", [(LDO, ["U3", "U7"], [5.25, 5.8]),
    (MOS, ["Q1", "Q2"], [12., 24.]), (HELD, ["U1"], [5.])])
def test_board_drafts(project, refs, voltages):
    snapshot = load_board_snapshot(ROOT / project)
    drafts = draft_conditions_from_snapshot(snapshot, refs)
    is_mos = project == MOS
    conditions = []
    assert [d["refdes"] for d in drafts] == refs
    for d, v in zip(drafts, voltages):
        c = d["condition"]
        field = "vds_max_v" if is_mos else "vin_max_v"
        assert c[field] == v and d["supply_net"] in d["inferred_fields"][field]
        assert {k for k in c if c[k] is None} <= set(d["unconfirmed_fields"])
        assert d["category"] == ("mosfet" if is_mos else "ldo")
        if is_mos:
            assert c["id_max_a"] is c["vgs_drive_min_v"] is c["vgs_drive_max_v"] is None
            assert c["channel"] == "N"
            conditions.append(MosfetOperatingCondition(**c))
        else:
            assert c["vout_expected_v"] == 3.3 and c["cout_nominal_uf"] == 2.2
            assert c["iout_max_ma"] is c["en_high_min_v"] is c["cout_effective_uf"] is None
            conditions.append(OperatingCondition(**c))
    if project == HELD:
        return
    if is_mos:
        evaluate, extract = evaluate_multi_mosfet, extract_mosfet_datasheet
        orig, cand = ("ao3400a.pdf", "AO3400A"), ("si2302cds.pdf", "Si2302CDS-T1-GE3")
    else:
        evaluate, extract = evaluate_multi_refdes, extract_datasheet
        orig, cand = ("tps7a20.pdf", "TPS7A2033PDBVR"), ("tlv755p.pdf", "TLV75533PDBVR")
    sheets = [extract(ROOT / "datasheets" / pdf, part) for pdf, part in (orig, cand)]
    results = evaluate(*sheets, conditions, contexts={r: locate_refdes_context(snapshot, r) for r in refs})
    assert [r.status.value for r in results] == ["MANUAL_REVIEW", "REJECT"]
    limit = next(c for c in results[1].checks if c.check_id == ("vds_max" if is_mos else "vin_rec_max"))
    assert limit.margin == pytest.approx(-4. if is_mos else -.3)


def test_inspect_json(capsys):
    assert cli.main(["inspect", str(ROOT / LDO), "--refdes", "U3", "U7", "--draft-conditions", "--json"]) == 0
    drafts = json.loads(capsys.readouterr().out)["condition_drafts"]
    assert [d["condition"]["vin_max_v"] for d in drafts] == [5.25, 5.8]


def test_draft_endpoint():
    with running(ROOT) as client:
        route = "/api/draft-conditions"
        response = client.post(route, json={"project": LDO})
        assert response.status_code == 200
        data = response.json()
        assert data["conditions"] == [d["condition"] for d in data["drafts"]]
        assert [c["refdes"] for c in data["conditions"]] == ["U3", "U7"]
        response = client.post(route, json={"project": MOS, "refdes": ["Q2"], "category": "mosfet"})
        assert response.json()["conditions"][0]["vds_max_v"] == 24
        assert client.post(route, json={"project": "../outside"}).status_code == 403
        assert client.post(route, json={"project": LDO}, headers={"Origin": "https://example.org"}).status_code == 403
        assert client.post(route, content="{}").status_code == 415
