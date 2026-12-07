"""Tests for cloud-inventory export functions + inventory item stats."""

from __future__ import annotations

import shutil
import typing as t
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from arkparser import (
    CloudInventory,
    CryopodCreature,
    export_cloud_inventory,
    export_cluster_items,
    export_cluster_uploads,
)
from arkparser.common.normalization import normalize_indexed_data, normalize_indexed_list
from arkparser.export import (
    _apply_stat_aliases,
    _combine_item_id,
    _expand_stat_slots,
    _pascal_to_snake,
    _uploaded_item_dict,
)

# Top-level inventory-entry keys that intentionally keep legacy (camelCase)
# casing for ASV schema parity; everything else is snake_case.
_LEGACY_CAMEL_KEYS = {"itemId"}

# Real cluster files (not committed: they hold player upload data). Tests that
# need them skip when absent.
_LOCAL_SAVES = Path(__file__).resolve().parent.parent / "references" / "local_saves"
ASE_CRYOPOD_UPLOADS = _LOCAL_SAVES / "ase_cluster_drift" / "2533274854487560"  # cryopod items in ArkItems
ASE_DINO_UPLOADS = _LOCAL_SAVES / "ase_cluster_drift" / "2533274829298794"  # ArkTamedDinosData entries
ASA_CRYOPOD_UPLOADS = _LOCAL_SAVES / "asa_cluster" / "000297eb6c36484ab95c75d7bbbc8629"
ASA_DINO_UPLOADS = _LOCAL_SAVES / "asa_cluster" / "000214bd2a0f49ae8199129129d6a9de"  # ArkTamedDinosData entries


def _fixture(path: Path) -> Path:
    if not path.exists():
        pytest.skip(f"Fixture not available: {path}")
    return path


def _stub_cluster_file(name: str | None, dino_blobs: list[bytes], cryopods: list[tuple[CryopodCreature, int]]) -> t.Any:
    """Duck-typed ASE cluster file: ``dino_blobs`` in ArkTamedDinosData, ``(creature, upload_time)`` as ArkItems."""
    my_ark_data = {"ArkTamedDinosData": [{"DinoData": b, "UploadTime": 1_700_000_000} for b in dino_blobs]}
    items = [
        SimpleNamespace(
            blueprint="PrimalItem_WeaponEmptyCryopod.PrimalItem_WeaponEmptyCryopod_C",
            name="Cryopod",
            raw_data={},
            is_cryopod=True,
            cryopod_creature=creature,
            upload_time=upload_time,
        )
        for creature, upload_time in cryopods
    ]
    return SimpleNamespace(
        source_path=Path(name) if name else None,
        uploaded_items=items,
        get_property_value=lambda prop, default=None: my_ark_data if prop == "MyArkData" else default,
    )


@pytest.mark.parametrize("src", [ASE_CRYOPOD_UPLOADS, ASA_CRYOPOD_UPLOADS], ids=["ase", "asa"])
def test_cluster_uploads_keep_copies_across_files(src: Path, tmp_path: Path) -> None:
    # Two players holding the same dinos in their cluster files: every copy is
    # exported, each naming the file it came from. Regression: one seen-set
    # spanned the whole cluster folder, so the second player's copies vanished.
    names = ("2535000000000001", "2535000000000002")
    for name in names:
        shutil.copyfile(_fixture(src), tmp_path / name)
    invs = [CloudInventory.load(tmp_path / name) for name in names]
    single = export_cluster_uploads(invs[:1])
    both = export_cluster_uploads(invs)
    assert single, "fixture holds uploaded tames"
    assert all(r["dinoid"] not in ("", "0") for r in single), "every copy needs its real dino id to match on"
    assert {r["cluster_file"] for r in single} == {names[0]}
    assert len(both) == 2 * len(single)
    files_by_id: dict[str, set[str]] = defaultdict(set)
    for rec in both:
        files_by_id[rec["dinoid"]].add(rec["cluster_file"])
    assert all(files_by_id[rec["dinoid"]] == set(names) for rec in single)


def test_cluster_uploads_decode_dinos_uploaded_without_a_cryopod() -> None:
    # ArkTamedDinosData[].DinoData arrives as ``bytes`` (raw byte arrays are
    # bytes since 0.5.2). Regression: only ``list`` was accepted, so every ASE
    # dino uploaded straight from the obelisk was silently dropped.
    inv = CloudInventory.load(_fixture(ASE_DINO_UPLOADS))
    my_ark_data = normalize_indexed_data(inv.get_property_value("MyArkData"))
    entries = normalize_indexed_list(my_ark_data["ArkTamedDinosData"])
    assert entries and all(isinstance(normalize_indexed_data(e)["DinoData"], bytes) for e in entries)
    records = export_cluster_uploads([inv])
    assert len(records) == len(entries)
    assert all(r["uploadedTime"] and r["cluster_file"] == ASE_DINO_UPLOADS.name for r in records)


def test_cluster_file_keeps_every_upload_of_one_dino() -> None:
    inv = CloudInventory.load(_fixture(ASE_DINO_UPLOADS))
    my_ark_data = normalize_indexed_data(inv.get_property_value("MyArkData"))
    entry = normalize_indexed_data(normalize_indexed_list(my_ark_data["ArkTamedDinosData"])[0])
    blob = bytes(entry["DinoData"])
    creature = CryopodCreature.from_cryopod_bytes(blob)
    assert creature is not None

    # One dino uploaded straight from the obelisk, then twice more as cryopods
    # holding the same dino id days and months later (a live PvE Phoenix): three
    # uploads, three copies. Regression: a cryopod whose id the file already
    # listed in ArkTamedDinosData was dropped as the "same upload".
    later = [(creature, 1_700_200_000), (creature, 1_715_000_000)]
    records = export_cluster_uploads([_stub_cluster_file("A", [blob], later)])
    assert len(records) == 3
    assert len({r["dinoid"] for r in records}) == 1 and records[0]["dinoid"] not in ("", "0")
    assert len({r["uploadedTime"] for r in records}) == 3

    # The same dino in two players' files is two copies, told apart by file.
    two_files = export_cluster_uploads(
        [_stub_cluster_file("A", [blob], []), _stub_cluster_file("B", [], [(creature, 1_700_000_000)])]
    )
    assert [r["cluster_file"] for r in two_files] == ["A", "B"]
    assert two_files[0]["dinoid"] == two_files[1]["dinoid"]

    # A cloud inventory loaded from bytes has no file name.
    assert export_cluster_uploads([_stub_cluster_file(None, [blob], [])])[0]["cluster_file"] is None


def test_asa_cluster_cryopods_carry_their_dino_id() -> None:
    # ASA keeps a cryopod's dino id inside the compressed "Dino" blob; the
    # item's AssociatedDinoID1/2 repeat it on most pods but are 0 on some.
    # Regression: every ASA cluster tame exported dinoid "0".
    inv = CloudInventory.load(_fixture(ASA_CRYOPOD_UPLOADS))
    assert inv.is_asa
    records = export_cluster_uploads([inv])
    assert records and all(r["dinoid"] not in ("", "0") for r in records)
    plain: set[str] = set()
    for item in inv.uploaded_items:
        tribute = normalize_indexed_data(item.raw_data.get("ArkTributeItem", {}))
        id1, id2 = tribute.get("AssociatedDinoID1", 0), tribute.get("AssociatedDinoID2", 0)
        if item.is_cryopod and (id1 or id2):
            plain.add(str((id1 << 32) | id2))  # ASA dinoid form: the 64-bit id
    assert plain and plain <= {r["dinoid"] for r in records}


def test_asa_dinos_uploaded_without_a_cryopod_use_their_plain_fields() -> None:
    # ASA's DinoData blob is not the ASE layout: the ASE decoder dropped most
    # ASA obelisk uploads and turned the rest into junk (full class path,
    # level 1, dinoid "0"). The entry's plain fields carry the id, class and name.
    inv = CloudInventory.load(_fixture(ASA_DINO_UPLOADS))
    assert inv.is_asa
    my_ark_data = normalize_indexed_data(inv.get_property_value("MyArkData"))
    entries = [normalize_indexed_data(e) for e in normalize_indexed_list(my_ark_data["ArkTamedDinosData"])]
    direct = export_cluster_uploads([inv])[: len(entries)]
    assert entries and len(direct) == len(entries)
    for entry, rec in zip(entries, direct):
        assert rec["dinoid"] == str((entry["DinoID1"] << 32) | entry["DinoID2"])
        assert rec["creature"] == entry["DinoNameInMap"].rsplit("_", 1)[0]
        assert f"Lvl {rec['lvl']} " in entry["DinoName"]
        assert rec["uploadedTime"] and rec["cluster_file"] == ASA_DINO_UPLOADS.name


def test_pascal_to_snake_basic() -> None:
    assert _pascal_to_snake("ItemStatValues") == "item_stat_values"
    assert _pascal_to_snake("CrafterCharacterName") == "crafter_character_name"
    assert _pascal_to_snake("bIsBlueprint") == "b_is_blueprint"
    assert _pascal_to_snake("ItemID") == "item_id"


def test_expand_stat_slots_dict_and_list_agree() -> None:
    # Sparse dict (GameObject inventory path) and dense list (cloud path) must
    # produce identical named slots. Regression: the list shape was dropped
    # entirely because only dict was handled.
    sparse = {1: 6378, 2: 7106, 5: 11736, 7: 12857}
    dense = [0, 6378, 7106, 0, 0, 11736, 0, 12857]
    expected = {
        "armor": 6378,
        "durability_max": 7106,
        "hypo": 11736,
        "hyper": 12857,
    }
    assert _expand_stat_slots(sparse) == expected
    assert _expand_stat_slots(dense) == expected


def test_expand_stat_slots_single_slot_dict() -> None:
    # A single populated slot must keep its index (regression: collapsed to a
    # bare scalar upstream, which dropped the stat entirely).
    assert _expand_stat_slots({2: 2624}) == {"durability_max": 2624}
    # A bare scalar has no recoverable index -> ignored, no crash.
    assert _expand_stat_slots(2624) == {}
    assert _expand_stat_slots(None) == {}


def test_apply_stat_aliases_emits_slots_for_list_input() -> None:
    out = _apply_stat_aliases({"item_stat_values": [0, 6378, 7106, 0, 0, 0, 0, 0]})
    assert out["armor"] == 6378
    assert out["durability_max"] == 7106


def test_combine_item_id_keeps_legit_zero() -> None:
    # Falsy-zero trap: ItemID1 == 0 must not be replaced by an _0 variant key.
    assert _combine_item_id({"ItemID1": 0, "ItemID1_0": 77, "ItemID2": 5}) == "0_5"
    assert _combine_item_id({"ItemID1": 12, "ItemID2": 34}) == "12_34"
    # Non-numeric / corrupt components return None instead of raising.
    assert _combine_item_id({"ItemID1": "NaN", "ItemID2": 5}) is None
    assert _combine_item_id("not-a-dict") is None


def test_export_cloud_inventory_shape(ase_obelisk_path: Path) -> None:
    cloud = CloudInventory.load(ase_obelisk_path)
    out = export_cloud_inventory(cloud)
    assert set(out.keys()) == {"ASV_Tamed", "ASV_Items"}
    assert isinstance(out["ASV_Tamed"], list)
    assert isinstance(out["ASV_Items"], list)


def test_cloud_items_have_flat_stats(ase_obelisk_path: Path) -> None:
    cloud = CloudInventory.load(ase_obelisk_path)
    items = export_cluster_items([cloud])
    assert items, "ASE obelisk fixture has uploaded items"
    item = items[0]
    assert "itemId" in item
    assert "qty" in item
    # Stat keys are snake_case; only the legacy top-level keys keep camelCase.
    assert all(
        k == k.lower() or k in _LEGACY_CAMEL_KEYS for k in item
    ), f"unexpected non-snake_case key in {sorted(item)}"


def test_uploaded_item_dict_no_skipped_keys(ase_obelisk_path: Path) -> None:
    cloud = CloudInventory.load(ase_obelisk_path)
    item = cloud.uploaded_items[0]
    entry = _uploaded_item_dict(item)
    for skip in ("ItemQuantity", "bIsBlueprint", "CustomItemDatas"):
        assert _pascal_to_snake(skip) not in entry
