#!/usr/bin/env python3
"""Build the bundled Care geography CSV from TN Geo Mapping.xlsx."""

import argparse
import csv
import hashlib
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

MASTER_SHEET_PATH = "xl/worksheets/sheet2.xml"
MASTER_SHEET_NAME = "Master 03 08042019 0033"
WORKBOOK_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
CELL_COLUMN = re.compile(r"^[A-Z]+")
PINCODE = re.compile(r"[1-9][0-9]{5}")
HEADERS = ("key", "parent_key", "name", "kind", "ward_number", "source_metadata")
SOURCE_HEADERS = {
    "C": "Report Block",
    "D": "Report Block ID",
    "E": "Dist_GID",
    "F": "District_Name",
    "G": "District_Code",
    "H": "HUD_GID",
    "J": "HUD_Code",
    "K": "Block_GID",
    "L": "Block_RD",
    "N": "Name of Village Panchayat /",
    "O": "Village_GID",
    "Q": "Type",
    "R": "VP /TP Id",
    "S": "Ward No TP",
    "T": "Name of Area \n(Locality, Nagar)",
    "V": "Name of Habitation",
    "X": "Habitation_GID",
    "Y": "Habitation ID",
    "Z": "Name of Street",
    "AB": "Street_Label",
    "AC": "Street_GID",
    "AD": "Street ID",
    "AF": "PHC GID_VV",
    "AH": "PID",
    "AJ": "SID",
    "AK": "HSCGID_VV",
    "AM": "Taluk Id",
    "AO": "Rev Village Id",
    "AR": "Pincode of the street",
    "AS": "Domicile_type VP/TP",
}
STREET_SOURCE_COLUMNS = {
    "H": "hud_gid",
    "J": "hud_code",
    "K": "block_gid",
    "O": "village_gid",
    "X": "habitation_gid",
    "AC": "street_gid",
    "AD": "street_id",
    "AF": "phc_gid",
    "AH": "phc_id",
    "AJ": "hsc_id",
    "AK": "hsc_gid",
    "AM": "taluk_id",
    "AO": "revenue_village_id",
}
URBAN_BODY_TYPES = {
    "CO": ("corporation", "Corporation"),
    "MP": ("municipality", "Municipality"),
    "TP": ("town_panchayat", "Town Panchayat"),
}


def workbook_rows(path):
    # This offline conversion script takes the trusted source workbook.
    with ZipFile(path) as workbook:
        shared = ET.fromstring(workbook.read("xl/sharedStrings.xml"))  # noqa: S314
        strings = [
            "".join(node.text or "" for node in item.iter(f"{WORKBOOK_NS}t"))
            for item in shared
        ]
        with workbook.open(MASTER_SHEET_PATH) as worksheet:
            for event, element in ET.iterparse(worksheet, ("start", "end")):  # noqa: S314
                if event == "start" and element.tag == f"{WORKBOOK_NS}sheetData":
                    sheet_data = element
                if event != "end" or element.tag != f"{WORKBOOK_NS}row":
                    continue
                values = dict.fromkeys(SOURCE_HEADERS, "")
                for cell in element:
                    column = CELL_COLUMN.match(cell.attrib["r"]).group()
                    if column in values:
                        value = cell.findtext(f"{WORKBOOK_NS}v", "")
                        if value and cell.attrib.get("t") == "s":
                            value = strings[int(value)]
                        values[column] = value.strip()
                number = int(element.attrib["r"])
                if number == 1:
                    if values != SOURCE_HEADERS:
                        message = f"Unexpected header in {MASTER_SHEET_NAME}"
                        raise ValueError(message)
                elif any(values.values()):
                    yield number, values
                sheet_data.remove(element)


def normalize_name(name):
    return " ".join(name.split())


def source_code(code):
    return code if code.isascii() and code.isdecimal() else ""


def label(name, suffix):
    name = normalize_name(name)
    if name.casefold().endswith(suffix.casefold()):
        return name
    return f"{name} {suffix}"


@dataclass
class OrganizationRow:
    parent: str
    name: str
    kind: str
    ward: str
    metadata: dict = field(default_factory=dict)

    def as_csv(self, key):
        return (
            key,
            self.parent,
            self.name,
            self.kind,
            self.ward,
            json.dumps(
                self.metadata, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )
            if self.metadata
            else "",
        )


def add_organization(organizations, key, parent, name, kind, *, ward="", **metadata):
    name = normalize_name(name)
    if not name:
        message = f"Organization {key} is missing a name"
        raise ValueError(message)
    entry = organizations.setdefault(key, OrganizationRow(parent, name, kind, ward))
    if (entry.parent, entry.kind, entry.ward) != (parent, kind, ward):
        message = f"Conflicting organization hierarchies for {key}"
        raise ValueError(message)
    if entry.name != name:
        metadata["source_name_aliases"] = name
    for field_name, value in metadata.items():
        if not value:
            continue
        previous = entry.metadata.get(field_name)
        if previous is None:
            entry.metadata[field_name] = value
        elif isinstance(previous, list):
            if value not in previous:
                previous.append(value)
        elif previous != value:
            entry.metadata[field_name] = [previous, value]
    return key


def rural_parent(organizations, district, row):
    block = add_organization(
        organizations,
        f"b:{row['E']}:{row['D']}",
        district,
        label(row["C"], "Block Panchayat"),
        "block_panchayat",
        report_block_id=row["D"],
    )
    village = add_organization(
        organizations,
        f"vp:{row['E']}:{row['D']}:{row['O']}",
        block,
        label(row["N"], "Village Panchayat"),
        "grama_panchayat",
        village_gid=row["O"],
        village_panchayat_id=source_code(row["R"]),
    )
    return add_organization(
        organizations,
        f"h:{row['E']}:{row['D']}:{row['O']}:{row['X']}",
        village,
        row["V"],
        "habitation",
        habitation_gid=row["X"],
        habitation_id=source_code(row["Y"]),
    )


def urban_parent(organizations, district, row, statistics):
    domicile = row["AS"]
    kind, suffix = URBAN_BODY_TYPES[domicile]
    body_code = row["D"] if domicile == "CO" else row["O"]
    # The Coimbatore district register lists one Perur Town Panchayat. One
    # source street uses a second Village_GID under a different Report Block.
    if (domicile, row["E"], body_code, row["N"].casefold()) == (
        "TP",
        "12",
        "14030",
        "perur",
    ):
        body_code = "13824"
    parent = add_organization(
        organizations,
        f"{domicile.lower()}:{row['E']}:{body_code}",
        district,
        label(row["C"] if domicile == "CO" else row["N"], suffix),
        kind,
        **(
            {"report_block_id": row["D"]}
            if domicile == "CO"
            else {"village_gid": row["O"]}
        ),
    )
    ward = source_code(row["S"])
    if ward and int(ward) > 0:
        ward = str(int(ward))
        parent = add_organization(
            organizations,
            f"w:{parent}:{ward}",
            parent,
            f"Ward {ward}",
            "ward",
            ward=ward,
        )
    else:
        statistics["urban street rows without a single ward"] += 1
    if domicile == "CO" and row["T"]:
        locality = normalize_name(row["T"])
        locality_key = hashlib.blake2s(
            locality.casefold().encode("utf-8"), digest_size=8
        ).hexdigest()
        parent = add_organization(
            organizations,
            f"l:{parent}:{locality_key}",
            parent,
            locality,
            "locality",
        )
    return parent


def street_row(parent, row, number, statistics):
    street_gid = source_code(row["AC"])
    if not street_gid:
        message = f"Source row {number} has no valid Street_GID"
        raise ValueError(message)
    name = normalize_name(row["Z"])
    if not name:
        name = normalize_name(row["AB"]) or f"Street {street_gid}"
        statistics["street names supplied by source label or ID"] += 1
    metadata = {
        key: value
        for column, key in STREET_SOURCE_COLUMNS.items()
        if (value := row[column]) and not value.startswith("#")
    }
    if PINCODE.fullmatch(row["AR"]):
        metadata["pincode"] = row["AR"]
    if row["AS"] != "VP":
        if not source_code(row["S"]) and row["S"]:
            metadata["source_ward"] = row["S"]
        metadata["report_block_id"] = row["D"]
    if row["AS"] == "CO":
        metadata["source_zone"] = row["L"]
    return f"s:{street_gid}", OrganizationRow(parent, name, "street", "", metadata)


def build_geography(workbook_path, output_path):
    organizations = {
        "tn": OrganizationRow(
            "", "Tamil Nadu", "state", "", {"source_sheet": MASTER_SHEET_NAME}
        )
    }
    streets = {}
    statistics = Counter()
    for number, row in workbook_rows(workbook_path):
        district = add_organization(
            organizations,
            f"d:{row['E']}",
            "tn",
            row["F"],
            "district",
            district_gid=row["E"],
            district_code=row["G"],
        )
        if row["AS"] == "VP":
            parent = rural_parent(organizations, district, row)
        else:
            parent = urban_parent(organizations, district, row, statistics)
        key, street = street_row(parent, row, number, statistics)
        if key in streets:
            message = f"Duplicate Street_GID on source row {number}: {key}"
            raise ValueError(message)
        streets[key] = street
    if not streets:
        raise ValueError("No street rows found in the workbook")
    output_path.parent.mkdir(exist_ok=True, parents=True)
    with output_path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(HEADERS)
        for key, value in organizations.items():
            writer.writerow(value.as_csv(key))
            statistics[value.kind] += 1
        for key in sorted(streets, key=lambda value: int(value.removeprefix("s:"))):
            writer.writerow(streets[key].as_csv(key))
            statistics["street"] += 1
    return statistics


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("output", type=Path)
    arguments = parser.parse_args()
    for kind, count in sorted(
        build_geography(arguments.workbook, arguments.output).items()
    ):
        sys.stdout.write(f"{kind}: {count:,}\n")
